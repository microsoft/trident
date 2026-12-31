use std::{
    collections::{btree_map::Entry, BTreeMap, BTreeSet},
    ffi::OsStr,
    fs, io,
    os::unix::fs::{FileTypeExt, MetadataExt},
    path::{Path, PathBuf},
};

use anyhow::{ensure, Context, Error};
use log::{debug, info};

use osutils::blkid;
use trident_api::{status::ServicingType, BlockDeviceId};

use crate::engine::EngineContext;

pub(crate) fn reconcile_uuid_aliases(ctx: &EngineContext) -> Result<(), Error> {
    if ctx.servicing_type != ServicingType::CleanInstall || ctx.is_stream_image {
        return Ok(());
    }

    let aliases = match fs::read_dir("/dev/disk/by-uuid") {
        Ok(aliases) => aliases,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };

    let devices = owned_device_paths(ctx)?
        .into_iter()
        .map(|path| {
            let metadata = fs::metadata(&path)
                .with_context(|| format!("Failed to inspect '{}'", path.display()))?;
            ensure!(
                metadata.file_type().is_block_device(),
                "'{}' is not a block device",
                path.display()
            );
            Ok((metadata.rdev(), path))
        })
        .collect::<Result<BTreeMap<_, _>, Error>>()?;

    reconcile_uuid_aliases_inner(aliases, &devices, inspect_alias, blkid::probe_uuid_encoded)
}

fn reconcile_uuid_aliases_inner(
    aliases: fs::ReadDir,
    devices: &BTreeMap<u64, PathBuf>,
    mut inspect_alias: impl FnMut(&Path) -> Result<Option<(u64, u64)>, Error>,
    mut probe_uuid: impl FnMut(&Path) -> Result<Option<String>, Error>,
) -> Result<(), Error> {
    let mut uuids = BTreeMap::new();

    for entry in aliases {
        let alias = entry?.path();
        let Some((device_number, inode)) = inspect_alias(&alias)? else {
            continue;
        };
        let Some(device) = devices.get(&device_number) else {
            continue;
        };

        ensure!(
            fs::metadata(device)?.rdev() == device_number,
            "Device changed: '{}'",
            device.display()
        );

        let uuid = match uuids.entry(device_number) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => entry.insert(probe_uuid(device)?),
        };

        let Some(uuid) = uuid.as_deref() else {
            debug!(
                "Skipping UUID alias '{}': no filesystem UUID was returned for '{}'",
                alias.display(),
                device.display()
            );
            continue;
        };

        if alias.file_name() == Some(OsStr::new(uuid)) {
            continue;
        }

        if inspect_alias(&alias)? != Some((device_number, inode)) {
            continue;
        }

        ensure!(
            fs::metadata(device)?.rdev() == device_number,
            "Device changed: '{}'",
            device.display()
        );

        match fs::remove_file(&alias) {
            Ok(()) => info!(
                "Removed stale UUID alias '{}': device='{}', actual UUID={:?}",
                alias.display(),
                device.display(),
                uuid
            ),
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => {
                return Err(error)
                    .with_context(|| format!("Failed to remove '{}'", alias.display()));
            }
        }
    }

    Ok(())
}

fn inspect_alias(path: &Path) -> Result<Option<(u64, u64)>, Error> {
    let link = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    };

    if !link.file_type().is_symlink() {
        return Ok(None);
    }

    let target = match fs::metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    };

    Ok(target
        .file_type()
        .is_block_device()
        .then_some((target.rdev(), link.ino())))
}

fn owned_device_paths(ctx: &EngineContext) -> Result<BTreeSet<PathBuf>, Error> {
    let device_path = |id: &BlockDeviceId| -> Result<PathBuf, Error> {
        if let Some(verity) = ctx
            .spec
            .storage
            .verity
            .iter()
            .find(|verity| &verity.id == id)
        {
            return Ok(verity.temporary_device_path());
        }

        ctx.get_block_device_path(id)
            .with_context(|| format!("Missing block-device path for '{id}'"))
    };

    ctx.storage_graph
        .managed_device_ids()
        .map(device_path)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::os::unix::fs::symlink;

    use anyhow::bail;
    use tempfile::TempDir;

    // Regular files stand in for block devices; only the block-type check is mocked.
    fn inspect_test_alias(path: &Path) -> Result<Option<(u64, u64)>, Error> {
        let link = fs::symlink_metadata(path)?;
        if !link.file_type().is_symlink() {
            return Ok(None);
        }
        Ok(Some((fs::metadata(path)?.rdev(), link.ino())))
    }

    fn fixture() -> (TempDir, PathBuf, BTreeMap<u64, PathBuf>) {
        let dir = TempDir::new().unwrap();
        let device = dir.path().join("device");
        fs::write(&device, []).unwrap();
        let aliases = dir.path().join("by-uuid");
        fs::create_dir(&aliases).unwrap();
        let devices = BTreeMap::from([(fs::metadata(&device).unwrap().rdev(), device)]);
        (dir, aliases, devices)
    }

    #[test]
    fn test_reconcile_removes_only_stale_managed_aliases_and_caches_probe() {
        let (_dir, aliases, devices) = fixture();
        let device = devices.values().next().unwrap();
        for name in ["current", "stale", "also-stale"] {
            symlink(device, aliases.join(name)).unwrap();
        }
        fs::write(aliases.join("not-a-link"), []).unwrap();
        let mut probes = 0;

        reconcile_uuid_aliases_inner(
            fs::read_dir(&aliases).unwrap(),
            &devices,
            inspect_test_alias,
            |path| {
                assert_eq!(path, device);
                probes += 1;
                Ok(Some("current".into()))
            },
        )
        .unwrap();

        assert_eq!(probes, 1);
        assert!(aliases.join("current").is_symlink());
        assert!(!aliases.join("stale").is_symlink());
        assert!(!aliases.join("also-stale").is_symlink());
        assert!(aliases.join("not-a-link").is_file());
    }

    #[test]
    fn test_reconcile_preserves_unmanaged_aliases_without_probing() {
        let (_dir, aliases, devices) = fixture();
        symlink(devices.values().next().unwrap(), aliases.join("unmanaged")).unwrap();

        reconcile_uuid_aliases_inner(
            fs::read_dir(&aliases).unwrap(),
            &BTreeMap::new(),
            inspect_test_alias,
            |_| panic!("unmanaged devices must not be probed"),
        )
        .unwrap();

        assert!(aliases.join("unmanaged").is_symlink());
    }

    #[test]
    fn test_reconcile_preserves_aliases_after_inconclusive_probe() {
        let (_dir, aliases, devices) = fixture();
        for name in ["first", "second"] {
            symlink(devices.values().next().unwrap(), aliases.join(name)).unwrap();
        }
        let mut probes = 0;

        reconcile_uuid_aliases_inner(
            fs::read_dir(&aliases).unwrap(),
            &devices,
            inspect_test_alias,
            |_| {
                probes += 1;
                Ok(None)
            },
        )
        .unwrap();

        assert_eq!(probes, 1);
        assert!(aliases.join("first").is_symlink());
        assert!(aliases.join("second").is_symlink());
    }

    #[test]
    fn test_reconcile_preserves_replaced_alias() {
        let (dir, aliases, devices) = fixture();
        let alias = aliases.join("stale");
        let replacement = dir.path().join("replacement");
        let device = devices.values().next().unwrap();
        symlink(device, &alias).unwrap();
        symlink(device, &replacement).unwrap();

        reconcile_uuid_aliases_inner(
            fs::read_dir(&aliases).unwrap(),
            &devices,
            inspect_test_alias,
            |_| {
                fs::rename(&replacement, &alias).unwrap();
                Ok(Some("current".into()))
            },
        )
        .unwrap();

        assert!(alias.is_symlink());
    }

    #[test]
    fn test_reconcile_propagates_probe_failure_without_removing_alias() {
        let (_dir, aliases, devices) = fixture();
        let alias = aliases.join("stale");
        symlink(devices.values().next().unwrap(), &alias).unwrap();

        let error = reconcile_uuid_aliases_inner(
            fs::read_dir(&aliases).unwrap(),
            &devices,
            inspect_test_alias,
            |_| bail!("probe failed"),
        )
        .unwrap_err();

        assert_eq!(error.to_string(), "probe failed");
        assert!(alias.is_symlink());
    }

    #[test]
    fn test_inspect_alias_skips_non_block_targets_and_missing_entries() {
        let (dir, aliases, devices) = fixture();
        let regular = devices.values().next().unwrap();
        let alias = aliases.join("regular-target");
        symlink(regular, &alias).unwrap();
        let broken = aliases.join("broken");
        symlink(dir.path().join("missing"), &broken).unwrap();

        for path in [regular.as_path(), &alias, &broken, &aliases.join("missing")] {
            assert_eq!(inspect_alias(path).unwrap(), None);
        }
    }
}
