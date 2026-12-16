#![allow(unused)]

use std::{
    collections::{HashMap, HashSet},
    fs,
    path::{Path, PathBuf},
    str::FromStr,
};

use anyhow::{bail, Context, Error};
use log::{debug, info, trace, warn};
use maplit::hashmap;

use osutils::{
    lsblk::{self, BlockDevice},
    osrelease,
};
use sysdefs::partition_types::DiscoverablePartitionType;
use trident_api::{
    config::{
        AbUpdate, AbVolumePair, Disk, FileSystem, FileSystemSource, HostConfiguration,
        MountOptions, MountPoint, Partition, PartitionSize, PartitionTableType, PartitionType,
        VerityCorruptionOption, VerityDevice,
    },
    constants::{internal_params::ENABLE_UKI_SUPPORT, ROOT_MOUNT_POINT_PATH},
    error::{
        ExecutionEnvironmentMisconfigurationError, InitializationError, InternalError,
        InvalidInputError, ReportError, TridentError, TridentResultExt,
    },
    status::{decode_host_status, AbVolumeSelection, HostStatus, ServicingState},
    BlockDeviceId,
};
use uuid::Uuid;

use crate::{datastore::DataStore, subsystems::esp};

#[derive(Clone, Debug, serde::Deserialize)]
struct PrismPartition {
    id: BlockDeviceId,
    #[allow(unused)]
    start: String,
    #[allow(unused)]
    size: Option<String>,

    #[serde(rename = "type")]
    ty: Option<String>,
}

#[derive(Debug, serde::Deserialize)]
struct PrismDisk {
    partitions: Vec<PrismPartition>,
}

#[derive(Debug, serde::Deserialize)]
struct PrismMountPoint {
    path: String,
    #[serde(default)]
    options: String,
}

#[derive(Debug, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct PrismFileSystem {
    device_id: BlockDeviceId,
    #[serde(rename = "type")]
    ty: String,
    mount_point: Option<PrismMountPoint>,
}

#[derive(Debug, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct PrismVerity {
    id: BlockDeviceId,
    name: String,
    data_device_id: BlockDeviceId,
    hash_device_id: BlockDeviceId,
    corruption_option: Option<String>,
}

#[derive(Debug, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct PrismStorage {
    #[serde(default)]
    disks: Vec<PrismDisk>,

    #[serde(default)]
    filesystems: Vec<PrismFileSystem>,

    #[serde(default)]
    verity: Vec<PrismVerity>,
}

#[derive(Debug, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct PrismOs {
    #[serde(default)]
    uki: serde_json::Value,
}

#[derive(Debug, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct PrismHistoryConfig {
    storage: Option<PrismStorage>,
    os: Option<PrismOs>,
    preview_features: Option<Vec<String>>,
}

#[derive(Debug, serde::Deserialize)]
struct PrismHistoryEntry {
    config: PrismHistoryConfig,
}

#[derive(Clone, Debug)]
struct LazyPartitionInfo {
    name: String,
    part_uuid: String,
    a_partition: PrismPartition,
}

/// Identifies the image disk by its root mount during customization.
/// The eventual runtime disk path may not exist in this environment.
fn has_root_partition(device: &BlockDevice) -> bool {
    device
        .children
        .iter()
        .any(|partition| partition.mountpoint.as_deref() == Some(Path::new(ROOT_MOUNT_POINT_PATH)))
}

/// Checks the image disk identifiers needed to order partitions and build Host Status.
///
/// Unrelated host disks and missing filesystem UUIDs on unformatted inactive
/// partitions do not require a retry.
fn has_offline_disk_metadata(devices: &[BlockDevice]) -> bool {
    // Select the disk containing the root mount; no matching disk makes this false.
    devices
        .iter()
        .find(|device| has_root_partition(device))
        .is_some_and(|disk| {
            // Borrow each optional identifier, retain its UUID value if available,
            // then check whether one remains. Missing or non-UUID values fail.
            let has_valid_disk_uuid = disk
                .ptuuid
                .as_ref()
                .and_then(|uuid| uuid.as_uuid())
                .is_some();
            let has_complete_partition_metadata = disk.children.iter().all(|partition| {
                let has_valid_partition_uuid = partition
                    .part_uuid
                    .as_ref()
                    .and_then(|uuid| uuid.as_uuid())
                    .is_some();
                let has_valid_partition_number = partition.partn.is_some_and(|number| number > 0);
                has_valid_partition_uuid && has_valid_partition_number
            });
            has_valid_disk_uuid && has_complete_partition_metadata
        })
}

/// Reuses default discovery, retrying failed or incomplete probes once on AZL4.
///
/// Image Customizer's fresh `/run` hides `/run/udev`. AZL4's udev-linked `lsblk`
/// can accept an empty udev property set without falling back to `libblkid`.
/// Direct blkid probing bypasses that lookup. The tested AZL3 build already
/// probes directly and lacks `--properties-by`, so keep its original behavior.
///
/// OS detection and direct probing stay lazy so working discovery is unchanged.
/// The retry reads existing identifiers; it never writes UUIDs.
fn retry_offline_disk_discovery(
    initial: Result<Vec<BlockDevice>, Error>,
    is_azl4: impl FnOnce() -> Result<bool, Error>,
    retry: impl FnOnce() -> Result<Vec<BlockDevice>, Error>,
) -> Result<Vec<BlockDevice>, Error> {
    // Borrow successful output for validation without consuming the original
    // result, which is returned unchanged when no retry is needed.
    let has_complete_default_metadata = initial
        .as_ref()
        .is_ok_and(|devices| has_offline_disk_metadata(devices));
    if has_complete_default_metadata || !is_azl4()? {
        return initial;
    }

    let reason = match &initial {
        Ok(_) => "image disk UUID or partition metadata is missing or invalid".to_string(),
        Err(error) => format!("{error:#}"),
    };
    warn!("Retrying lsblk with direct blkid property probing: {reason}");
    let devices = retry().context("Failed to retry lsblk with direct blkid property probing")?;
    if !has_offline_disk_metadata(&devices) {
        bail!("lsblk retry returned incomplete image disk UUID or partition metadata");
    }
    Ok(devices)
}

fn generate_host_status(
    history: &[PrismHistoryEntry],
    mut lsblk_output: Vec<BlockDevice>,
    lazy_partitions: &[String],
    disk: &String,
) -> Result<HostStatus, TridentError> {
    let Some(prism_storage) = history
        .iter()
        .rev()
        .map(|entry| entry.config.storage.as_ref())
        .find(|storage| storage.is_some_and(|s| !s.disks.is_empty()))
        .flatten()
    else {
        return Err(TridentError::new(InvalidInputError::ParsePrismHistory))
            .message("Prism history doesn't contain any storage information");
    };

    // Get the partitions declared in the Prism history, this will not include any
    // lazy partitions.
    let prism_partitions = &prism_storage
        .disks
        .first()
        .structured(InvalidInputError::ParsePrismHistory)
        .message("Prism history doesn't contain any disks")?
        .partitions;

    // Validate lazy partitions and create map
    let lazy_partitions = parse_lazy_partitions(lazy_partitions, prism_partitions)
        .structured(InvalidInputError::InvalidLazyPartition)?;

    let mut host_config = HostConfiguration::default();

    // Collect the list of ESP partitions from the Prism history, so that we can
    // mark filesystems mounted on them as ESP filesystems in the Host Status.
    let esp_partitions = prism_partitions
        .iter()
        .filter(|p| {
            DiscoverablePartitionType::try_from_string_name_or_uuid(p.ty.as_deref().unwrap_or(""))
                .is_ok_and(|t| t == DiscoverablePartitionType::Esp)
        })
        .collect::<Vec<_>>();

    let partitions = prism_partitions
        .iter()
        .map(|partition| {
            create_partition(
                partition.id.clone(),
                partition.ty.clone(),
                partition.size.clone(),
            )
        })
        .chain(
            lazy_partitions
                .iter()
                .map(|(lazy_partition_b, lazy_partition_info)| {
                    create_partition(
                        lazy_partition_b.to_string(),
                        lazy_partition_info.a_partition.ty.clone(),
                        lazy_partition_info.a_partition.size.clone(),
                    )
                }),
        )
        .collect::<Result<Vec<_>, _>>()?;

    host_config.storage.disks.push(Disk {
        id: "disk0".to_string(),
        device: disk.into(),
        partition_table_type: PartitionTableType::Gpt,
        partitions,
        adopted_partitions: Vec::new(),
        selector: None,
    });

    let mut ab_volumes = Vec::new();
    if !prism_storage.verity.is_empty() {
        if prism_storage.verity.len() != 1 {
            return Err(TridentError::new(InvalidInputError::ParsePrismHistory))
                .message("Prism history contains more than one verity device");
        }
        let prism_verity = &prism_storage.verity[0];

        let (data_device_id, hash_device_id) = match (
            prism_verity.data_device_id.strip_suffix("-a"),
            prism_verity.hash_device_id.strip_suffix("-a"),
        ) {
            (Some(data_id), Some(hash_id)) => {
                ab_volumes.push(AbVolumePair {
                    id: data_id.to_string(),
                    volume_a_id: format!("{data_id}-a"),
                    volume_b_id: format!("{data_id}-b"),
                });
                ab_volumes.push(AbVolumePair {
                    id: hash_id.to_string(),
                    volume_a_id: format!("{hash_id}-a"),
                    volume_b_id: format!("{hash_id}-b"),
                });
                (data_id.to_string(), hash_id.to_string())
            }
            (None, None) => (
                prism_verity.data_device_id.clone(),
                prism_verity.hash_device_id.clone(),
            ),
            _ => {
                return Err(TridentError::new(InvalidInputError::ParsePrismHistory))
                    .message("Verity device must use A/B for both data and hash, or neither");
            }
        };

        host_config.storage.verity = vec![VerityDevice {
            id: prism_verity.id.clone(),
            name: prism_verity.name.clone(),
            data_device_id,
            hash_device_id,
            corruption_option: match prism_verity.corruption_option.as_deref() {
                None => VerityCorruptionOption::default(),
                Some("io-error") => VerityCorruptionOption::IoError,
                Some("ignore") => VerityCorruptionOption::Ignore,
                Some("panic") => VerityCorruptionOption::Panic,
                Some("restart") => VerityCorruptionOption::Restart,
                Some(v) => {
                    return Err(TridentError::new(InvalidInputError::ParsePrismHistory))
                        .message(format!("Unknown corruption option: {v}",))
                }
            },
        }];
    }

    // Search the output devices to find the one containing a child mounted at '/'. Since we are
    // running inside Prism, this will be a loop device such as /dev/loop29.
    let lsblk_device = lsblk_output
        .iter_mut()
        .find(|device| has_root_partition(device))
        .structured(ExecutionEnvironmentMisconfigurationError::PrismChrootEnvironment)
        .message("Failed to find root device in lsblk output")?;

    let disk_uuid = lsblk_device
        .ptuuid
        .clone()
        .and_then(|ptuuid| ptuuid.as_uuid())
        .structured(ExecutionEnvironmentMisconfigurationError::PrismChrootEnvironment)
        .message("No UUID found for root device")?;

    lsblk_device.children.sort_by_key(|p| p.partn);

    for (i, part) in lsblk_device.children.iter().enumerate() {
        if part.part_uuid.is_none() {
            return Err(TridentError::new(
                ExecutionEnvironmentMisconfigurationError::PrismChrootEnvironment,
            ))
            .message(format!("No part UUID found for partition {}", i + 1));
        }
    }

    // Get partition paths created from combining Prism history and lsblk output.
    let partition_paths = lsblk_device
        .children
        .iter()
        .zip(prism_partitions.iter())
        .map(|(s, p)| {
            (
                p.id.clone(),
                PathBuf::from(format!(
                    "/dev/disk/by-partuuid/{}",
                    s.part_uuid.as_ref().unwrap_or(&"TODO".into())
                )),
            )
        })
        .chain(
            // Add lazy partitions to the partition paths, if they were provided.
            lazy_partitions
                .iter()
                .map(|(lazy_partition_b, lazy_partition_info)| {
                    (
                        lazy_partition_b.to_string(),
                        PathBuf::from(format!(
                            "/dev/disk/by-partuuid/{}",
                            lazy_partition_info.part_uuid
                        )),
                    )
                }),
        )
        .collect();

    let mut esp_filesystem_mount_path = None;

    for filesystem in &prism_storage.filesystems {
        let Some(mount_point) = &filesystem.mount_point else {
            continue;
        };

        let device_id = match filesystem.device_id.strip_suffix("-a") {
            Some(device_id) => {
                ab_volumes.push(AbVolumePair {
                    id: device_id.to_string(),
                    volume_a_id: format!("{device_id}-a"),
                    volume_b_id: format!("{device_id}-b"),
                });
                device_id.to_string()
            }
            None => filesystem.device_id.clone(),
        };

        // Figure out if this filesystem is mounted on an ESP partition by
        // checking if its device_id matches any of the ESP partitions in the
        // Prism history. If it is an ESP filesystem, ensure that we haven't
        // already marked another filesystem as an ESP filesystem, since
        // multiple ESP filesystems is not supported in the Host Status.
        let is_esp = match (
            esp_partitions.iter().any(|p| p.id == filesystem.device_id),
            esp_filesystem_mount_path.as_ref(),
        ) {
            (true, Some(existing_esp_mount_path)) => {
                warn!(
                    "Multiple ESP filesystems found in Prism history; the one mounted at '{}' was detected \
                    first and will take precedence over all others.",
                    existing_esp_mount_path
                );
                false
            }
            (true, None) => {
                esp_filesystem_mount_path = Some(mount_point.path.clone());
                true
            }
            (false, _) => false,
        };

        host_config.storage.filesystems.push(FileSystem {
            device_id: Some(device_id),
            source: FileSystemSource::Image,
            mount_point: Some(MountPoint {
                path: PathBuf::from(&mount_point.path),
                options: match &*mount_point.options {
                    "" => MountOptions::defaults(),
                    options => MountOptions::new(options),
                },
            }),
            is_esp,
        })
    }

    if !ab_volumes.is_empty() {
        host_config.storage.ab_update = Some(AbUpdate {
            volume_pairs: ab_volumes,
        });
    }

    let preview_features: HashSet<_> = history
        .iter()
        .filter_map(|h| h.config.preview_features.as_ref())
        .flat_map(|f| f.iter().cloned())
        .collect();

    Ok(HostStatus {
        spec: host_config,
        disk_uuids: hashmap!["disk0".to_string() => disk_uuid],
        partition_paths,
        servicing_state: ServicingState::Provisioned,
        ab_active_volume: Some(AbVolumeSelection::VolumeA),
        install_index: 0,
        is_management_os: false,
        ..Default::default()
    })
}

fn create_partition(
    id: String,
    ty: Option<String>,
    size: Option<String>,
) -> Result<Partition, TridentError> {
    Ok(Partition {
        id: id.clone(),
        partition_type: if ty.as_deref() == Some("esp") {
            PartitionType::Esp
        } else {
            PartitionType::LinuxGeneric
        },
        size: match &size {
            Some(s) => PartitionSize::from_str(s)
                .structured(InvalidInputError::ParsePrismHistory)
                .message(format!("Failed to parse partition size '{s}'"))?,
            None => PartitionSize::Grow,
        },
        uuid: None,
        label: None,
    })
}

fn parse_lazy_partitions(
    lazy_partitions: &[String],
    prism_history_partitions: &[PrismPartition],
) -> Result<HashMap<String, LazyPartitionInfo>, Error> {
    let mut lazy_partitions_map = HashMap::new();
    for partition in lazy_partitions {
        // Ensure that provided input is in the form xxx:yyy
        match partition.split_once(':') {
            Some((name, uuid)) => {
                if name.is_empty() || uuid.is_empty() {
                    bail!("Lazy partitions must be provided as <b-partition-name>:<b-partition-partuuid> pairs");
                }
                // Ensure that the second part is a valid UUID
                if let Err(err) = Uuid::parse_str(uuid) {
                    bail!("Invalid UUID format: {uuid}: {err}");
                }
                // Ensure that the partition name ends with '-b'
                if !name.ends_with("-b") {
                    bail!("Lazy partitions must end with '-b'");
                }
                // Ensure that there is a corresponding '-a' partition
                let corresponding_a_partition = name.replace("-b", "-a");
                match prism_history_partitions
                    .iter()
                    .find(|p| p.id == *corresponding_a_partition)
                {
                    Some(a_partition) => {
                        lazy_partitions_map.insert(
                            name.to_string(),
                            LazyPartitionInfo {
                                name: name.to_string(),
                                part_uuid: uuid.to_string(),
                                a_partition: a_partition.clone(),
                            },
                        );
                    }
                    None => {
                        bail!("No corresponding '-a' partition found for lazy partition '{name}'");
                    }
                };
            }
            None => {
                bail!("Lazy partitions must be provided as colon-separated <b-partition-name>:<b-partition-partuuid> pairs");
            }
        }
    }
    Ok(lazy_partitions_map)
}

/// Given a path to a Host Status file, initializes the datastore with the Host Status.
/// This command can be executed offline in a chroot environment as part of MIC image customization.
/// Seeds a missing AZLA by copying the installed fallback boot tree.
pub fn execute(
    hs_path: Option<&Path>,
    lazy_partitions: &[String],
    disk: &String,
    history_path: Option<&Path>,
) -> Result<(), TridentError> {
    let host_status: HostStatus = if let Some(hs_path) = hs_path {
        info!("Reading Host Status from {:?}", hs_path);
        let host_status_str = fs::read_to_string(hs_path)
            .structured(InitializationError::LoadHostStatus)
            .message(format!("Failed to read Host Status from {hs_path:?}"))?;
        let host_status_yaml: serde_yaml::Value = serde_yaml::from_str(&host_status_str)
            .structured(InitializationError::ParseHostStatus)
            .message("Failed to parse Host Status as YAML")?;

        let mut host_status = decode_host_status(host_status_yaml)
            .structured(InitializationError::ParseHostStatus)
            .message("Failed to load Host Status")?;

        host_status
            .spec
            .internal_params
            .set_flag("injectedHostStatus");
        host_status
    } else {
        let history_file_paths = [Path::new("/usr/share/image-customizer/history.json")];
        let history_file_path = find_history_file(history_path, &history_file_paths)?;
        let history_file = fs::read_to_string(&history_file_path)
            .structured(InvalidInputError::ReadInputFile {
                path: history_file_path.display().to_string(),
            })
            .message("Failed to read Prism history file")?;

        trace!("Prism history contents:\n{history_file}");

        // Note: `disk` is the *runtime* device path that will be written
        // into the datastore (e.g. /dev/sda). At build time inside Prism's
        // chroot, this path generally does not exist because the disk is
        // exposed as a loop device (the actual build-time device is
        // auto-detected below by walking lsblk for the mount at "/").
        // Older code asserted that `disk` exist at build time, but that
        // check tested the wrong invariant and broke AZL4 image builds
        // where MIC does not bind a /dev/sda node into the chroot.
        let disk_path = Path::new(disk);
        if !disk_path.exists() {
            debug!(
                "Runtime disk path {} not present in build environment; \
                 this is expected when running inside MIC's chroot.",
                disk_path.display()
            );
        }

        let history: Vec<PrismHistoryEntry> =
            serde_json::from_str(&history_file).structured(InvalidInputError::ParsePrismHistory)?;

        let lsblk_output = retry_offline_disk_discovery(
            lsblk::list(),
            osrelease::is_azl4,
            lsblk::list_with_blkid_properties,
        )
        .structured(ExecutionEnvironmentMisconfigurationError::PrismChrootEnvironment)
        .message("Failed to run lsblk")?;

        generate_host_status(&history, lsblk_output, lazy_partitions, disk)?
    };

    debug!(
        "host_status:\n{}",
        serde_yaml::to_string(&host_status).unwrap_or("Failed to serialize Host Status".into())
    );

    host_status
        .spec
        .validate()
        .map_err(Into::into)
        .message("The provided Host Status has an invalid Host Configuration")?;

    // Find the ESP filesystem mount point path
    let esp_path = host_status
        .spec
        .storage
        .filesystems
        .iter()
        .find(|fs| fs.is_esp)
        .and_then(|fs| fs.mount_point_path())
        .ok_or(TridentError::new(InternalError::Internal(
            "Failed to find ESP filesystem in Host Status, validation should have failed if this was the case",
        )))?;

    esp::bootstrap_azla_from_fallback(esp_path)
        .structured(InvalidInputError::InvalidBootConfiguration)
        .message("Failed to bootstrap AZLA from fallback")?;

    let datastore_path = host_status.spec.trident.datastore_path.clone();

    let mut datastore =
        DataStore::open_or_create(&datastore_path).message("Failed to open temporary datastore")?;
    datastore
        .with_host_status(|hs| *hs = host_status)
        .message("Failed to set new Host Status")?;

    datastore.persist(&datastore_path).message(format!(
        "Failed to persist Host Status to datastore at {datastore_path:?}"
    ))?;

    Ok(())
}

fn find_history_file(
    provided_history_path: Option<&Path>,
    default_history_paths: &[&Path],
) -> Result<PathBuf, TridentError> {
    match provided_history_path {
        // If history path is passed in from the command line, use it
        Some(history_file_path) => {
            if !history_file_path.exists() {
                return Err(TridentError::new(InvalidInputError::HistoryFileNotFound))
                    .message("Configured history file does not exist");
            }
            Ok(history_file_path.to_path_buf())
        }
        // If no history is passed in, scan expected paths and use first existing
        None => {
            let history_file_path = default_history_paths
                .iter()
                .filter_map(|f| {
                    let path = Path::new(f);
                    if path.exists() {
                        return Some(path.to_path_buf());
                    }
                    None
                })
                .next();
            let Some(history_file_path) = history_file_path else {
                return Err(TridentError::new(InvalidInputError::HistoryFileNotFound))
                    .message("History file not found in default paths.");
            };
            Ok(history_file_path)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    use anyhow::anyhow;
    use tempfile::NamedTempFile;

    use osutils::lsblk::LsBlkOutput;

    // lsblk.json was adding a postCustomization step to the
    // usr-verity configuration in test-images
    // (test-images/platform-integration-images/trident-vm-testimage/base/baseimg-usr-verity.yaml)
    // like this:
    //      scripts:
    //          postCustomization:
    //             - path: lsblk.sh
    // the script does this:
    //     `lsblk --json --output-all --bytes`
    // and running:
    //     `make trident-vm-usr-verity-testimage`
    // the output from this postCusomization step was then
    // captured and copied into lsblk.json.
    const LSBLK: &str = include_str!("lsblk.json");
    // prism_history.json was created from the usr-verity
    // configuration in test-images
    // (test-images/platform-integration-images/trident-vm-testimage/base/baseimg-usr-verity.yaml)
    // by running:
    //     `make trident-vm-usr-verity-testimage`
    // and then untar'ing and unzstd'ing the resulting
    // COSI file, and then extracting the history.json
    // from the /usr partition in share/image-customizer/history.json.
    const PRISM_HISTORY: &str = include_str!("prism_history.json");
    // lazy_prism_history.json was created by deleting the '-b'
    // partitions from prism_history.json
    const LAZY_PRISM_HISTORY: &str = include_str!("lazy_prism_history.json");
    // lazy_lsblk.json was created by finding the 'b' parition
    // partuuids in prism_history.json and removing them from the
    // lsblk.json file.
    const LAZY_LSBLK: &str = include_str!("lazy_lsblk.json");

    #[test]
    fn test_parse_prism_history() {
        let history: Vec<PrismHistoryEntry> =
            serde_json::from_str(PRISM_HISTORY).expect("Failed to parse Prism history");
        assert_eq!(history.len(), 1);
        let entry = &history[0];
        assert_eq!(entry.config.storage.as_ref().unwrap().disks.len(), 1);
        let disk = &entry.config.storage.as_ref().unwrap().disks[0];
        assert_eq!(disk.partitions.len(), 12);
        assert_eq!(disk.partitions[0].id, "esp");
        assert_eq!(disk.partitions[1].id, "boot-a");
        assert_eq!(disk.partitions[2].id, "boot-b");

        let _history2: Vec<PrismHistoryEntry> =
            serde_json::from_str(include_str!("aksee_prism_history.json")).unwrap();
    }

    #[test]
    fn test_generate_host_status() {
        let history: Vec<PrismHistoryEntry> =
            serde_json::from_str(PRISM_HISTORY).expect("Failed to parse Prism history");
        let lsblk_output: LsBlkOutput =
            serde_json::from_str(LSBLK).expect("Failed to parse lsblk output");
        let disk = "/dev/sda".to_string();

        let host_status =
            generate_host_status(&history, lsblk_output.blockdevices, &[], &disk).unwrap();
        print!(
            "host_status:\n{}",
            serde_yaml::to_string(&host_status).unwrap_or("Failed to serialize Host Status".into())
        );

        assert_eq!(host_status.spec.storage.disks.len(), 1);
        assert_eq!(host_status.spec.storage.filesystems.len(), 7);
        assert_eq!(host_status.spec.storage.verity.len(), 1);

        assert!(host_status.partition_paths.contains_key("boot-a"));
        assert!(host_status.partition_paths.contains_key("boot-b"));
        assert!(host_status.partition_paths.contains_key("esp"));
        assert!(host_status.partition_paths.contains_key("home"));
        assert!(host_status.partition_paths.contains_key("root-a"));
        assert!(host_status.partition_paths.contains_key("root-b"));
        assert!(host_status.partition_paths.contains_key("srv"));
        assert!(host_status.partition_paths.contains_key("trident"));
        assert!(host_status.partition_paths.contains_key("usr-a"));
        assert!(host_status.partition_paths.contains_key("usr-b"));
        assert!(host_status.partition_paths.contains_key("usr-hash-a"));
        assert!(host_status.partition_paths.contains_key("usr-hash-b"));
        assert_eq!(host_status.partition_paths.len(), 12);
    }

    #[test]
    fn test_offline_disk_discovery_keeps_complete_default_output() {
        let mut devices: LsBlkOutput = serde_json::from_str(LSBLK).unwrap();
        devices.blockdevices.push(BlockDevice::default());
        let result = retry_offline_disk_discovery(
            Ok(devices.blockdevices.clone()),
            || panic!("Complete discovery must not require OS detection"),
            || panic!("Complete discovery must not retry"),
        )
        .unwrap();
        assert_eq!(result, devices.blockdevices);
    }

    #[test]
    fn test_offline_disk_discovery_requires_complete_azl4_retry() {
        let recovered: LsBlkOutput = serde_json::from_str(LSBLK).unwrap();
        for field in [
            "ptuuid",
            "invalid-ptuuid",
            "partuuid",
            "invalid-partuuid",
            "partn",
            "root",
        ] {
            let mut incomplete = recovered.blockdevices.clone();
            let disk = incomplete
                .iter_mut()
                .find(|device| has_root_partition(device))
                .unwrap();
            match field {
                "ptuuid" => disk.ptuuid = None,
                "invalid-ptuuid" => disk.ptuuid = Some("not-a-uuid".into()),
                "partuuid" => disk.children[0].part_uuid = None,
                "invalid-partuuid" => disk.children[0].part_uuid = Some("not-a-uuid".into()),
                "partn" => disk.children[0].partn = None,
                "root" => {
                    for partition in &mut disk.children {
                        partition.mountpoint = None;
                    }
                }
                _ => unreachable!(),
            }
            let result = retry_offline_disk_discovery(
                Ok(incomplete.clone()),
                || Ok(true),
                || Ok(recovered.blockdevices.clone()),
            )
            .unwrap();
            assert_eq!(result, recovered.blockdevices, "{field}");

            let error = retry_offline_disk_discovery(
                Ok(incomplete.clone()),
                || Ok(true),
                || Ok(incomplete),
            )
            .unwrap_err();
            assert_eq!(
                error.to_string(),
                "lsblk retry returned incomplete image disk UUID or partition metadata",
                "{field}"
            );
        }
    }

    #[test]
    fn test_offline_disk_discovery_preserves_azl3_results() {
        let mut incomplete: LsBlkOutput = serde_json::from_str(LSBLK).unwrap();
        incomplete
            .blockdevices
            .iter_mut()
            .find(|device| has_root_partition(device))
            .unwrap()
            .ptuuid = None;
        let result = retry_offline_disk_discovery(
            Ok(incomplete.blockdevices.clone()),
            || Ok(false),
            || panic!("AZL3 must not use the unsupported properties option"),
        )
        .unwrap();
        assert_eq!(result, incomplete.blockdevices);

        let error = retry_offline_disk_discovery(
            Err(anyhow!("initial lsblk failure")),
            || Ok(false),
            || panic!("AZL3 failures must not retry"),
        )
        .unwrap_err();
        assert_eq!(error.to_string(), "initial lsblk failure");
    }

    #[test]
    fn test_offline_disk_discovery_retries_failed_azl4_probe_once() {
        let recovered: LsBlkOutput = serde_json::from_str(LSBLK).unwrap();
        let result = retry_offline_disk_discovery(
            Err(anyhow!("initial lsblk failure")),
            || Ok(true),
            || Ok(recovered.blockdevices.clone()),
        )
        .unwrap();
        assert_eq!(result, recovered.blockdevices);

        let error = retry_offline_disk_discovery(
            Err(anyhow!("initial lsblk failure")),
            || Ok(true),
            || Err(anyhow!("blkid probe failure")),
        )
        .unwrap_err();
        assert!(format!("{error:#}").contains("blkid probe failure"));
    }

    #[test]
    fn test_generate_host_status_rejects_missing_disk_uuid() {
        let history: Vec<PrismHistoryEntry> = serde_json::from_str(PRISM_HISTORY).unwrap();
        for ptuuid in [None, Some("not-a-uuid".into())] {
            let mut lsblk_output: LsBlkOutput = serde_json::from_str(LSBLK).unwrap();
            let device = lsblk_output
                .blockdevices
                .iter_mut()
                .find(|device| has_root_partition(device))
                .unwrap();
            device.name = format!("trident-unit-test-{}", Uuid::new_v4());
            device.ptuuid = ptuuid;

            let error = generate_host_status(
                &history,
                lsblk_output.blockdevices,
                &[],
                &"/dev/sda".to_string(),
            )
            .unwrap_err();
            assert!(format!("{error:?}").contains("No UUID found for root device"));
        }
    }

    #[test]
    fn test_generate_host_status_rejects_missing_partition_uuid() {
        let history: Vec<PrismHistoryEntry> = serde_json::from_str(PRISM_HISTORY).unwrap();
        let mut lsblk_output: LsBlkOutput = serde_json::from_str(LSBLK).unwrap();
        let device = lsblk_output
            .blockdevices
            .iter_mut()
            .find(|device| has_root_partition(device))
            .unwrap();
        device.name = format!("trident-unit-test-{}", Uuid::new_v4());
        device.children[0].part_uuid = None;

        let error = generate_host_status(
            &history,
            lsblk_output.blockdevices,
            &[],
            &"/dev/sda".to_string(),
        )
        .unwrap_err();
        assert!(format!("{error:?}").contains("No part UUID found for partition"));
    }

    #[test]
    fn test_generate_host_status_with_lazy_partitions() {
        let history: Vec<PrismHistoryEntry> =
            serde_json::from_str(LAZY_PRISM_HISTORY).expect("Failed to parse Prism history");
        let lsblk_output: LsBlkOutput =
            serde_json::from_str(LAZY_LSBLK).expect("Failed to parse lsblk output");
        let disk = "/dev/sda".to_string();

        // Validate that the '-b' partitions are not present in the history
        let host_status_without_lazy_command_line_overrides =
            generate_host_status(&history, lsblk_output.clone().blockdevices, &[], &disk).unwrap();
        print!(
            "host_status_without_lazy_command_line_overrides:\n{}",
            serde_yaml::to_string(&host_status_without_lazy_command_line_overrides)
                .unwrap_or("Failed to serialize Host Status".into())
        );
        assert_eq!(
            host_status_without_lazy_command_line_overrides
                .partition_paths
                .len(),
            8
        );

        // Validate that the '-b' partitions provided by the command line are
        // applied by generate_host_status.
        let boot_b_uuid = "6d792d45-30bc-4764-a3f0-e1c1c8eadbad";
        let root_b_uuid = "05cdb533-2132-4cf9-8802-cb69a71f0c2a";
        let usr_b_uuid = "95f66080-cb1c-400c-8841-06f7fd8380a1";
        let usr_hash_b_uuid = "0b76cf98-d6f7-478c-a93c-d6f912c9b0bd";
        let lazy_partitions = vec![
            format!("boot-b:{boot_b_uuid}"),
            format!("root-b:{root_b_uuid}"),
            format!("usr-b:{usr_b_uuid}"),
            format!("usr-hash-b:{usr_hash_b_uuid}"),
        ];
        let host_status = generate_host_status(
            &history,
            lsblk_output.clone().blockdevices,
            &lazy_partitions,
            &disk,
        )
        .unwrap();
        print!(
            "host_status:\n{}",
            serde_yaml::to_string(&host_status).unwrap_or("Failed to serialize Host Status".into())
        );

        assert_eq!(host_status.spec.storage.disks.len(), 1);
        assert_eq!(host_status.spec.storage.filesystems.len(), 7);
        assert_eq!(host_status.spec.storage.verity.len(), 1);

        // Check that all partitions are present in PartitionPaths
        assert!(host_status.partition_paths.contains_key("boot-a"));
        assert!(host_status.partition_paths.contains_key("boot-b"));
        assert!(host_status.partition_paths.contains_key("esp"));
        assert!(host_status.partition_paths.contains_key("home"));
        assert!(host_status.partition_paths.contains_key("root-a"));
        assert!(host_status.partition_paths.contains_key("root-b"));
        assert!(host_status.partition_paths.contains_key("srv"));
        assert!(host_status.partition_paths.contains_key("trident"));
        assert!(host_status.partition_paths.contains_key("usr-a"));
        assert!(host_status.partition_paths.contains_key("usr-b"));
        assert!(host_status.partition_paths.contains_key("usr-hash-a"));
        assert!(host_status.partition_paths.contains_key("usr-hash-b"));
        // Check that all partition uuids are as expected for lazy partition overridees
        assert_eq!(
            host_status.partition_paths.get("boot-b").unwrap(),
            &PathBuf::from(format!("/dev/disk/by-partuuid/{boot_b_uuid}"))
        );
        assert_eq!(
            host_status.partition_paths.get("root-b").unwrap(),
            &PathBuf::from(format!("/dev/disk/by-partuuid/{root_b_uuid}"))
        );
        assert_eq!(
            host_status.partition_paths.get("usr-b").unwrap(),
            &PathBuf::from(format!("/dev/disk/by-partuuid/{usr_b_uuid}"))
        );
        assert_eq!(
            host_status.partition_paths.get("usr-hash-b").unwrap(),
            &PathBuf::from(format!("/dev/disk/by-partuuid/{usr_hash_b_uuid}"))
        );
        assert_eq!(host_status.partition_paths.len(), 12);
    }

    #[test]
    fn test_parse_lazy_partitions_with_bad_lazy_partitions() {
        let history: Vec<PrismHistoryEntry> =
            serde_json::from_str(LAZY_PRISM_HISTORY).expect("Failed to parse Prism history");

        let prism_partitions = &history
            .iter()
            .rev()
            .map(|entry| entry.config.storage.as_ref())
            .find(|storage| storage.is_some_and(|s| !s.disks.is_empty()))
            .flatten()
            .unwrap()
            .disks
            .first()
            .unwrap()
            .partitions;

        // Not colon-separated
        assert_eq!(
            parse_lazy_partitions(&["no-colon-in-string".to_string()], prism_partitions)
                .unwrap_err()
                .to_string(),
            "Lazy partitions must be provided as colon-separated <b-partition-name>:<b-partition-partuuid> pairs"
        );

        // no partition name
        assert_eq!(
            parse_lazy_partitions(
                &[":6d792d45-30bc-4764-a3f0-e1c1c8eadbad".to_string()],
                prism_partitions,
            )
            .unwrap_err()
            .to_string(),
            "Lazy partitions must be provided as <b-partition-name>:<b-partition-partuuid> pairs"
        );

        // no partition uuid
        assert_eq!(
            parse_lazy_partitions(&["foo-b:".to_string()], prism_partitions)
                .unwrap_err()
                .to_string(),
            "Lazy partitions must be provided as <b-partition-name>:<b-partition-partuuid> pairs"
        );

        // invalid partition uuid
        assert_eq!(
            parse_lazy_partitions(&["foo-b:asd".to_string()], prism_partitions)
                .unwrap_err()
                .to_string(),
            "Invalid UUID format: asd: invalid character: expected an optional prefix of `urn:uuid:` followed by [0-9a-fA-F-], found `s` at 2"
        );

        // partition doesn't end in '-b'
        assert_eq!(
            parse_lazy_partitions(
                &["no_dash_b:6d792d45-30bc-4764-a3f0-e1c1c8eadbad".to_string()],
                prism_partitions,
            )
            .unwrap_err()
            .to_string(),
            "Lazy partitions must end with '-b'"
        );

        // no corresponding '-a' partition
        assert_eq!(
            parse_lazy_partitions(
                &["foo-b:6d792d45-30bc-4764-a3f0-e1c1c8eadbad".to_string()],
                prism_partitions,
            )
            .unwrap_err()
            .to_string(),
            "No corresponding '-a' partition found for lazy partition 'foo-b'"
        );
    }

    #[test]
    fn test_find_history_file() {
        let nonexistent = Path::new("/foo/blah.json");
        let existing_file = NamedTempFile::new().unwrap();

        // test nothing exists
        let history_file = find_history_file(None, &[nonexistent]);
        history_file.unwrap_err();

        // test nothing provided, first default exists
        let history_file = find_history_file(None, &[existing_file.path(), nonexistent]);
        assert_eq!(
            history_file.unwrap().display().to_string(),
            existing_file.path().display().to_string()
        );

        // test nothing provided, second default exists
        let history_file = find_history_file(None, &[nonexistent, existing_file.path()]);
        assert_eq!(
            history_file.unwrap().display().to_string(),
            existing_file.path().display().to_string()
        );

        // test use provided
        let provided_file = NamedTempFile::new().unwrap();
        let existing_file = NamedTempFile::new().unwrap();
        let history_file = find_history_file(Some(provided_file.path()), &[existing_file.path()]);
        assert_eq!(
            history_file.unwrap().display().to_string(),
            provided_file.path().display().to_string()
        );

        // test provided does not exist
        let history_file = find_history_file(Some(nonexistent), &[existing_file.path()]);
        history_file.unwrap_err();

        // test default paths do not exist
        let history_file = find_history_file(None, &[nonexistent]);
        history_file.unwrap_err();
    }
}
