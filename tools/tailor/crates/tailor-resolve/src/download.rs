//! Base-image acquisition adapter: pull a catalogue slot's artifact for a platform and write the
//! image file to its path (`meta/docs/2026-06-29-base-image-catalogue.md` §5.2). Reuses `oci_client` (already a
//! dep for digest resolution) to stay self-contained — no shelling out to `oras`.
//!
//! Azure Linux OCI indexes carry per-platform disk images and SPDX/signature metadata. Select the
//! disk layer, decode XZ payloads when needed, and publish atomically. The returned hash and size
//! describe the final disk image, not its compressed registry payload.

use std::{
    fs::{self, File as StdFile},
    io::{Read, Write},
    path::{Path, PathBuf},
};

use oci_client::{manifest::OciDescriptor, secrets::RegistryAuth};
use sha2::{Digest, Sha256};
use tokio::{
    fs::File,
    io::{AsyncWriteExt, BufWriter},
};
use xz2::read::XzDecoder;

use tailor_config::{Arch, BaseImageSource};
use tailor_core::{BaseImageFetcher, FetchedBase, ResolveError};

use crate::{azure_linux, notation::NotationVerifier, oci};

const TITLE_ANNOTATION: &str = "org.opencontainers.image.title";
const DECODE_BUFFER_SIZE: usize = 64 * 1024;
const XZ_MAGIC: [u8; 6] = *b"\xfd7zXZ\0";
/// Disk-image extensions tailor recognises as a slot's payload layer (the rest of an Azure Linux image
/// artifact is SPDX/signature metadata).
const IMAGE_EXTENSIONS: [&str; 5] = ["vhdx", "vhd", "qcow2", "raw", "img"];

/// Pulls catalogue slot files via `oci_client`, optionally verifying their Notation signatures.
#[derive(Debug, Default, Clone)]
pub struct OciFetcher {
    notation: Option<NotationVerifier>,
}

impl OciFetcher {
    pub fn new() -> Self {
        Self::default()
    }

    /// Require strict signature verification against the supplied CA before downloading a slot.
    pub fn with_notation(tool: PathBuf, cert: PathBuf) -> Self {
        Self {
            notation: Some(NotationVerifier::new(tool, cert)),
        }
    }
}

impl BaseImageFetcher for OciFetcher {
    async fn fetch(
        &self,
        source: &BaseImageSource,
        arch: Arch,
        dest: &Path,
    ) -> Result<FetchedBase, ResolveError> {
        let (reference, platform) = source_reference(source, arch);
        let image = oci::parse_reference(&reference)?;
        // The platform-aware client resolves an image index to the `linux/<arch>` manifest.
        let client = oci::platform_client(&platform)?;
        let (manifest, source_digest) = client
            .pull_image_manifest(&image, &RegistryAuth::Anonymous)
            .await
            .map_err(|err| registry_error(&reference, err.to_string()))?;

        if let Some(notation) = &self.notation {
            notation.verify(&image, &source_digest).await?;
        }

        let layer = select_image_layer(&manifest.layers, dest)
            .ok_or_else(|| registry_error(&reference, "manifest has no image layer".to_owned()))?;

        let parent = dest.parent().unwrap_or_else(|| Path::new("."));
        tokio::fs::create_dir_all(parent)
            .await
            .map_err(|source| ResolveError::LocalRead {
                path: parent.to_path_buf(),
                source,
            })?;
        let staged = tempfile::NamedTempFile::new_in(parent)
            .map_err(|source| ResolveError::LocalRead {
                path: dest.to_path_buf(),
                source,
            })?
            .into_temp_path();
        let file = File::create(&staged)
            .await
            .map_err(|source| ResolveError::LocalRead {
                path: dest.to_path_buf(),
                source,
            })?;
        let mut writer = BufWriter::new(file);
        // Verify the registry payload before decoding and publishing the disk image.
        client
            .pull_blob(&image, layer, &mut writer)
            .await
            .map_err(|err| registry_error(&reference, err.to_string()))?;
        writer
            .flush()
            .await
            .map_err(|source| ResolveError::LocalRead {
                path: dest.to_path_buf(),
                source,
            })?;

        let sha256 = parse_sha256(&layer.digest).ok_or_else(|| {
            registry_error(
                &reference,
                format!("unexpected layer digest `{}`", layer.digest),
            )
        })?;
        drop(writer);
        let compressed = layer_is_xz(layer, &staged)?;
        let destination = dest.to_path_buf();
        let (sha256, size) = tokio::task::spawn_blocking(move || {
            materialize_layer(staged, &destination, compressed, sha256)
        })
        .await
        .map_err(|error| {
            registry_error(&reference, format!("image decoding task failed: {error}"))
        })??;
        Ok(FetchedBase {
            source_digest,
            sha256,
            size,
        })
    }
}

/// The registry reference + `linux/<arch>` platform for a slot source.
fn source_reference(source: &BaseImageSource, arch: Arch) -> (String, String) {
    let platform = oci::platform_for_arch(arch);
    let reference = match source {
        BaseImageSource::Oci { oci } => oci.uri.clone(),
        BaseImageSource::AzureLinux { azure_linux } => azure_linux::reference(azure_linux),
    };
    (reference, platform)
}

/// Pick the slot's payload layer: prefer a layer whose title matches `dest`'s extension, else any
/// disk-image layer, else the largest layer (the disk image dwarfs the SPDX/signature blobs).
fn select_image_layer<'a>(layers: &'a [OciDescriptor], dest: &Path) -> Option<&'a OciDescriptor> {
    let title = |layer: &OciDescriptor| {
        layer
            .annotations
            .as_ref()
            .and_then(|a| a.get(TITLE_ANNOTATION))
            .cloned()
    };
    let has_ext = |layer: &OciDescriptor, ext: &str| {
        title(layer).is_some_and(|title| {
            let path = Path::new(&title);
            let image = if path
                .extension()
                .is_some_and(|suffix| suffix.eq_ignore_ascii_case("xz"))
            {
                Path::new(path.file_stem().unwrap_or_default())
            } else {
                path
            };
            image
                .extension()
                .is_some_and(|suffix| suffix.eq_ignore_ascii_case(ext))
        })
    };

    let by_ext = dest
        .extension()
        .and_then(|e| e.to_str())
        .and_then(|ext| layers.iter().find(|layer| has_ext(layer, ext)));
    if let Some(layer) = by_ext {
        return Some(layer);
    }
    layers
        .iter()
        .filter(|layer| IMAGE_EXTENSIONS.iter().any(|ext| has_ext(layer, ext)))
        .max_by_key(|layer| layer.size)
        .or_else(|| layers.iter().max_by_key(|layer| layer.size))
}

fn parse_sha256(digest: &str) -> Option<[u8; 32]> {
    let hex = digest.strip_prefix("sha256:")?;
    hex::decode(hex).ok()?.try_into().ok()
}

fn registry_error(reference: &str, detail: String) -> ResolveError {
    ResolveError::Registry {
        reference: reference.to_owned(),
        detail,
    }
}

fn materialize_layer(
    staged: tempfile::TempPath,
    destination: &Path,
    compressed: bool,
    raw_hash: [u8; 32],
) -> Result<([u8; 32], u64), ResolveError> {
    let local_error = |source| ResolveError::LocalRead {
        path: destination.to_path_buf(),
        source,
    };
    if !compressed {
        let size = fs::metadata(&staged).map_err(local_error)?.len();
        staged
            .persist(destination)
            .map_err(|error| local_error(error.error))?;
        return Ok((raw_hash, size));
    }

    let source = StdFile::open(&staged).map_err(local_error)?;
    let mut decoder = XzDecoder::new_multi_decoder(source);
    let mut output =
        tempfile::NamedTempFile::new_in(destination.parent().unwrap_or_else(|| Path::new(".")))
            .map_err(local_error)?;
    let mut hash = Sha256::new();
    let mut size = 0_u64;
    let mut buffer = vec![0_u8; DECODE_BUFFER_SIZE];
    loop {
        let count = decoder.read(&mut buffer).map_err(local_error)?;
        if count == 0 {
            break;
        }
        output.write_all(&buffer[..count]).map_err(local_error)?;
        hash.update(&buffer[..count]);
        size += u64::try_from(count).expect("invariant: buffer length fits u64");
    }
    output.flush().map_err(local_error)?;
    output
        .persist(destination)
        .map_err(|error| local_error(error.error))?;
    Ok((hash.finalize().into(), size))
}

fn layer_is_xz(layer: &OciDescriptor, path: &Path) -> Result<bool, ResolveError> {
    if layer
        .annotations
        .as_ref()
        .and_then(|annotations| annotations.get(TITLE_ANNOTATION))
        .is_some_and(|title| {
            Path::new(title)
                .extension()
                .is_some_and(|suffix| suffix.eq_ignore_ascii_case("xz"))
        })
        || layer.media_type.ends_with("+xz")
        || layer.media_type == "application/x-xz"
    {
        return Ok(true);
    }
    let mut file = StdFile::open(path).map_err(|source| ResolveError::LocalRead {
        path: path.to_path_buf(),
        source,
    })?;
    let mut prefix = [0_u8; XZ_MAGIC.len()];
    let count = file
        .read(&mut prefix)
        .map_err(|source| ResolveError::LocalRead {
            path: path.to_path_buf(),
            source,
        })?;
    Ok(count == prefix.len() && prefix == XZ_MAGIC)
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{collections::BTreeMap, fs};

    use tailor_config::{AzureLinuxBase, OciBase};

    fn layer(title: Option<&str>, size: i64) -> OciDescriptor {
        OciDescriptor {
            media_type: "application/vnd.oci.image.layer.v1.tar".to_owned(),
            digest: format!("sha256:{size:064x}"),
            size,
            urls: None,
            annotations: title.map(|t| {
                let mut a = BTreeMap::new();
                a.insert(TITLE_ANNOTATION.to_owned(), t.to_owned());
                a
            }),
        }
    }

    #[test]
    fn selects_the_layer_matching_the_slot_extension() {
        let layers = [
            layer(Some("image.vhdx"), 742_000_000),
            layer(Some("image.vhdx.spdx.json"), 142_000),
            layer(Some("image.vhdx.spdx.json.sig"), 10_000),
        ];
        let picked = select_image_layer(&layers, Path::new("bases/baremetal.vhdx")).unwrap();
        assert_eq!(picked.size, 742_000_000);
    }

    #[test]
    fn falls_back_to_the_largest_layer_without_titles() {
        let layers = [layer(None, 10), layer(None, 999), layer(None, 50)];
        let picked = select_image_layer(&layers, Path::new("x.vhdx")).unwrap();
        assert_eq!(picked.size, 999);
    }

    #[test]
    fn parses_a_sha256_digest_and_rejects_others() {
        let digest = format!("sha256:{}", "ab".repeat(32));
        assert_eq!(parse_sha256(&digest).unwrap(), [0xab; 32]);
        assert!(parse_sha256("sha512:dead").is_none());
        assert!(parse_sha256("sha256:zz").is_none());
    }

    #[test]
    fn azure_linux_source_resolves_to_platform_and_reference() {
        let source = BaseImageSource::AzureLinux {
            azure_linux: AzureLinuxBase {
                version: "3.0".to_owned(),
                variant: "core".to_owned(),
            },
        };
        let (reference, platform) = source_reference(&source, Arch::Arm64);
        assert_eq!(platform, "linux/arm64");
        assert!(reference.contains("azurelinux/3.0/image/core"));
    }

    #[tokio::test]
    #[ignore = "live registry test; pulls a small public artifact's layer over the network"]
    async fn fetches_a_public_blob_to_disk() {
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("layer.bin");
        let source = BaseImageSource::Oci {
            oci: OciBase {
                uri: "docker.io/library/busybox:latest".to_owned(),
                platform: None,
            },
        };
        let fetched = OciFetcher::new()
            .fetch(&source, Arch::Amd64, &dest)
            .await
            .unwrap();
        assert!(dest.exists());
        assert_eq!(fetched.size, fs::metadata(&dest).unwrap().len());
    }
}

#[cfg(test)]
mod materialization_tests {
    use super::*;

    use std::collections::BTreeMap;

    #[test]
    fn image_selection_recognizes_compressed_disk_titles() {
        let descriptor = |title: &str, size| OciDescriptor {
            media_type: "application/octet-stream".to_owned(),
            digest: format!("sha256:{size:064x}"),
            size,
            urls: None,
            annotations: Some(BTreeMap::from([(
                TITLE_ANNOTATION.to_owned(),
                title.to_owned(),
            )])),
        };
        for title in ["disk.vhdx.xz", "disk.VHDX.XZ"] {
            let layers = [
                descriptor("metadata.spdx.json", 1000),
                descriptor(title, 10),
            ];
            let selected = select_image_layer(&layers, Path::new("disk.vhdx")).unwrap();
            assert_eq!(
                selected.annotations.as_ref().unwrap()[TITLE_ANNOTATION],
                title
            );
        }
    }

    #[test]
    fn materializes_raw_and_xz_with_the_hash_of_the_final_image() {
        for compressed in [false, true] {
            let root = tempfile::tempdir().unwrap();
            let mut input = tempfile::NamedTempFile::new_in(root.path()).unwrap();
            let contents = b"disk image test fixture";
            if compressed {
                let mut encoder = xz2::write::XzEncoder::new(input.as_file_mut(), 1);
                encoder.write_all(contents).unwrap();
                encoder.finish().unwrap();
            } else {
                input.write_all(contents).unwrap();
            }
            let destination = root.path().join("base.vhdx");
            let expected: [u8; 32] = Sha256::digest(contents).into();
            let raw_hash = Sha256::digest(fs::read(input.path()).unwrap()).into();
            let (hash, size) =
                materialize_layer(input.into_temp_path(), &destination, compressed, raw_hash)
                    .unwrap();
            assert_eq!(std::fs::read(destination).unwrap(), contents);
            assert_eq!(hash, expected);
            assert_eq!(size, u64::try_from(contents.len()).unwrap());
        }
    }

    #[test]
    fn materializes_concatenated_xz_with_the_hash_of_the_complete_image() {
        let root = tempfile::tempdir().unwrap();
        let mut input = tempfile::NamedTempFile::new_in(root.path()).unwrap();
        let chunks = [
            vec![0x11; DECODE_BUFFER_SIZE + 1],
            vec![0x22; DECODE_BUFFER_SIZE + 7],
        ];
        let contents = chunks.concat();
        for chunk in &chunks {
            let mut encoder = xz2::write::XzEncoder::new(input.as_file_mut(), 1);
            encoder.write_all(chunk).unwrap();
            encoder.finish().unwrap();
        }
        let destination = root.path().join("base.vhdx");
        fs::write(&destination, b"cached image fixture").unwrap();
        let expected: [u8; 32] = Sha256::digest(&contents).into();
        let (hash, size) =
            materialize_layer(input.into_temp_path(), &destination, true, [0; 32]).unwrap();
        assert_eq!(fs::read(destination).unwrap(), contents);
        assert_eq!(hash, expected);
        assert_eq!(size, u64::try_from(contents.len()).unwrap());
    }

    #[test]
    fn malformed_xz_preserves_the_existing_cache() {
        let mut encoder = xz2::write::XzEncoder::new(Vec::new(), 1);
        encoder.write_all(b"disk image test fixture").unwrap();
        let complete_stream = encoder.finish().unwrap();
        let mut truncated = complete_stream.clone();
        truncated.truncate(truncated.len() - 8);
        let truncated_second_stream = [complete_stream, truncated.clone()].concat();
        for payload in [
            b"not an xz stream".to_vec(),
            truncated,
            truncated_second_stream,
        ] {
            let root = tempfile::tempdir().unwrap();
            let destination = root.path().join("base.vhdx");
            fs::write(&destination, b"cached image fixture").unwrap();
            let mut input = tempfile::NamedTempFile::new_in(root.path()).unwrap();
            input.write_all(&payload).unwrap();
            assert!(
                materialize_layer(input.into_temp_path(), &destination, true, [0; 32]).is_err()
            );
            assert_eq!(fs::read(destination).unwrap(), b"cached image fixture");
        }
    }

    #[test]
    fn detects_xz_from_the_payload_when_annotations_are_absent() {
        let mut input = tempfile::NamedTempFile::new().unwrap();
        let mut encoder = xz2::write::XzEncoder::new(input.as_file_mut(), 1);
        encoder.write_all(b"fixture").unwrap();
        encoder.finish().unwrap();
        let layer = OciDescriptor {
            media_type: "application/octet-stream".to_owned(),
            digest: String::new(),
            size: 0,
            urls: None,
            annotations: None,
        };
        assert!(layer_is_xz(&layer, input.path()).unwrap());
    }
}
