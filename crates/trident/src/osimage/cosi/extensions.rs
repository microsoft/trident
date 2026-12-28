//! Explicit access to declared bundled extension payloads.

use std::{
    io::Write,
    path::{Path, PathBuf},
};

use anyhow::Error;

use trident_api::primitives::hash::Sha384Hash;

use super::{
    metadata::{ExtensionActivation, ExtensionImage, ExtensionKind, ImageFile},
    Cosi,
};

/// One declared extension payload with all integrity and policy metadata.
#[allow(dead_code)]
#[derive(Debug, Clone, Eq, PartialEq)]
pub(super) struct CosiExtensionPayload {
    /// Extension kind declared by its containing metadata array.
    pub(super) kind: ExtensionKind,
    /// Extension identity expected in release metadata.
    pub(super) id: String,
    /// Compressed archive member metadata.
    pub(super) image: ImageFile,
    /// Hash of the complete uncompressed DDI.
    pub(super) uncompressed_sha384: Sha384Hash,
    /// Optional requested destination for the uncompressed DDI.
    pub(super) path: Option<PathBuf>,
    /// Producer-declared activation policy.
    pub(super) activation: ExtensionActivation,
}

#[allow(dead_code)]
impl CosiExtensionPayload {
    /// Builds an owned descriptor from parsed metadata.
    fn new(kind: ExtensionKind, extension: &ExtensionImage) -> Self {
        Self {
            kind,
            id: extension.id.clone(),
            image: extension.image.clone(),
            uncompressed_sha384: extension.uncompressed_sha384.clone(),
            path: extension.path.clone(),
            activation: extension.activation,
        }
    }

    /// Returns the compressed archive member path.
    pub(super) fn source(&self) -> &Path {
        &self.image.path
    }
}

#[allow(dead_code)]
impl Cosi {
    /// Returns owned descriptors for all declared extension payloads.
    ///
    /// This does not scan archive entries or consume payload bytes. Callers
    /// explicitly choose which descriptors to read.
    pub(super) fn extension_payloads(&self) -> impl Iterator<Item = CosiExtensionPayload> + '_ {
        self.metadata
            .extension_images()
            .map(|(kind, extension)| CosiExtensionPayload::new(kind, extension))
    }

    /// Streams and verifies one declared extension payload.
    ///
    /// The archive member must exist exactly once and match its declared
    /// compressed size/hash, uncompressed size and full raw-DDI hash.
    /// Decompression stops after one byte beyond the declared raw size.
    pub(super) fn stream_extension_payload(
        &mut self,
        payload: &CosiExtensionPayload,
        writer: &mut dyn Write,
    ) -> Result<u64, Error> {
        self.register_entries(None)?;

        self.stream_image_with_raw_hash(&payload.image, &payload.uncompressed_sha384, writer)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::io::Cursor;

    use sha2::{Digest, Sha384};
    use tar::{Builder, Header};
    use url::Url;
    use zstd::stream::encode_all;

    use crate::{
        io_utils::file_reader::FileReader,
        osimage::cosi::{
            entries::CosiEntries,
            metadata::{CosiMetadata, Extensions},
        },
    };

    const SOURCE: &str = "images/extensions/tools.raw.zst";

    fn extension(activation: ExtensionActivation) -> ExtensionImage {
        ExtensionImage {
            id: "tools".to_string(),
            image: ImageFile {
                path: SOURCE.into(),
                compressed_size: 0,
                uncompressed_size: 0,
                sha384: Sha384Hash::from("0".repeat(96)),
            },
            uncompressed_sha384: Sha384Hash::from("0".repeat(96)),
            path: Some("/var/lib/extensions/tools.raw".into()),
            activation,
        }
    }

    fn cosi_with_entries(entries: &[(&str, &[u8])], metadata: CosiMetadata) -> Cosi {
        let mut archive = Builder::new(Vec::new());
        for (path, data) in entries {
            let mut header = Header::new_gnu();
            header.set_size(data.len() as u64);
            header.set_cksum();
            archive.append_data(&mut header, path, *data).unwrap();
        }

        archive.finish().unwrap();

        Cosi {
            source: Url::parse("test://extensions").unwrap(),
            metadata,
            metadata_sha384: Sha384Hash::from("0".repeat(96)),
            partitioning_info: None,
            reader: FileReader::Buffer(Cursor::new(archive.into_inner().unwrap())),
            entries: CosiEntries::default(),
        }
    }

    fn cosi_with_archive(path: &str, data: &[u8], metadata: CosiMetadata) -> Cosi {
        cosi_with_entries(&[(path, data)], metadata)
    }

    #[test]
    fn extension_payloads_preserve_kind_path_and_policy() {
        let mut confext = extension(ExtensionActivation::Automatic);
        confext.id = "defaults".to_string();
        confext.image.path = "images/extensions/defaults.raw.zst".into();
        confext.path = None;

        let metadata = CosiMetadata {
            extensions: Some(Extensions {
                sysexts: vec![extension(ExtensionActivation::Explicit)],
                confexts: vec![confext],
            }),
            ..Default::default()
        };
        let cosi = cosi_with_archive("unused", &[], metadata);
        let payloads = cosi.extension_payloads().collect::<Vec<_>>();

        assert_eq!(payloads.len(), 2);
        assert_eq!(payloads[0].kind, ExtensionKind::Sysext);
        assert_eq!(payloads[0].id, "tools");
        assert_eq!(payloads[0].source(), Path::new(SOURCE));
        assert_eq!(payloads[0].activation, ExtensionActivation::Explicit);
        assert_eq!(payloads[1].kind, ExtensionKind::Confext);
        assert_eq!(payloads[1].id, "defaults");
        assert_eq!(payloads[1].path, None);
        assert_eq!(payloads[1].activation, ExtensionActivation::Automatic);
    }

    #[test]
    fn stream_extension_payload_validates_presence_sizes_and_hashes() {
        let raw = b"complete raw DDI bytes";
        let compressed = encode_all(raw.as_slice(), 3).unwrap();
        let payload = CosiExtensionPayload {
            kind: ExtensionKind::Sysext,
            id: "tools".to_string(),
            image: ImageFile {
                path: SOURCE.into(),
                compressed_size: compressed.len() as u64,
                uncompressed_size: raw.len() as u64,
                sha384: Sha384Hash::from(format!("{:x}", Sha384::digest(&compressed))),
            },
            uncompressed_sha384: Sha384Hash::from(format!("{:x}", Sha384::digest(raw))),
            path: None,
            activation: ExtensionActivation::Automatic,
        };

        let mut cosi = cosi_with_archive(SOURCE, &compressed, CosiMetadata::default());
        let mut output = Vec::new();
        assert_eq!(
            cosi.stream_extension_payload(&payload, &mut output)
                .unwrap(),
            raw.len() as u64
        );
        assert_eq!(output, raw);
        assert!(cosi.entries.contains_key(SOURCE));

        let mut bad_compressed_size = payload.clone();
        bad_compressed_size.image.compressed_size += 1;
        let mut cosi = cosi_with_archive(SOURCE, &compressed, CosiMetadata::default());
        cosi.stream_extension_payload(&bad_compressed_size, &mut Vec::new())
            .unwrap_err();

        let mut bad_compressed_hash = payload.clone();
        bad_compressed_hash.image.sha384 = Sha384Hash::from("0".repeat(96));
        let mut cosi = cosi_with_archive(SOURCE, &compressed, CosiMetadata::default());
        cosi.stream_extension_payload(&bad_compressed_hash, &mut Vec::new())
            .unwrap_err();

        let mut bad_raw_hash = payload.clone();
        bad_raw_hash.uncompressed_sha384 = Sha384Hash::from("0".repeat(96));
        let mut cosi = cosi_with_archive(SOURCE, &compressed, CosiMetadata::default());
        cosi.stream_extension_payload(&bad_raw_hash, &mut Vec::new())
            .unwrap_err();

        let mut oversized = payload.clone();
        oversized.image.uncompressed_size = 2;
        let mut output = Vec::new();
        let mut cosi = cosi_with_archive(SOURCE, &compressed, CosiMetadata::default());
        cosi.stream_extension_payload(&oversized, &mut output)
            .unwrap_err();
        assert!(output.len() <= 3);

        let mut cosi = cosi_with_archive("other", &compressed, CosiMetadata::default());
        cosi.stream_extension_payload(&payload, &mut Vec::new())
            .unwrap_err();

        let mut cosi = cosi_with_entries(
            &[(SOURCE, &compressed), (SOURCE, &compressed)],
            CosiMetadata::default(),
        );
        cosi.stream_extension_payload(&payload, &mut Vec::new())
            .unwrap_err();
    }
}
