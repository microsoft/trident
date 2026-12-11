use std::{path::Path, time::Duration};

use anyhow::{Context, Error};
use log::warn;
use uuid::Uuid;

use crate::dependencies::Dependency;

fn run(device_path: impl AsRef<Path>, tag: &str) -> Result<String, Error> {
    let output = Dependency::Blkid
        .cmd()
        .arg("-o") // output format
        .arg("value") // single value
        .arg("-s") // tag
        .arg(tag)
        .arg(device_path.as_ref())
        .output_and_check()
        .context("Failed to execute blkid")?;

    // Trim only the line ending blkid appends. A general trim would eat
    // leading and trailing spaces, which are legal in a filesystem label and
    // must survive if the label is to be reproduced faithfully.
    Ok(output.trim_end_matches(['\n', '\r']).to_owned())
}

/// Probes an uncached filesystem UUID in udev's encoded form.
///
/// Returns `None` when blkid exits with status 2 or reports no UUID; neither
/// proves that a UUID is absent. Other failures, including exceeding the
/// two-second timeout, are returned as errors.
pub fn probe_uuid_encoded(device: &Path) -> Result<Option<String>, Error> {
    let output = Dependency::Blkid
        .cmd()
        .args(["-p", "-o", "udev", "--"])
        .arg(device)
        .timeout(Duration::from_secs(2))
        .output()
        .with_context(|| format!("Failed to probe '{}'", device.display()))?;

    if output.code() == Some(2) {
        warn!(
            "UUID probe inconclusive for '{}': blkid exited with status 2; stderr={:?}",
            device.display(),
            output.error_output()
        );
        return Ok(None);
    }

    let output = output
        .check_output()
        .with_context(|| format!("Failed to probe '{}'", device.display()))?;

    Ok(output
        .lines()
        .find_map(|line| line.strip_prefix("ID_FS_UUID_ENC="))
        .filter(|value| !value.is_empty())
        .map(str::to_owned))
}

fn get_filesystem_uuid_raw(device_path: impl AsRef<Path>) -> Result<String, Error> {
    run(device_path, "UUID")
}

pub fn get_filesystem_uuid(device_path: impl AsRef<Path>) -> Result<Uuid, Error> {
    let output = get_filesystem_uuid_raw(&device_path)?;
    Uuid::parse_str(output.as_str()).context(format!(
        "Failed to get UUID for path '{}', received '{}'",
        device_path.as_ref().display(),
        output
    ))
}

pub fn get_partition_label(device_path: impl AsRef<Path>) -> Result<String, Error> {
    run(device_path, "PARTLABEL")
}

/// Returns the filesystem label of the filesystem at `device_path`, which may
/// be a block device or a filesystem image file.
///
/// This is the label `/dev/disk/by-label/` is built from, and is distinct from
/// the GPT partition name returned by [`get_partition_label`].
pub fn get_filesystem_label(device_path: impl AsRef<Path>) -> Result<String, Error> {
    run(device_path, "LABEL")
}

#[cfg(feature = "functional-test")]
#[cfg_attr(not(test), allow(unused_imports, dead_code))]
mod functional_test {
    use super::*;

    use uuid::Uuid;

    use pytest_gen::functional_test;

    #[functional_test(feature = "helpers")]
    fn test_run_success() {
        let partlabel = super::run(Path::new("/dev/sda1"), "PARTLABEL").unwrap();
        assert_eq!(partlabel, "esp");

        let uuid = super::run(Path::new("/dev/sda2"), "UUID").unwrap();
        Uuid::parse_str(&uuid).unwrap();

        let partlabel = super::run(Path::new("/dev/sda2"), "PARTLABEL").unwrap();
        assert_eq!(partlabel, "root-a");

        assert_eq!(super::run(Path::new("/dev/sda1"), "UUID").unwrap().len(), 9);
        // e.g. 8AA2-EE49
    }

    #[functional_test(feature = "helpers", negative = true)]
    fn test_run_fail_on_non_block_file() {
        assert!(super::run(Path::new("/dev/null"), "PARTLABEL")
            .unwrap_err()
            .root_cause()
            .to_string()
            .contains("Dependency 'blkid' finished unsuccessfully"));
    }

    #[functional_test(feature = "helpers", negative = true)]
    fn test_run_fail_on_missing_file() {
        assert!(super::run(Path::new("/dev/does-not-exist"), "PARTLABEL")
            .unwrap_err()
            .root_cause()
            .to_string()
            .contains("Dependency 'blkid' finished unsuccessfully"));
    }

    #[functional_test(feature = "helpers")]
    fn test_get_filesystem_uuid_raw_success() {
        let uuid = super::get_filesystem_uuid_raw(Path::new("/dev/sda2")).unwrap();
        Uuid::parse_str(&uuid).unwrap();
        assert_eq!(super::run(Path::new("/dev/sda2"), "UUID").unwrap(), uuid);
    }

    #[functional_test(feature = "helpers", negative = true)]
    fn test_get_filesystem_uuid_raw_fail_on_missing_file() {
        assert!(
            super::get_filesystem_uuid_raw(Path::new("/dev/does-not-exist"))
                .unwrap_err()
                .root_cause()
                .to_string()
                .contains("Dependency 'blkid' finished unsuccessfully")
        );
    }

    #[functional_test(feature = "helpers")]
    fn test_get_filesystem_uuid_success() {
        let uuid = super::get_filesystem_uuid(Path::new("/dev/sda2")).unwrap();
        assert_eq!(
            super::run(Path::new("/dev/sda2"), "UUID").unwrap(),
            uuid.to_string()
        );
    }

    #[functional_test(feature = "helpers", negative = true)]
    fn test_get_filesystem_uuid_fail_on_missing_file() {
        assert!(super::get_filesystem_uuid(Path::new("/dev/does-not-exist"))
            .unwrap_err()
            .root_cause()
            .to_string()
            .contains("Dependency 'blkid' finished unsuccessfully"));
    }

    #[functional_test(feature = "helpers", negative = true)]
    fn test_get_filesystem_uuid_fail_on_vfat() {
        assert_eq!(
            super::get_filesystem_uuid(Path::new("/dev/sda1"))
                .unwrap_err()
                .root_cause()
                .to_string(),
            "invalid group count: expected 5, found 2"
        );
    }

    #[functional_test(feature = "helpers")]
    fn test_get_partition_label_success() {
        let partlabel = super::get_partition_label(Path::new("/dev/sda1")).unwrap();
        assert_eq!(partlabel, "esp");
    }

    #[functional_test(feature = "helpers", negative = true)]
    fn test_get_partition_label_fail_on_missing_file() {
        assert!(super::get_partition_label(Path::new("/dev/does-not-exist"))
            .unwrap_err()
            .root_cause()
            .to_string()
            .contains("Dependency 'blkid' finished unsuccessfully"));
    }
}
