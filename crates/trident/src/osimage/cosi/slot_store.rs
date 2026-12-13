//! Transactional publication of managed extension slot contents.
//!
//! The store root must be owned by the caller and free from concurrent writers.
//! A missing manifest means the target slot is not bootable by the managed
//! loader, which is the failure-safe state throughout replacement.

use std::{
    fs::{self, File, OpenOptions},
    io::{self, Write},
    path::{Path, PathBuf},
};

use anyhow::{bail, ensure, Context, Error};
use serde::Serialize;
use strum_macros::IntoStaticStr;

use super::{
    extensions::CosiExtensionPayload,
    metadata::{ExtensionActivation, ExtensionKind},
    Cosi,
};

const CONFEXT_DIRECTORY: &str = "confexts";
const MANIFEST_FILENAME: &str = "slot-loader.json";
const MANIFEST_TEMP_FILENAME: &str = ".slot-loader.json.tmp";
const MANIFEST_VERSION: u64 = 1;
const PENDING_FILENAME: &str = "slot-loader.pending";
const STAGING_DIRECTORY: &str = ".staging";
const SYSEXT_DIRECTORY: &str = "sysexts";

/// Managed A/B slot identity.
#[allow(dead_code)]
#[derive(Debug, Clone, Copy, Eq, IntoStaticStr, PartialEq)]
#[strum(serialize_all = "lowercase")]
pub(super) enum ManagedSlot {
    /// First managed slot.
    A,
    /// Second managed slot.
    B,
}

impl ManagedSlot {
    /// Returns the stable slot directory name.
    fn name(self) -> &'static str {
        self.into()
    }
}

/// Managed extension slot store rooted outside native discovery paths.
#[allow(dead_code)]
pub(super) struct ManagedSlotStore {
    root: PathBuf,
}

#[allow(dead_code)]
impl ManagedSlotStore {
    /// Creates a store handle without modifying the filesystem.
    ///
    /// The caller owns the root and must exclude concurrent writers for the
    /// duration of each replacement.
    pub(super) fn new(root: impl AsRef<Path>) -> Self {
        Self {
            root: root.as_ref().to_path_buf(),
        }
    }

    /// Replaces one inactive slot from declared COSI extension payloads.
    ///
    /// `target` must differ from the current and fallback slots. Only
    /// `automatic` payloads without producer-selected destinations are
    /// supported by manifest version 1. The previous manifest is invalidated
    /// and synchronized before payload writes begin.
    pub(super) fn replace_from_cosi(
        &self,
        cosi: &mut Cosi,
        target: ManagedSlot,
        current: ManagedSlot,
        fallback: Option<ManagedSlot>,
    ) -> Result<(), Error> {
        ensure!(target != current, "target slot is the current slot");
        ensure!(fallback != Some(target), "target slot is the fallback slot");

        let payloads = cosi.extension_payloads().collect::<Vec<_>>();
        validate_payloads(&payloads)?;

        let target_dir = self.root.join(target.name());
        self.prepare_target(&target_dir)?;

        match self.replace_inner(cosi, &target_dir, &payloads) {
            Ok(()) => Ok(()),
            Err(error) => match cleanup_uncommitted(&target_dir) {
                Ok(()) => Err(error),
                Err(cleanup) => Err(error)
                    .with_context(|| format!("slot replacement cleanup incomplete: {cleanup:#}")),
            },
        }
    }

    /// Validates ownership and invalidates previous target state.
    fn prepare_target(&self, target: &Path) -> Result<(), Error> {
        fs::create_dir_all(&self.root)
            .with_context(|| format!("creating slot store {}", self.root.display()))?;
        require_directory(&self.root)?;

        if target.exists() {
            require_directory(target)?;
            validate_owned_entries(target)?;
        } else {
            fs::create_dir(target)
                .with_context(|| format!("creating target slot {}", target.display()))?;
            sync_directory(&self.root)?;
        }

        remove_regular(target.join(MANIFEST_FILENAME))?;
        remove_regular(target.join(MANIFEST_TEMP_FILENAME))?;
        sync_directory(target)?;

        remove_regular(target.join(PENDING_FILENAME))?;
        remove_directory(target.join(STAGING_DIRECTORY))?;
        Ok(())
    }

    /// Stages, flushes and publishes one complete replacement.
    fn replace_inner(
        &self,
        cosi: &mut Cosi,
        target: &Path,
        payloads: &[CosiExtensionPayload],
    ) -> Result<(), Error> {
        let staging = target.join(STAGING_DIRECTORY);
        let staging_sysexts = staging.join(SYSEXT_DIRECTORY);
        let staging_confexts = staging.join(CONFEXT_DIRECTORY);
        fs::create_dir(&staging)
            .with_context(|| format!("creating staging directory {}", staging.display()))?;
        fs::create_dir(&staging_sysexts)?;
        fs::create_dir(&staging_confexts)?;

        let mut manifest = SlotManifest::default();
        for payload in payloads {
            let (directory, entries) = match payload.kind {
                ExtensionKind::Sysext => (&staging_sysexts, &mut manifest.sysexts),
                ExtensionKind::Confext => (&staging_confexts, &mut manifest.confexts),
            };

            let name = validate_name(&payload.id)?;
            let path = directory.join(format!("{name}.raw"));
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&path)
                .with_context(|| format!("creating staged payload {}", path.display()))?;
            cosi.stream_extension_payload(payload, &mut file)
                .with_context(|| format!("staging extension payload {:?}", payload.id))?;
            file.sync_all()
                .with_context(|| format!("synchronizing staged payload {}", path.display()))?;
            entries.push(SlotManifestEntry {
                name: name.to_string(),
            });
        }

        sync_directory(&staging_sysexts)?;
        sync_directory(&staging_confexts)?;

        let final_sysexts = target.join(SYSEXT_DIRECTORY);
        let final_confexts = target.join(CONFEXT_DIRECTORY);
        remove_directory(&final_sysexts)?;
        remove_directory(&final_confexts)?;
        fs::rename(&staging_sysexts, &final_sysexts)?;
        fs::rename(&staging_confexts, &final_confexts)?;
        fs::remove_dir(&staging)?;
        sync_directory(target)?;

        write_pending(target)?;
        write_manifest(target, &manifest)?;
        Ok(())
    }
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct SlotManifest {
    version: u64,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    sysexts: Vec<SlotManifestEntry>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    confexts: Vec<SlotManifestEntry>,
}

impl Default for SlotManifest {
    /// Creates an empty manifest using the only supported contract version.
    fn default() -> Self {
        Self {
            version: MANIFEST_VERSION,
            sysexts: Vec::new(),
            confexts: Vec::new(),
        }
    }
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct SlotManifestEntry {
    name: String,
}

/// Rejects payloads that cannot be represented safely by manifest version 1.
fn validate_payloads(payloads: &[CosiExtensionPayload]) -> Result<(), Error> {
    for payload in payloads {
        ensure!(
            payload.activation == ExtensionActivation::Automatic,
            "extension {:?} uses unsupported explicit activation",
            payload.id
        );

        ensure!(
            payload.path.is_none(),
            "extension {:?} requests unsupported producer-selected placement",
            payload.id
        );

        validate_name(&payload.id)?;
    }

    Ok(())
}

/// Requires one safe filename stem for managed storage.
fn validate_name(name: &str) -> Result<&str, Error> {
    ensure!(
        !name.is_empty()
            && !matches!(name, "." | "..")
            && !name.starts_with(".#")
            && !name
                .chars()
                .any(|character| character.is_control() || matches!(character, '/' | '\\')),
        "invalid managed extension name {name:?}"
    );
    Ok(name)
}

/// Rejects target contents not owned by the managed slot transaction.
fn validate_owned_entries(target: &Path) -> Result<(), Error> {
    for entry in
        fs::read_dir(target).with_context(|| format!("reading target slot {}", target.display()))?
    {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_str().context("non-UTF8 target slot entry")?;
        match name {
            MANIFEST_FILENAME | MANIFEST_TEMP_FILENAME | PENDING_FILENAME => {
                require_regular_file(entry.path())?;
            }
            STAGING_DIRECTORY | SYSEXT_DIRECTORY | CONFEXT_DIRECTORY => {
                require_directory(entry.path())?;
            }
            _ => bail!("target slot contains unowned entry {name:?}"),
        }
    }

    Ok(())
}

/// Removes state that could make an interrupted replacement appear committed.
fn cleanup_uncommitted(target: &Path) -> Result<(), Error> {
    if !target.exists() {
        return Ok(());
    }

    remove_regular(target.join(MANIFEST_FILENAME))?;
    remove_regular(target.join(MANIFEST_TEMP_FILENAME))?;
    remove_regular(target.join(PENDING_FILENAME))?;
    remove_directory(target.join(STAGING_DIRECTORY))?;
    sync_directory(target)
}

/// Publishes and synchronizes the loader-preparation marker.
fn write_pending(target: &Path) -> Result<(), Error> {
    let path = target.join(PENDING_FILENAME);
    let file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&path)
        .with_context(|| format!("creating pending marker {}", path.display()))?;
    file.sync_all()
        .with_context(|| format!("synchronizing pending marker {}", path.display()))?;
    sync_directory(target)
}

/// Atomically publishes and synchronizes the complete manifest.
fn write_manifest(target: &Path, manifest: &SlotManifest) -> Result<(), Error> {
    let temporary = target.join(MANIFEST_TEMP_FILENAME);
    let final_path = target.join(MANIFEST_FILENAME);
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temporary)
        .with_context(|| format!("creating manifest {}", temporary.display()))?;
    serde_json::to_writer(&mut file, manifest).context("serializing slot manifest")?;
    file.write_all(b"\n")?;
    file.sync_all()
        .with_context(|| format!("synchronizing manifest {}", temporary.display()))?;
    fs::rename(&temporary, &final_path).with_context(|| {
        format!(
            "publishing slot manifest {} -> {}",
            temporary.display(),
            final_path.display()
        )
    })?;

    sync_directory(target)
}

/// Removes a regular file while refusing links and special files.
fn remove_regular(path: impl AsRef<Path>) -> Result<bool, Error> {
    let path = path.as_ref();
    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            ensure!(
                metadata.is_file(),
                "refusing to remove non-regular file {}",
                path.display()
            );

            fs::remove_file(path)?;
            Ok(true)
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error.into()),
    }
}

/// Recursively removes a real directory while refusing links and files.
fn remove_directory(path: impl AsRef<Path>) -> Result<bool, Error> {
    let path = path.as_ref();
    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            ensure!(
                metadata.is_dir(),
                "refusing to remove non-directory {}",
                path.display()
            );

            fs::remove_dir_all(path)?;
            Ok(true)
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error.into()),
    }
}

/// Requires an existing real directory.
fn require_directory(path: impl AsRef<Path>) -> Result<(), Error> {
    let path = path.as_ref();
    ensure!(
        fs::symlink_metadata(path)?.is_dir(),
        "{} is not a real directory",
        path.display()
    );
    Ok(())
}

/// Requires an existing regular file.
fn require_regular_file(path: impl AsRef<Path>) -> Result<(), Error> {
    let path = path.as_ref();
    ensure!(
        fs::symlink_metadata(path)?.is_file(),
        "{} is not a regular file",
        path.display()
    );
    Ok(())
}

/// Synchronizes prior directory entry changes.
fn sync_directory(path: impl AsRef<Path>) -> Result<(), Error> {
    let path = path.as_ref();
    File::open(path)?
        .sync_all()
        .with_context(|| format!("synchronizing directory {}", path.display()))
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::io::Cursor;

    use serde_json::Value;
    use sha2::{Digest, Sha384};
    use tar::{Builder, Header};
    use tempfile::TempDir;
    use url::Url;
    use zstd::stream::encode_all;

    use trident_api::primitives::hash::Sha384Hash;

    use crate::{
        io_utils::file_reader::FileReader,
        osimage::cosi::{
            entries::CosiEntries,
            metadata::{CosiMetadata, ExtensionImage, Extensions, ImageFile},
        },
    };

    fn extension(
        id: &str,
        raw: &[u8],
        activation: ExtensionActivation,
    ) -> (ExtensionImage, Vec<u8>) {
        let compressed = encode_all(raw, 3).unwrap();
        (
            ExtensionImage {
                id: id.to_string(),
                image: ImageFile {
                    path: format!("images/extensions/{id}.raw.zst").into(),
                    compressed_size: compressed.len() as u64,
                    uncompressed_size: raw.len() as u64,
                    sha384: Sha384Hash::from(format!("{:x}", Sha384::digest(&compressed))),
                },
                uncompressed_sha384: Sha384Hash::from(format!("{:x}", Sha384::digest(raw))),
                path: None,
                activation,
            },
            compressed,
        )
    }

    fn cosi(
        sysexts: Vec<(ExtensionImage, Vec<u8>)>,
        confexts: Vec<(ExtensionImage, Vec<u8>)>,
    ) -> Cosi {
        let mut archive = Builder::new(Vec::new());
        for (extension, data) in sysexts.iter().chain(&confexts) {
            let mut header = Header::new_gnu();
            header.set_size(data.len() as u64);
            header.set_cksum();
            archive
                .append_data(&mut header, &extension.image.path, data.as_slice())
                .unwrap();
        }

        archive.finish().unwrap();

        Cosi {
            source: Url::parse("test://slot-store").unwrap(),
            metadata: CosiMetadata {
                extensions: Some(Extensions {
                    sysexts: sysexts
                        .into_iter()
                        .map(|(extension, _)| extension)
                        .collect(),
                    confexts: confexts
                        .into_iter()
                        .map(|(extension, _)| extension)
                        .collect(),
                }),
                ..Default::default()
            },
            metadata_sha384: Sha384Hash::from("0".repeat(96)),
            partitioning_info: None,
            reader: FileReader::Buffer(Cursor::new(archive.into_inner().unwrap())),
            entries: CosiEntries::default(),
        }
    }

    fn setup_store() -> (TempDir, ManagedSlotStore) {
        let temporary = tempfile::tempdir().unwrap();
        let store = ManagedSlotStore::new(temporary.path().join("store"));
        (temporary, store)
    }

    #[test]
    fn replacement_is_complete_manifest_last_and_removes_old_payloads() {
        let (_temporary, store) = setup_store();
        let target = store.root.join("b");
        fs::create_dir_all(target.join(SYSEXT_DIRECTORY)).unwrap();
        fs::create_dir_all(target.join(CONFEXT_DIRECTORY)).unwrap();
        fs::create_dir_all(target.join(STAGING_DIRECTORY)).unwrap();
        fs::write(target.join(MANIFEST_FILENAME), "old").unwrap();
        fs::write(target.join(PENDING_FILENAME), "").unwrap();
        fs::write(target.join(SYSEXT_DIRECTORY).join("old.raw"), "old").unwrap();
        fs::write(target.join(CONFEXT_DIRECTORY).join("old.raw"), "old").unwrap();

        let mut cosi = cosi(
            vec![extension(
                "tools",
                b"sysext bytes",
                ExtensionActivation::Automatic,
            )],
            vec![extension(
                "defaults",
                b"confext bytes",
                ExtensionActivation::Automatic,
            )],
        );

        store
            .replace_from_cosi(
                &mut cosi,
                ManagedSlot::B,
                ManagedSlot::A,
                Some(ManagedSlot::A),
            )
            .unwrap();

        assert_eq!(
            fs::read(target.join(SYSEXT_DIRECTORY).join("tools.raw")).unwrap(),
            b"sysext bytes"
        );

        assert_eq!(
            fs::read(target.join(CONFEXT_DIRECTORY).join("defaults.raw")).unwrap(),
            b"confext bytes"
        );

        assert!(!target.join(SYSEXT_DIRECTORY).join("old.raw").exists());
        assert!(!target.join(CONFEXT_DIRECTORY).join("old.raw").exists());
        assert!(!target.join(STAGING_DIRECTORY).exists());
        assert!(!target.join(MANIFEST_TEMP_FILENAME).exists());
        assert!(target.join(PENDING_FILENAME).is_file());

        let manifest: Value =
            serde_json::from_slice(&fs::read(target.join(MANIFEST_FILENAME)).unwrap()).unwrap();
        assert_eq!(manifest["version"], 1);
        assert_eq!(manifest["sysexts"][0]["name"], "tools");
        assert_eq!(manifest["confexts"][0]["name"], "defaults");
    }

    #[test]
    fn replacement_protects_slots_ownership_and_unsupported_policy() {
        let (_temporary, store) = setup_store();
        let mut empty = cosi(Vec::new(), Vec::new());

        store
            .replace_from_cosi(&mut empty, ManagedSlot::A, ManagedSlot::A, None)
            .unwrap_err();
        store
            .replace_from_cosi(
                &mut empty,
                ManagedSlot::B,
                ManagedSlot::A,
                Some(ManagedSlot::B),
            )
            .unwrap_err();
        assert!(!store.root.exists());

        let target = store.root.join("b");
        fs::create_dir_all(&target).unwrap();
        fs::write(target.join("operator-owned"), "keep").unwrap();
        store
            .replace_from_cosi(&mut empty, ManagedSlot::B, ManagedSlot::A, None)
            .unwrap_err();

        assert_eq!(
            fs::read_to_string(target.join("operator-owned")).unwrap(),
            "keep"
        );

        fs::remove_dir_all(&store.root).unwrap();
        let mut explicit = cosi(
            vec![extension(
                "tools",
                b"explicit",
                ExtensionActivation::Explicit,
            )],
            Vec::new(),
        );

        store
            .replace_from_cosi(&mut explicit, ManagedSlot::B, ManagedSlot::A, None)
            .unwrap_err();
        assert!(!store.root.exists());

        let (mut placed, data) = extension("tools", b"placed", ExtensionActivation::Automatic);
        placed.path = Some("/var/lib/extensions/tools.raw".into());
        let mut placed = cosi(vec![(placed, data)], Vec::new());
        store
            .replace_from_cosi(&mut placed, ManagedSlot::B, ManagedSlot::A, None)
            .unwrap_err();
        assert!(!store.root.exists());
    }

    #[test]
    fn failed_replacement_is_invalidated_and_retryable() {
        let (_temporary, store) = setup_store();
        let target = store.root.join("b");
        fs::create_dir_all(target.join(SYSEXT_DIRECTORY)).unwrap();
        fs::create_dir_all(target.join(STAGING_DIRECTORY)).unwrap();
        fs::write(target.join(MANIFEST_FILENAME), "old").unwrap();
        fs::write(target.join(PENDING_FILENAME), "").unwrap();
        fs::write(target.join(SYSEXT_DIRECTORY).join("old.raw"), "old").unwrap();

        let (mut bad, data) = extension("tools", b"new payload", ExtensionActivation::Automatic);
        bad.uncompressed_sha384 = Sha384Hash::from("0".repeat(96));
        let mut bad_cosi = cosi(vec![(bad, data)], Vec::new());
        store
            .replace_from_cosi(&mut bad_cosi, ManagedSlot::B, ManagedSlot::A, None)
            .unwrap_err();

        assert!(!target.join(MANIFEST_FILENAME).exists());
        assert!(!target.join(PENDING_FILENAME).exists());
        assert!(!target.join(STAGING_DIRECTORY).exists());
        assert_eq!(
            fs::read_to_string(target.join(SYSEXT_DIRECTORY).join("old.raw")).unwrap(),
            "old"
        );

        let mut retry = cosi(
            vec![extension(
                "tools",
                b"new payload",
                ExtensionActivation::Automatic,
            )],
            Vec::new(),
        );

        store
            .replace_from_cosi(&mut retry, ManagedSlot::B, ManagedSlot::A, None)
            .unwrap();

        assert_eq!(
            fs::read(target.join(SYSEXT_DIRECTORY).join("tools.raw")).unwrap(),
            b"new payload"
        );

        assert!(!target.join(SYSEXT_DIRECTORY).join("old.raw").exists());
    }
}
