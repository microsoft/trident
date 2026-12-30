use std::{ffi::OsString, path::Path};

use anyhow::Error;
use tempfile::NamedTempFile;

use sysdefs::partition_types::DiscoverablePartitionType;

use crate::{
    dependencies::Dependency, filesystems::MkfsFileSystemType, mkfs, repart::RepartPartitionEntry,
};

pub const DISK_SIZE: u64 = 16 * 1024 * 1024 * 1024; // 16 GiB
pub const PART1_SIZE: u64 = 50 * 1024 * 1024; // 50 MiB
pub const PART2_SIZE: u64 = 2 * 1024 * 1024 * 1024; // 2 GiB disk - 1 MiB prefix - 50 MiB ESP - 20 KiB (rounding?)
pub const PART3_SIZE: u64 = 1024 * 1024 * 1024; // 1 GiB disk - 1 MiB prefix - 50 MiB ESP - 2 GiB root - 20 KiB (rounding?)

pub const SIZE_100MIB: u64 = 100 * 1024 * 1024;

pub const OS_DISK_DEVICE_PATH: &str = "/dev/sda";
pub const TEST_DISK_DEVICE_PATH: &str = "/dev/sdb";

pub fn generate_partition_definition_esp_generic() -> Vec<RepartPartitionEntry> {
    vec![
        RepartPartitionEntry {
            id: "esp".to_string(),
            partition_type: DiscoverablePartitionType::Esp,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART1_SIZE),
            size_max_bytes: Some(PART1_SIZE),
        },
        RepartPartitionEntry {
            id: "root".to_string(),
            partition_type: DiscoverablePartitionType::LinuxGeneric,
            label: None,
            uuid: None,
            // When min==max==None, it's a grow partition
            size_min_bytes: None,
            size_max_bytes: None,
        },
    ]
}

pub fn generate_partition_definition_esp_root_generic() -> Vec<RepartPartitionEntry> {
    vec![
        RepartPartitionEntry {
            id: "esp".to_string(),
            partition_type: DiscoverablePartitionType::Esp,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART1_SIZE),
            size_max_bytes: Some(PART1_SIZE),
        },
        RepartPartitionEntry {
            id: "root".to_string(),
            partition_type: DiscoverablePartitionType::Root,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART2_SIZE),
            size_max_bytes: Some(PART2_SIZE),
        },
        RepartPartitionEntry {
            id: "generic".to_string(),
            partition_type: DiscoverablePartitionType::LinuxGeneric,
            label: None,
            uuid: None,
            // When min==max==None, it's a grow partition
            size_min_bytes: None,
            size_max_bytes: None,
        },
    ]
}

pub fn generate_partition_definition_boot_root_verity() -> Vec<RepartPartitionEntry> {
    vec![
        RepartPartitionEntry {
            id: "boot".to_string(),
            partition_type: DiscoverablePartitionType::Xbootldr,
            label: None,
            uuid: None,
            size_min_bytes: Some(SIZE_100MIB),
            size_max_bytes: Some(SIZE_100MIB),
        },
        RepartPartitionEntry {
            id: "root-verity".to_string(),
            partition_type: DiscoverablePartitionType::RootVerity,
            label: None,
            uuid: None,
            size_min_bytes: Some(SIZE_100MIB),
            size_max_bytes: Some(SIZE_100MIB),
        },
        RepartPartitionEntry {
            id: "root".to_string(),
            partition_type: DiscoverablePartitionType::Root,
            label: None,
            uuid: None,
            size_min_bytes: Some(SIZE_100MIB),
            size_max_bytes: Some(SIZE_100MIB),
        },
        // For tests that do ab-update stuff and require these to exist
        RepartPartitionEntry {
            id: "root-verity-b".to_string(),
            partition_type: DiscoverablePartitionType::RootVerity,
            label: None,
            uuid: None,
            size_min_bytes: Some(SIZE_100MIB),
            size_max_bytes: Some(SIZE_100MIB),
        },
        RepartPartitionEntry {
            id: "root-b".to_string(),
            partition_type: DiscoverablePartitionType::Root,
            label: None,
            uuid: None,
            size_min_bytes: Some(SIZE_100MIB),
            size_max_bytes: Some(SIZE_100MIB),
        },
    ]
}

pub fn generate_partition_definition_esp_root_raid_single_disk() -> Vec<RepartPartitionEntry> {
    vec![
        RepartPartitionEntry {
            id: "esp".to_string(),
            partition_type: DiscoverablePartitionType::Esp,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART1_SIZE),
            size_max_bytes: Some(PART1_SIZE),
        },
        RepartPartitionEntry {
            id: "root-a".to_string(),
            partition_type: DiscoverablePartitionType::Root,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART2_SIZE),
            size_max_bytes: Some(PART2_SIZE),
        },
        RepartPartitionEntry {
            id: "root-b".to_string(),
            partition_type: DiscoverablePartitionType::Root,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART2_SIZE),
            size_max_bytes: Some(PART2_SIZE),
        },
        RepartPartitionEntry {
            id: "generic".to_string(),
            partition_type: DiscoverablePartitionType::LinuxGeneric,
            label: None,
            uuid: None,
            // When min==max==None, it's a grow partition
            size_min_bytes: None,
            size_max_bytes: None,
        },
    ]
}

pub fn generate_partition_definition_esp_root_raid_single_disk_unequal() -> Vec<RepartPartitionEntry>
{
    vec![
        RepartPartitionEntry {
            id: "esp".to_string(),
            partition_type: DiscoverablePartitionType::Esp,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART1_SIZE),
            size_max_bytes: Some(PART1_SIZE),
        },
        RepartPartitionEntry {
            id: "root-a".to_string(),
            partition_type: DiscoverablePartitionType::Root,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART2_SIZE),
            size_max_bytes: Some(PART2_SIZE),
        },
        RepartPartitionEntry {
            id: "root-b".to_string(),
            partition_type: DiscoverablePartitionType::Root,
            label: None,
            uuid: None,
            size_min_bytes: Some(PART3_SIZE),
            size_max_bytes: Some(PART3_SIZE),
        },
        RepartPartitionEntry {
            id: "generic".to_string(),
            partition_type: DiscoverablePartitionType::LinuxGeneric,
            label: None,
            uuid: None,
            // When min==max==None, it's a grow partition
            size_min_bytes: None,
            size_max_bytes: None,
        },
    ]
}

/// Runs `dd` to clear the first 1 MiB of the disk with zeros.
/// It effectively clears the partition table and the first 1 MiB of the disk.
pub fn clear_disk(disk_path: impl AsRef<Path>) -> Result<(), Error> {
    Dependency::Dd
        .cmd()
        .arg("if=/dev/zero")
        .arg({
            let mut base = OsString::from("of=");
            base.push(disk_path.as_ref());
            base
        })
        .arg("bs=1M")
        .arg("count=1")
        .run_and_check()?;
    Ok(())
}

/// Refresh udev-backed observations after modifying a test block device.
pub fn refresh_device_metadata(device: impl AsRef<Path>) -> Result<(), Error> {
    Dependency::Udevadm
        .cmd()
        .args(["trigger", "--action=change"])
        .arg(device.as_ref())
        .run_and_check()?;
    crate::udevadm::settle()
}

/// Generate a temporary file with the given filesystem type on it.
pub fn make_loopback_filesystem(filesystem_type: MkfsFileSystemType) -> NamedTempFile {
    let loopback = NamedTempFile::new().unwrap();
    loopback.as_file().set_len(5 * 1024 * 1024).unwrap();
    mkfs::run(loopback.path(), filesystem_type).unwrap();
    loopback
}
