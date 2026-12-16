use std::{fs, path::Path};

use anyhow::{bail, Context, Error};
use log::{debug, info, trace};
use uuid::Uuid;

use osmodifier::{BootConfig, IdentifiedPartition, OsModifierContext, Overlay, Verity};
use osutils::{
    blkid,
    grub::GrubConfig,
    grub_mkconfig::GrubMkConfigScript,
    osrelease::{AzureLinuxRelease, Distro, OsRelease},
};
use trident_api::{
    config::Selinux,
    constants::{
        BOOT_MOUNT_POINT_PATH, ESP_EFI_DIRECTORY, GRUB2_CONFIG_FILENAME,
        GRUB2_CONFIG_RELATIVE_PATH, ROOT_MOUNT_POINT_PATH, TRIDENT_OVERLAY_LOWER_RELATIVE_PATH,
        TRIDENT_OVERLAY_PATH, TRIDENT_OVERLAY_UPPER_RELATIVE_PATH,
        TRIDENT_OVERLAY_WORK_RELATIVE_PATH,
    },
};

use crate::engine::{boot::get_update_esp_dir_name, storage::verity, EngineContext};

/// Updates the boot filesystem UUID on the search command inside the GRUB
/// config.
fn update_grub_config_esp(
    grub_config_path: &Path,
    boot_fs_uuid: &Uuid,
    image_distro: &Distro,
) -> Result<(), Error> {
    debug!(
        "Updating ESP GRUB config at path '{}' with UUID '{}'",
        grub_config_path.display(),
        boot_fs_uuid
    );
    let mut grub_config = GrubConfig::read(grub_config_path)?;
    if image_distro.is_azl4() {
        grub_config.update_search_with_fallback(boot_fs_uuid)?;
    } else {
        grub_config.update_search(boot_fs_uuid)?;
    }
    grub_config.write()
}

pub(super) fn update_configs(ctx: &EngineContext) -> Result<(), Error> {
    // Get the root block device path
    let root_device_path = ctx
        .get_root_block_device_path()
        .context("Cannot find the root block device path")?;
    if root_device_path.as_os_str().is_empty() {
        bail!("Root device path is none");
    }

    // Find the block device which holds /boot
    let boot_filesystem = ctx
        .spec
        .storage
        .path_to_filesystem(BOOT_MOUNT_POINT_PATH)
        .context("Failed to find filesystem for boot block device")?;

    let boot_block_device_id = &boot_filesystem
        .device_id
        .clone()
        .context("Failed to get device_id for boot block device")?;
    let boot_block_device_path = ctx
        .get_block_device_path(boot_block_device_id)
        .context("Failed to find boot block device")?;

    let boot_uuid = blkid::get_filesystem_uuid(boot_block_device_path)?;
    let boot_grub_config_path = Path::new(ROOT_MOUNT_POINT_PATH).join(GRUB2_CONFIG_RELATIVE_PATH);

    // Update GRUB config on the boot device (volume holding /boot)
    // Prefer image metadata while preserving the legacy AZL3 compatibility case.
    let image_distro = grub_config_distro(
        ctx.image.as_ref().map(|image| image.os_release()),
        &ctx.host_os_release,
    );
    match image_distro {
        Distro::AzureLinux(AzureLinuxRelease::AzL3 | AzureLinuxRelease::AzL4) => {
            update_grub_config(ctx, &root_device_path, &boot_grub_config_path)?;
        }

        d => bail!("Unsupported distro for GRUB config update: {d:?}"),
    }

    // Update GRUB config on the ESP
    let bootentry_config_path = ctx
        .esp_mount_path
        .as_path()
        .join(ESP_EFI_DIRECTORY)
        .join(get_update_esp_dir_name(ctx).context("Failed to get update install ID")?)
        .join(GRUB2_CONFIG_FILENAME);

    update_grub_config_esp(&bootentry_config_path, &boot_uuid, &image_distro).context(format!(
        "Failed to update GRUB config at path '{}'",
        bootentry_config_path.display()
    ))
}

/// Preserves versionless AZL3 image compatibility without masking explicit versions.
fn grub_config_distro(image: Option<&OsRelease>, host: &OsRelease) -> Distro {
    let Some(image) = image else {
        return host.get_distro();
    };
    if image.version_id.is_none()
        && host.get_distro().is_azl3()
        && image.id == host.id
        && image.variant_id == host.variant_id
    {
        return Distro::AzureLinux(AzureLinuxRelease::AzL3);
    }
    image.get_distro()
}

/// Updates the GRUB config for Azure Linux (3.0 and 4.0) using OS modifier.
fn update_grub_config(
    ctx: &EngineContext,
    root_device_path: &Path,
    boot_grub_config_path: &Path,
) -> Result<(), Error> {
    let is_azl4 = ctx.image_distro().is_azl4();
    // AZL3 sources /etc/default/grub.d/*.cfg, while AZL4's native defaults do not.
    // Keep AZL3's drop-in; AZL4 applies the flag through BootConfig below.
    if ctx.spec.os.netplan.is_some() && !is_azl4 {
        info!("Disabling default cloud-init network config");
        let mut disable_default_cloud_init_network = GrubMkConfigScript::new("prefer-netplan");
        disable_default_cloud_init_network.add_kv_param("network-config", "disabled");
        disable_default_cloud_init_network
            .write()
            .context("Failed to disable default cloud-init network config")?;
    }

    debug!("Updating GRUB config with OS modifier");

    // OS modifier will read values of verity, selinux, root device, and overlay from original GRUB config
    // stamp them into /etc/default/grub and regenerate the GRUB config using grub-mkconfig.
    // Log the contents of the GRUB config first.
    let grub_config = fs::read_to_string(boot_grub_config_path)?;
    trace!(
        "Contents of GRUB config at path '{}':\n{}",
        boot_grub_config_path.display(),
        grub_config
    );

    let osmod_ctx = OsModifierContext::default();
    osmodifier::update_default_grub(&osmod_ctx)?;

    let updated_grub_config = fs::read_to_string(boot_grub_config_path)?;
    trace!(
        "Contents of GRUB config at path '{}' updated with OS modifier:\n{}",
        boot_grub_config_path.display(),
        updated_grub_config
    );

    // If SELinux is provided in engine context, overwrite SELinux in GRUB config
    let selinux_config = ctx
        .spec
        .os
        .selinux
        .mode
        .map(|mode| Selinux { mode: Some(mode) });

    // If root-verity is provided in engine context, overwrite it in GRUB config
    let root_device_id = ctx
        .spec
        .storage
        .path_to_filesystem(ROOT_MOUNT_POINT_PATH)
        .and_then(|m| m.device_id.clone())
        .context("Failed to find mount point for root block device")?;

    let verity = ctx
        .spec
        .storage
        .verity
        .iter()
        .find(|device| device.id == *root_device_id)
        .map(|verity_device| {
            let (verity_data_path, verity_hash_path) =
                verity::get_verity_device_paths(ctx, verity_device)
                    .context("Failed to get verity-related device paths")?;

            let verity_data_path_str = verity_data_path
                .to_str()
                .context("Failed to convert verity_data_path to string")?;

            let verity_hash_path_str = verity_hash_path
                .to_str()
                .context("Failed to convert verity_hash_path to string")?;

            Ok::<Verity, anyhow::Error>(Verity {
                id: verity_device.id.clone(),
                name: verity_device.name.to_string(),
                data_device: verity_data_path_str.to_string(),
                hash_device: verity_hash_path_str.to_string(),
                corruption_option: None,
            })
        })
        .transpose()?;

    // If overlay is provided in engine context, overwrite overlay in GRUB config
    let overlays = ctx
        .spec
        .storage
        .mount_points_by_path()
        .get(Path::new(TRIDENT_OVERLAY_PATH))
        .map(|overlay_mount_point| {
            overlay_mount_point
                .device_id
                .as_ref()
                .map(|device_id| {
                    let overlay_device_path = ctx
                        .get_block_device_path(device_id)
                        .context(format!("Failed to find overlay device {device_id}"))?;

                    let volume_value = overlay_device_path.to_str().context(format!(
                        "Failed to convert mount device path '{}' to string",
                        overlay_device_path.display()
                    ))?;

                    let partition = IdentifiedPartition {
                        id: volume_value.to_string(),
                    };

                    Ok::<Overlay, anyhow::Error>(Overlay {
                        lower_dir: TRIDENT_OVERLAY_LOWER_RELATIVE_PATH.into(),
                        upper_dir: TRIDENT_OVERLAY_UPPER_RELATIVE_PATH.into(),
                        work_dir: TRIDENT_OVERLAY_WORK_RELATIVE_PATH.into(),
                        partition,
                    })
                })
                .transpose()
        })
        .transpose()?
        .into_iter()
        .flatten()
        .collect::<Vec<_>>();

    let root_device_str = root_device_path
        .to_str()
        .context("Failed to convert root device path to string")?;

    let config: BootConfig = BootConfig {
        selinux: selinux_config,
        overlays,
        verity,
        root_device: Some(root_device_str.to_string()),
        disable_cloud_init_networking: is_azl4 && ctx.spec.os.netplan.is_some(),
    };

    osmodifier::modify_boot(&osmod_ctx, &config)
        .context("Failed to apply boot configuration modifications")?;

    debug!("Finished updating GRUB config for Azure Linux 3.0 with OS modifier");

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_esp_search_fallback_only_for_azl4_image() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("grub.cfg");
        let old_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
        let new_uuid = Uuid::parse_str("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb").unwrap();
        for contents in [
            format!("search --set=root --future-flag --fs-uuid {old_uuid}\n"),
            format!("search --fs-uuid --set=root {old_uuid}\n"),
        ] {
            for release in [AzureLinuxRelease::AzL3, AzureLinuxRelease::AzL4] {
                fs::write(&path, &contents).unwrap();
                let result = update_grub_config_esp(&path, &new_uuid, &Distro::AzureLinux(release));

                if release == AzureLinuxRelease::AzL4 {
                    result.unwrap();
                    assert_eq!(
                        fs::read_to_string(&path).unwrap(),
                        contents.replace(old_uuid, &new_uuid.to_string())
                    );
                } else {
                    let error = result.unwrap_err();
                    assert!(error.to_string().contains("Unable to find search command"));
                    assert_eq!(fs::read_to_string(&path).unwrap(), contents);
                }
            }
        }
    }

    #[test]
    fn test_grub_config_distro_preserves_versionless_azl3() {
        let host = OsRelease {
            id: Some("azurelinux".to_string()),
            version_id: Some("3.0".to_string()),
            ..Default::default()
        };
        let image = OsRelease {
            version_id: None,
            ..host.clone()
        };
        let expected = Distro::AzureLinux(AzureLinuxRelease::AzL3);
        assert_eq!(grub_config_distro(Some(&image), &host), expected);
        assert_eq!(grub_config_distro(None, &host), expected);
    }

    #[test]
    fn test_grub_config_distro_does_not_mask_image_metadata() {
        let azl4 = Distro::AzureLinux(AzureLinuxRelease::AzL4);
        let unknown_azl = Distro::AzureLinux(AzureLinuxRelease::Other);
        for (version, id, variant, host_version, expected) in [
            (Some("4.0"), "azurelinux", None, "3.0", azl4),
            (Some("5.0"), "azurelinux", None, "3.0", unknown_azl),
            (None, "ubuntu", None, "3.0", Distro::Ubuntu),
            (None, "azurelinux", Some("different"), "3.0", unknown_azl),
            (None, "azurelinux", None, "4.0", unknown_azl),
        ] {
            let host = OsRelease {
                id: Some("azurelinux".to_string()),
                version_id: Some(host_version.to_string()),
                ..Default::default()
            };
            let image = OsRelease {
                id: Some(id.to_string()),
                version_id: version.map(str::to_string),
                variant_id: variant.map(str::to_string),
                ..Default::default()
            };
            assert_eq!(
                grub_config_distro(Some(&image), &host),
                expected,
                "image={image:?}, host={host:?}"
            );
        }
    }
}

#[cfg(feature = "functional-test")]
#[cfg_attr(not(test), allow(unused_imports, dead_code))]
pub(crate) mod functional_test {
    use super::*;

    use std::path::PathBuf;

    use const_format::formatcp;
    use maplit::btreemap;

    use crate::engine::{boot::get_update_esp_dir_name, storage::raid};

    use osutils::{
        block_devices,
        filesystems::MkfsFileSystemType,
        lsblk::{self, BlockDevice, BlockDeviceType, PartitionTableType},
        mdadm, mkfs,
        osrelease::OsRelease,
        repart::{RepartEmptyMode, SystemdRepartInvoker},
        testutils::repart::{
            self, DISK_SIZE, PART1_SIZE, PART2_SIZE, PART3_SIZE, TEST_DISK_DEVICE_PATH,
        },
        udevadm,
    };
    use pytest_gen::functional_test;
    use trident_api::{
        config::{
            self, AbUpdate, AbVolumePair, Disk, FileSystem, FileSystemSource, HostConfiguration,
            MountOptions, MountPoint, Partition, PartitionType, RaidLevel, SoftwareRaidArray,
        },
        constants::DEFAULT_ESP_MOUNT_POINT_PATH,
        status::ServicingType,
    };

    struct DropFile(PathBuf);
    impl Drop for DropFile {
        fn drop(&mut self) {
            if let Err(e) = fs::remove_file(&self.0) {
                eprintln!("Failed to remove file '{}': {}", self.0.display(), e);
            }
        }
    }

    fn setup_mock_grub_configs(ctx: &EngineContext) -> (DropFile, DropFile) {
        let grub_esp = include_str!("test_files/grub_esp.cfg");
        let grub_boot = include_str!("test_files/grub_boot.cfg");

        let grub_esp_path = Path::new(DEFAULT_ESP_MOUNT_POINT_PATH)
            .join(ESP_EFI_DIRECTORY)
            .join(get_update_esp_dir_name(ctx).expect("Failed to get update esp dir name"))
            .join(GRUB2_CONFIG_FILENAME);
        let grub_boot_path = Path::new(ROOT_MOUNT_POINT_PATH).join(GRUB2_CONFIG_RELATIVE_PATH);

        fs::create_dir_all(grub_esp_path.parent().unwrap())
            .expect("Failed to create directory for grub esp config");
        fs::create_dir_all(grub_boot_path.parent().unwrap())
            .expect("Failed to create directory for grub boot config");

        fs::write(&grub_esp_path, grub_esp).expect("Failed to write grub esp config");
        let drop_file_esp = DropFile(grub_esp_path.clone());
        fs::write(&grub_boot_path, grub_boot).expect("Failed to write grub boot config");
        let drop_file_boot = DropFile(grub_boot_path.clone());

        (drop_file_esp, drop_file_boot)
    }

    pub fn test_execute_and_resulting_layout(is_single_disk_raid: bool, unequal_partitions: bool) {
        let disk_bus_path = PathBuf::from(TEST_DISK_DEVICE_PATH);

        let mut partition_definition = repart::generate_partition_definition_esp_root_generic();
        let mut part3_size = PART2_SIZE;
        if is_single_disk_raid & !unequal_partitions {
            partition_definition =
                repart::generate_partition_definition_esp_root_raid_single_disk();
        } else if is_single_disk_raid & unequal_partitions {
            partition_definition =
                repart::generate_partition_definition_esp_root_raid_single_disk_unequal();
            part3_size = PART3_SIZE;
        }

        let repart = SystemdRepartInvoker::new(&disk_bus_path, RepartEmptyMode::Force)
            .with_partition_entries(partition_definition.clone());

        let partitions = repart.execute().unwrap();
        udevadm::settle().unwrap();

        if is_single_disk_raid {
            assert_eq!(partitions.len(), 4);
        } else {
            assert_eq!(partitions.len(), 3);
        }

        let part1 = &partitions[0];
        let part1_start = 1024 * 1024;
        assert_eq!(part1.start, part1_start);
        assert_eq!(part1.size, PART1_SIZE);

        let part2 = &partitions[1];
        let part2_start = part1_start + PART1_SIZE;
        assert_eq!(part2.start, part2_start);
        assert_eq!(part2.size, PART2_SIZE);

        if is_single_disk_raid {
            let part3 = &partitions[2];
            let part3_start = part2_start + PART2_SIZE;
            assert_eq!(part3.start, part3_start);
            assert_eq!(part3.size, part3_size);
            let part4 = &partitions[3];
            assert_eq!(part4.start, part3_start + part3_size);
            assert_eq!(
                part4.size,
                16 * 1024 * 1024 * 1024
                    - part1_start
                    - PART1_SIZE
                    - PART2_SIZE
                    - part3_size
                    - 20 * 1024 // 16 GiB disk - 1 MiB prefix - 50 MiB ESP - 20 KiB (rounding?)
            );

            let block_device = lsblk::get(&disk_bus_path).unwrap();
            let expected_block_device = BlockDevice {
                name: TEST_DISK_DEVICE_PATH.into(),
                kernel_name: TEST_DISK_DEVICE_PATH.into(),
                path: Some(TEST_DISK_DEVICE_PATH.into()),
                ptuuid: block_device.ptuuid.clone(),
                size: DISK_SIZE,
                partition_table_type: Some(PartitionTableType::Gpt),
                readonly: false,
                blkdev_type: BlockDeviceType::Disk,
                children: vec![
                    BlockDevice {
                        name: formatcp!("{TEST_DISK_DEVICE_PATH}1").into(),
                        kernel_name: formatcp!("{TEST_DISK_DEVICE_PATH}1").into(),
                        path: Some(formatcp!("{TEST_DISK_DEVICE_PATH}1").into()),
                        part_uuid: Some(part1.uuid.into()),
                        ptuuid: if osutils::osrelease::is_azl4().unwrap() {
                            block_device.ptuuid.clone()
                        } else {
                            None
                        },
                        partn: Some(1),
                        size: part1.size,
                        parent_kernel_name: Some(PathBuf::from(TEST_DISK_DEVICE_PATH)),
                        partition_table_type: osutils::osrelease::is_azl4()
                            .unwrap()
                            .then_some(PartitionTableType::Gpt),
                        readonly: false,
                        blkdev_type: BlockDeviceType::Partition,
                        ..Default::default()
                    },
                    BlockDevice {
                        name: formatcp!("{TEST_DISK_DEVICE_PATH}2").into(),
                        kernel_name: formatcp!("{TEST_DISK_DEVICE_PATH}2").into(),
                        path: Some(formatcp!("{TEST_DISK_DEVICE_PATH}2").into()),
                        part_uuid: Some(part2.uuid.into()),
                        ptuuid: if osutils::osrelease::is_azl4().unwrap() {
                            block_device.ptuuid.clone()
                        } else {
                            None
                        },
                        partn: Some(2),
                        size: part2.size,
                        parent_kernel_name: Some(PathBuf::from(TEST_DISK_DEVICE_PATH)),
                        partition_table_type: osutils::osrelease::is_azl4()
                            .unwrap()
                            .then_some(PartitionTableType::Gpt),
                        readonly: false,
                        blkdev_type: BlockDeviceType::Partition,
                        ..Default::default()
                    },
                    BlockDevice {
                        name: formatcp!("{TEST_DISK_DEVICE_PATH}3").into(),
                        kernel_name: formatcp!("{TEST_DISK_DEVICE_PATH}3").into(),
                        path: Some(formatcp!("{TEST_DISK_DEVICE_PATH}3").into()),
                        part_uuid: Some(part3.uuid.into()),
                        ptuuid: if osutils::osrelease::is_azl4().unwrap() {
                            block_device.ptuuid.clone()
                        } else {
                            None
                        },
                        partn: Some(3),
                        size: part3.size,
                        parent_kernel_name: Some(PathBuf::from(TEST_DISK_DEVICE_PATH)),
                        partition_table_type: osutils::osrelease::is_azl4()
                            .unwrap()
                            .then_some(PartitionTableType::Gpt),
                        readonly: false,
                        blkdev_type: BlockDeviceType::Partition,
                        ..Default::default()
                    },
                    BlockDevice {
                        name: formatcp!("{TEST_DISK_DEVICE_PATH}4").into(),
                        kernel_name: formatcp!("{TEST_DISK_DEVICE_PATH}4").into(),
                        path: Some(formatcp!("{TEST_DISK_DEVICE_PATH}4").into()),
                        part_uuid: Some(part4.uuid.into()),
                        ptuuid: if osutils::osrelease::is_azl4().unwrap() {
                            block_device.ptuuid.clone()
                        } else {
                            None
                        },
                        partn: Some(4),
                        size: part4.size,
                        parent_kernel_name: Some(PathBuf::from(TEST_DISK_DEVICE_PATH)),
                        partition_table_type: osutils::osrelease::is_azl4()
                            .unwrap()
                            .then_some(PartitionTableType::Gpt),
                        readonly: false,
                        blkdev_type: BlockDeviceType::Partition,
                        ..Default::default()
                    },
                ],
                ..Default::default()
            };

            assert_eq!(expected_block_device, block_device);
        } else {
            let part3 = &partitions[2];
            assert_eq!(part3.start, part2_start + PART2_SIZE);
            assert_eq!(
                part3.size,
                16 * 1024 * 1024 * 1024 - part1_start - PART1_SIZE - PART2_SIZE - 20 * 1024 // 16 GiB disk - 1 MiB prefix - 50 MiB ESP - 20 KiB (rounding?)
            );

            udevadm::settle().unwrap();

            let block_device = lsblk::get(&disk_bus_path).unwrap();
            let expected_block_device = BlockDevice {
                name: TEST_DISK_DEVICE_PATH.into(),
                kernel_name: TEST_DISK_DEVICE_PATH.into(),
                path: Some(TEST_DISK_DEVICE_PATH.into()),
                ptuuid: block_device.ptuuid.clone(),
                size: DISK_SIZE,
                partition_table_type: Some(PartitionTableType::Gpt),
                readonly: false,
                blkdev_type: BlockDeviceType::Disk,
                children: vec![
                    BlockDevice {
                        name: formatcp!("{TEST_DISK_DEVICE_PATH}1").into(),
                        kernel_name: formatcp!("{TEST_DISK_DEVICE_PATH}1").into(),
                        path: Some(formatcp!("{TEST_DISK_DEVICE_PATH}1").into()),
                        part_uuid: Some(part1.uuid.into()),
                        ptuuid: if osutils::osrelease::is_azl4().unwrap() {
                            block_device.ptuuid.clone()
                        } else {
                            None
                        },
                        partn: Some(1),
                        size: part1.size,
                        parent_kernel_name: Some(PathBuf::from(TEST_DISK_DEVICE_PATH)),
                        partition_table_type: osutils::osrelease::is_azl4()
                            .unwrap()
                            .then_some(PartitionTableType::Gpt),
                        readonly: false,
                        blkdev_type: BlockDeviceType::Partition,
                        ..Default::default()
                    },
                    BlockDevice {
                        name: formatcp!("{TEST_DISK_DEVICE_PATH}2").into(),
                        kernel_name: formatcp!("{TEST_DISK_DEVICE_PATH}2").into(),
                        path: Some(formatcp!("{TEST_DISK_DEVICE_PATH}2").into()),
                        part_uuid: Some(part2.uuid.into()),
                        ptuuid: if osutils::osrelease::is_azl4().unwrap() {
                            block_device.ptuuid.clone()
                        } else {
                            None
                        },
                        partn: Some(2),
                        size: part2.size,
                        parent_kernel_name: Some(PathBuf::from(TEST_DISK_DEVICE_PATH)),
                        partition_table_type: osutils::osrelease::is_azl4()
                            .unwrap()
                            .then_some(PartitionTableType::Gpt),
                        readonly: false,
                        blkdev_type: BlockDeviceType::Partition,
                        ..Default::default()
                    },
                    BlockDevice {
                        name: formatcp!("{TEST_DISK_DEVICE_PATH}3").into(),
                        kernel_name: formatcp!("{TEST_DISK_DEVICE_PATH}3").into(),
                        path: Some(formatcp!("{TEST_DISK_DEVICE_PATH}3").into()),
                        part_uuid: Some(part3.uuid.into()),
                        ptuuid: if osutils::osrelease::is_azl4().unwrap() {
                            block_device.ptuuid.clone()
                        } else {
                            None
                        },
                        partn: Some(3),
                        size: part3.size,
                        parent_kernel_name: Some(PathBuf::from(TEST_DISK_DEVICE_PATH)),
                        partition_table_type: osutils::osrelease::is_azl4()
                            .unwrap()
                            .then_some(PartitionTableType::Gpt),
                        readonly: false,
                        blkdev_type: BlockDeviceType::Partition,
                        ..Default::default()
                    },
                ],
                ..Default::default()
            };

            assert_eq!(expected_block_device, block_device);
        }
    }

    #[functional_test(feature = "helpers")]
    /// This functions tests update_grub by setting up root on a raid array.
    fn test_update_grub_root_raided() {
        env_logger::builder()
            .filter_level(log::LevelFilter::Trace)
            .try_init()
            .ok();
        test_execute_and_resulting_layout(true, false);

        let mut ctx = EngineContext {
            // These are required to get the update install ID
            servicing_type: ServicingType::CleanInstall,

            spec: HostConfiguration {
                storage: config::Storage {
                    disks: vec![Disk {
                        id: "foo".into(),
                        device: PathBuf::from(TEST_DISK_DEVICE_PATH),
                        partitions: vec![
                            Partition {
                                id: "boot1".into(),
                                size: 2.into(),
                                partition_type: PartitionType::Esp,
                                uuid: None,
                                label: None,
                            },
                            Partition {
                                id: "root1".into(),
                                size: 8.into(),
                                partition_type: PartitionType::Root,
                                uuid: None,
                                label: None,
                            },
                            Partition {
                                id: "root2".into(),
                                size: 8.into(),
                                partition_type: PartitionType::Root,
                                uuid: None,
                                label: None,
                            },
                        ],
                        ..Default::default()
                    }],
                    ..Default::default()
                },
                ..Default::default()
            },
            partition_paths: btreemap! {
                "foo".into() => PathBuf::from(TEST_DISK_DEVICE_PATH),
                "boot1".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}1")),
                "root1".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}2")),
                "root2".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}3")),
            },
            is_uki: Some(false),
            host_os_release: OsRelease::read().unwrap(),
            ..Default::default()
        };

        // Create a raid array
        let raid_array = SoftwareRaidArray {
            id: "raid_array".into(),
            name: "md0".into(),
            devices: vec!["root1".to_string(), "root2".to_string()],
            level: RaidLevel::Raid1,
        };
        raid::create_sw_raid_array(&ctx, &raid_array).unwrap();
        let root_device_path = raid_array.device_path();
        let result = test_update_grub_root_raided_internal(
            &mut ctx,
            &raid_array,
            root_device_path.as_path(),
        );
        // Unmount and stop the raid array
        block_devices::unmount_all_mount_points(&root_device_path).unwrap();
        mdadm::stop(&root_device_path).unwrap();

        repart::clear_disk(TEST_DISK_DEVICE_PATH).unwrap();
        result.unwrap();
    }

    fn test_update_grub_root_raided_internal(
        ctx: &mut EngineContext,
        raid_array: &SoftwareRaidArray,
        root_device_path: &Path,
    ) -> Result<(), Error> {
        ctx.spec.storage.filesystems.push(FileSystem {
            mount_point: Some(MountPoint {
                path: PathBuf::from(ROOT_MOUNT_POINT_PATH),
                options: MountOptions::empty(),
            }),
            device_id: Some(raid_array.id.clone()),
            source: FileSystemSource::Image,
            is_esp: false,
        });

        ctx.partition_paths
            .insert(raid_array.id.clone(), root_device_path.to_owned());

        mkfs::run(root_device_path, MkfsFileSystemType::Ext4).unwrap();

        let _a = setup_mock_grub_configs(ctx);

        update_configs(ctx)
    }

    #[functional_test(feature = "helpers")]
    /// This functions tests update_grub by setting up root on a standalone partition.
    fn test_update_grub_root_standalone_partition() {
        test_execute_and_resulting_layout(false, false);
        let ctx = EngineContext {
            // These are required to get the update install ID
            servicing_type: ServicingType::CleanInstall,

            spec: HostConfiguration {
                storage: config::Storage {
                    disks: vec![Disk {
                        id: "foo".into(),
                        device: PathBuf::from(TEST_DISK_DEVICE_PATH),
                        partitions: vec![
                            Partition {
                                id: "boot".into(),
                                size: 2.into(),
                                partition_type: PartitionType::Esp,
                                uuid: None,
                                label: None,
                            },
                            Partition {
                                id: "root".into(),
                                size: 8.into(),
                                partition_type: PartitionType::Root,
                                uuid: None,
                                label: None,
                            },
                        ],
                        ..Default::default()
                    }],
                    filesystems: vec![
                        FileSystem {
                            mount_point: Some(MountPoint {
                                path: PathBuf::from("/esp"),
                                options: MountOptions::empty(),
                            }),
                            device_id: Some("boot".to_owned()),
                            source: FileSystemSource::Image,
                            is_esp: false,
                        },
                        FileSystem {
                            mount_point: Some(MountPoint {
                                path: PathBuf::from(ROOT_MOUNT_POINT_PATH),
                                options: MountOptions::empty(),
                            }),
                            device_id: Some("root".to_owned()),
                            source: FileSystemSource::Image,
                            is_esp: false,
                        },
                    ],
                    ..Default::default()
                },
                ..Default::default()
            },
            partition_paths: btreemap! {
                "foo".into() => PathBuf::from(TEST_DISK_DEVICE_PATH),
                "boot".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}1")),
                "root".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}2")),
            },
            host_os_release: OsRelease::read().unwrap(),
            ..Default::default()
        };

        let root_device_path = PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}2"));
        mkfs::run(&root_device_path, MkfsFileSystemType::Ext4).unwrap();

        let _a = setup_mock_grub_configs(&ctx);

        update_configs(&ctx).unwrap();
    }

    #[functional_test(feature = "helpers")]
    /// This functions tests update_grub by setting up root as an ab volume partition.
    fn test_update_grub_root_abvolume() {
        test_execute_and_resulting_layout(false, false);
        let ctx = EngineContext {
            // These are required to get the update install ID
            servicing_type: ServicingType::CleanInstall,

            spec: HostConfiguration {
                storage: config::Storage {
                    disks: vec![Disk {
                        id: "os".into(),
                        device: PathBuf::from(TEST_DISK_DEVICE_PATH),
                        partitions: vec![
                            Partition {
                                id: "efi".into(),
                                size: 1.into(),
                                partition_type: PartitionType::Esp,
                                uuid: None,
                                label: None,
                            },
                            Partition {
                                id: "root-a".into(),
                                size: 9.into(),
                                partition_type: PartitionType::Root,
                                uuid: None,
                                label: None,
                            },
                            Partition {
                                id: "root-b".into(),
                                size: 9.into(),
                                partition_type: PartitionType::Root,
                                uuid: None,
                                label: None,
                            },
                        ],
                        ..Default::default()
                    }],
                    filesystems: vec![
                        FileSystem {
                            mount_point: Some(MountPoint {
                                path: PathBuf::from("/efi"),
                                options: MountOptions::empty(),
                            }),
                            device_id: Some("boot".to_owned()),
                            source: FileSystemSource::Image,
                            is_esp: false,
                        },
                        FileSystem {
                            mount_point: Some(MountPoint {
                                path: PathBuf::from(ROOT_MOUNT_POINT_PATH),
                                options: MountOptions::empty(),
                            }),
                            device_id: Some("root".to_owned()),
                            source: FileSystemSource::Image,
                            is_esp: false,
                        },
                    ],
                    ab_update: Some(AbUpdate {
                        volume_pairs: vec![AbVolumePair {
                            id: "root".to_string(),
                            volume_a_id: "root-a".to_string(),
                            volume_b_id: "root-b".to_string(),
                        }],
                    }),
                    ..Default::default()
                },
                ..Default::default()
            },
            partition_paths: btreemap![
                "os".into() => PathBuf::from(TEST_DISK_DEVICE_PATH),
                "efi".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}1")),
                "root-a".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}2")),
                "root-b".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}3")),
            ],
            host_os_release: OsRelease::read().unwrap(),
            ..Default::default()
        };

        let root_device_path = PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}2"));
        mkfs::run(&root_device_path, MkfsFileSystemType::Ext4).unwrap();

        let _a = setup_mock_grub_configs(&ctx);

        update_configs(&ctx).unwrap();
    }

    #[functional_test(feature = "helpers")]
    /// This functions tests update_grub by setting up root on a standalone partition and setting root uuid empty so that the function bails on root_uuid being empty.
    fn test_update_grub_root_uuid_empty() {
        test_execute_and_resulting_layout(false, false);
        let ctx = EngineContext {
            // These are required to get the update install ID
            servicing_type: ServicingType::CleanInstall,

            spec: HostConfiguration {
                storage: config::Storage {
                    disks: vec![Disk {
                        id: "foo".into(),
                        device: PathBuf::from(TEST_DISK_DEVICE_PATH),
                        partitions: vec![
                            Partition {
                                id: "boot".into(),
                                size: 2.into(),
                                partition_type: PartitionType::Esp,
                                uuid: None,
                                label: None,
                            },
                            Partition {
                                id: "root".into(),
                                size: 8.into(),
                                partition_type: PartitionType::Root,
                                uuid: None,
                                label: None,
                            },
                        ],
                        ..Default::default()
                    }],
                    filesystems: vec![FileSystem {
                        mount_point: Some(MountPoint {
                            path: PathBuf::from(ROOT_MOUNT_POINT_PATH),
                            options: MountOptions::empty(),
                        }),
                        device_id: Some("root".to_owned()),
                        source: FileSystemSource::Image,
                        is_esp: false,
                    }],
                    ..Default::default()
                },
                ..Default::default()
            },
            partition_paths: btreemap! {
                "foo".into() => PathBuf::from(TEST_DISK_DEVICE_PATH),
                "boot".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}1")),
                "root".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}2")),
            },
            ..Default::default()
        };

        let _a = setup_mock_grub_configs(&ctx);

        let result = update_configs(&ctx);
        assert_eq!(
            result.unwrap_err().to_string(),
            "Failed to get UUID for path '/dev/sdb2', received ''"
        );
    }

    #[functional_test(feature = "helpers")]
    /// This functions tests update_grub by setting up root path empty so that the function bails on root path being None.
    fn test_update_grub_root_path_empty() {
        test_execute_and_resulting_layout(false, false);
        let ctx = EngineContext {
            // These are required to get the update install ID
            servicing_type: ServicingType::CleanInstall,

            spec: HostConfiguration {
                storage: config::Storage {
                    disks: vec![Disk {
                        id: "foo".into(),
                        device: PathBuf::from(TEST_DISK_DEVICE_PATH),
                        partitions: vec![
                            Partition {
                                id: "boot".into(),
                                size: 2.into(),
                                partition_type: PartitionType::Esp,
                                uuid: None,
                                label: None,
                            },
                            Partition {
                                id: "root".into(),
                                size: 8.into(),
                                partition_type: PartitionType::Root,
                                uuid: None,
                                label: None,
                            },
                        ],
                        ..Default::default()
                    }],
                    filesystems: vec![FileSystem {
                        mount_point: Some(MountPoint {
                            path: PathBuf::from(ROOT_MOUNT_POINT_PATH),
                            options: MountOptions::empty(),
                        }),
                        device_id: Some("root".to_owned()),
                        source: FileSystemSource::Image,
                        is_esp: false,
                    }],
                    ..Default::default()
                },
                ..Default::default()
            },
            partition_paths: btreemap! {
                "foo".into() => PathBuf::from(TEST_DISK_DEVICE_PATH),
                "boot".into() => PathBuf::from(formatcp!("{TEST_DISK_DEVICE_PATH}1")),
                "root".into() => PathBuf::from(""),
            },
            ..Default::default()
        };

        let _a = setup_mock_grub_configs(&ctx);

        let result = update_configs(&ctx);

        assert_eq!(result.unwrap_err().to_string(), "Root device path is none");
    }
}
