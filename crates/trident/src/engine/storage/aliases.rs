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

    let devices = owned_device_paths(ctx)?
        .into_iter()
        .map(|path| {
            let metadata = fs::metadata(&path)?;
            ensure!(
                metadata.file_type().is_block_device(),
                "'{}' is not a block device",
                path.display()
            );
            Ok((metadata.rdev(), path))
        })
        .collect::<Result<BTreeMap<_, _>, Error>>()?;

    let aliases = match fs::read_dir("/dev/disk/by-uuid") {
        Ok(aliases) => aliases,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };

    let mut uuids = BTreeMap::new();

    for entry in aliases {
        let alias = entry?.path();
        let Some((device_id, inode)) = inspect_alias(&alias)? else {
            continue;
        };
        let Some(device) = devices.get(&device_id) else {
            continue;
        };

        ensure!(
            fs::metadata(device)?.rdev() == device_id,
            "Device changed: '{}'",
            device.display()
        );

        let uuid = match uuids.entry(device_id) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => entry.insert(blkid::probe_uuid_encoded(device)?),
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

        if inspect_alias(&alias)? != Some((device_id, inode)) {
            continue;
        }

        ensure!(
            fs::metadata(device)?.rdev() == device_id,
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
    let mut paths = BTreeSet::new();

    for disk in &ctx.spec.storage.disks {
        for partition in &disk.partitions {
            paths.insert(device_path(ctx, &partition.id)?);
        }
    }

    for raid in &ctx.spec.storage.raid.software {
        paths.insert(raid.device_path());
    }

    if let Some(encryption) = &ctx.spec.storage.encryption {
        for volume in &encryption.volumes {
            paths.insert(volume.device_path());
        }
    }

    for verity in &ctx.spec.storage.verity {
        paths.insert(verity.temporary_device_path());
        paths.insert(device_path(ctx, &verity.data_device_id)?);
        paths.insert(device_path(ctx, &verity.hash_device_id)?);
    }

    for filesystem in &ctx.filesystems {
        if filesystem.as_adopted().is_some() {
            continue;
        }

        let Some(id) = filesystem.device_id() else {
            continue;
        };

        if ctx
            .spec
            .storage
            .verity
            .iter()
            .any(|verity| &verity.id == id)
        {
            continue;
        }

        if filesystem.as_image().is_some()
            && filesystem.mount_point_path() == Some(ctx.esp_mount_path.as_path())
            && ctx.storage_graph.is_adopted(id).unwrap_or_default()
        {
            continue;
        }

        paths.insert(device_path(ctx, id)?);
    }

    for swap in &ctx.spec.storage.swap {
        paths.insert(device_path(ctx, &swap.device_id)?);
    }

    Ok(paths)
}

fn device_path(ctx: &EngineContext, id: &BlockDeviceId) -> Result<PathBuf, Error> {
    ctx.get_block_device_path(id)
        .with_context(|| format!("Missing block-device path for '{id}'"))
}
