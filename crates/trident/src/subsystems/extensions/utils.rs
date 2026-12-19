use std::{
    collections::HashMap,
    path::{Path, PathBuf},
};

use anyhow::{ensure, Context, Error};

use osutils::{container, dependencies::Dependency};
use trident_api::{
    config::Extension,
    constants::{DEFAULT_CONFEXT_DIRECTORY, DEFAULT_SYSEXT_DIRECTORY},
    error::TridentResultExt,
    primitives::hash::Sha384Hash,
};

use crate::engine::EngineContext;

use super::{ExtensionData, ExtensionType, ExtensionsSubsystem};

impl ExtensionsSubsystem {
    /// Returns the path of an extension from the old Host Configuration that
    /// matches the given SHA384 hash, if one exists. Otherwise, checks to see
    /// if the extension has been downloaded already in the staging directory.
    pub(crate) fn find_existing_extension_path(
        &self,
        target_hash: &Sha384Hash,
        old_hc_extensions: &[Extension],
    ) -> Result<Option<PathBuf>, Error> {
        // Search the old Host Configurations for the extension. If a path exists
        // for the extension and a file exists at the path, return the path.
        if let Some(ext) = old_hc_extensions
            .iter()
            // Extension must match on Sha384 hash
            .find(|hc_ext| *target_hash == hc_ext.sha384)
        {
            let ext_path = ext.path.clone().with_context(|| {
                format!("Failed to retrieve path of extension image '{}'", ext.url)
            })?;
            // Check if Trident is running in a container, and adjust path accordingly.
            let adjusted_path = container::get_host_relative_path(ext_path.clone())
                .unstructured("Failed to adjust file path for container")?;
            // Ensure that file exists.
            ensure!(
                adjusted_path.exists(),
                "Expected to find extension image from URL '{}' at path '{}', but path does not exist",
                ext.url,
                ext_path.display() // Display unadjusted path for readability
            );
            return Ok(Some(adjusted_path));
        }

        // Check if file has been downloaded already to the staging directory.
        let expected_staging_directory_file_path =
            self.staging_dir.join(format!("{target_hash}.raw"));
        let adjusted_path = container::get_host_relative_path(expected_staging_directory_file_path)
            .unstructured("Failed to adjust file path for container")?;
        // Ensure that file exists before returning it.
        if adjusted_path.exists() {
            return Ok(Some(adjusted_path));
        }

        Ok(None)
    }

    /// Returns `true` if the subsystem's internal state of extension images
    /// matches that in the Engine Context. Returns `false` if any discrepancies
    /// are found.
    pub(crate) fn internal_state_matches_engine_ctx(&self, ctx: &EngineContext) -> bool {
        let (sysexts_new, confexts_new): (Vec<_>, Vec<_>) = self
            .extensions
            .iter()
            .partition(|e| e.ext_type == ExtensionType::Sysext);
        let (sysexts_old, confexts_old): (Vec<_>, Vec<_>) = self
            .extensions_old
            .iter()
            .partition(|e| e.ext_type == ExtensionType::Sysext);

        extensions_match(&sysexts_new, &ctx.spec.os.sysexts)
            && extensions_match(&confexts_new, &ctx.spec.os.confexts)
            && extensions_match(&sysexts_old, &ctx.spec_old.os.sysexts)
            && extensions_match(&confexts_old, &ctx.spec_old.os.confexts)
    }
}

fn extensions_match(internal_exts: &[&ExtensionData], hc_exts: &[Extension]) -> bool {
    if internal_exts.len() != hc_exts.len() {
        return false;
    }

    let internal_exts_map: HashMap<_, _> = internal_exts
        .iter()
        .map(|e| (&e.sha384, (&e.path, &e.ext_type)))
        .collect();
    // Iterate through all extensions in the Host Configuration and ensure that
    // each extension image matches a corresponding extension image on SHA384
    // hash and path.
    hc_exts.iter().all(|ext| {
        internal_exts_map
            .get(&ext.sha384)
            .is_some_and(|(internal_path, ext_type)| match &ext.path {
                Some(hc_path) => *internal_path == hc_path,
                None => {
                    let default_dir = match ext_type {
                        ExtensionType::Confext => DEFAULT_CONFEXT_DIRECTORY,
                        ExtensionType::Sysext => DEFAULT_SYSEXT_DIRECTORY,
                    };
                    internal_path.starts_with(default_dir)
                }
            })
    })
}

/// Mounts the extension image.
pub(crate) fn attach_device_and_mount(
    image_file_path: &Path,
    mount_path: &Path,
) -> Result<String, Error> {
    let loop_device_output = Dependency::Losetup
        .cmd()
        .arg("-f")
        .arg("--show")
        .arg(image_file_path)
        .output_and_check()
        .context("Failed to attach loop device")?;
    let loop_device = loop_device_output.trim();

    // Must mount with option '-t ddi', which internally invokes systemd-dissect
    // as a helper to parse the partitions in the image.
    let mount_result = Dependency::Mount
        .cmd()
        .arg("-t")
        .arg("ddi")
        .arg(loop_device)
        .arg(mount_path)
        .run_and_check();
    if let Err(e) = mount_result {
        // Detach the loop device if mounting failed.
        Dependency::Losetup
            .cmd()
            .arg("-d")
            .arg(loop_device)
            .run_and_check()
            .context("Failed to clean up loop device after mount failed")?;
        // After detaching the loop device, return mount error.
        return Err(e.into());
    }

    Ok(loop_device.to_string())
}

/// Unmounts the extension image.
pub(crate) fn detach_device_and_unmount(
    device_path: String,
    mount_path: &Path,
) -> Result<(), Error> {
    Dependency::Umount
        .cmd()
        .arg(mount_path)
        .run_and_check()
        .context("Failed to unmount extension image")?;
    Dependency::Losetup
        .cmd()
        .arg("-d")
        .arg(device_path)
        .run_and_check()
        .context("Failed to detach loop device")?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{fs, path::PathBuf};

    use tempfile::{NamedTempFile, TempDir};
    use url::Url;

    use trident_api::primitives::hash::Sha384Hash;

    #[test]
    fn test_find_existing_extension_path_found() {
        // Test Case: match hash to an extension in the old Host Configuration.
        let hash = Sha384Hash::from("a".repeat(96));
        let file = NamedTempFile::new().unwrap();
        let path = file.path().to_path_buf();
        let mut subsystem = ExtensionsSubsystem::default();
        let old_extensions = vec![Extension {
            url: Url::parse("https://example.com/ext1.raw").unwrap(),
            sha384: hash.clone(),
            path: Some(path.clone()),
        }];
        assert_eq!(
            subsystem
                .find_existing_extension_path(&hash, &old_extensions)
                .unwrap(),
            Some(path.clone())
        );

        // Test Case: match hash to a file in the staging directory.
        subsystem.staging_dir = TempDir::new().unwrap().into_path();
        let staging_dir_file_path = subsystem.staging_dir.join(format!("{hash}.raw"));
        fs::rename(path, &staging_dir_file_path).unwrap();
        assert_eq!(
            subsystem.find_existing_extension_path(&hash, &[]).unwrap(),
            Some(staging_dir_file_path.clone())
        );

        // Clean-up
        fs::remove_file(staging_dir_file_path).unwrap();
    }

    #[test]
    fn test_find_existing_extension_path_not_found() {
        // Test Case: target hash not found in old Host Configuration and no
        // file is found in the staging directory.
        let hash1 = Sha384Hash::from("a".repeat(96));
        let hash2 = Sha384Hash::from("b".repeat(96));
        let old_extensions = vec![Extension {
            url: Url::parse("https://example.com/ext2.raw").unwrap(),
            sha384: hash2,
            path: Some(PathBuf::from("/var/lib/extensions/ext1.raw")),
        }];
        let subsystem = ExtensionsSubsystem::default();
        assert_eq!(
            subsystem
                .find_existing_extension_path(&hash1, &old_extensions)
                .unwrap(),
            None
        );
    }

    #[test]
    fn test_extensions_match_success() {
        // Test Case 1: Both empty
        assert!(extensions_match(&[], &[]));

        let hash1 = Sha384Hash::from("a".repeat(96));
        let hash2 = Sha384Hash::from("b".repeat(96));

        let internal_exts = [
            ExtensionData {
                id: "ext1".to_string(),
                name: "ext1".to_string(),
                sha384: hash1.clone(),
                path: PathBuf::from("/var/lib/extensions/ext1.raw"),
                temp_path: PathBuf::from("/tmp/ext1.raw"),
                ext_type: ExtensionType::Sysext,
            },
            ExtensionData {
                id: "ext2".to_string(),
                name: "ext2".to_string(),
                sha384: hash2.clone(),
                path: PathBuf::from("/var/lib/extensions/ext2.raw"),
                temp_path: PathBuf::from("/tmp/ext2.raw"),
                ext_type: ExtensionType::Sysext,
            },
        ];

        let hc_exts = vec![
            Extension {
                url: Url::parse("https://example.com/ext1.raw").unwrap(),
                sha384: hash1,
                path: Some(PathBuf::from("/var/lib/extensions/ext1.raw")),
            },
            Extension {
                url: Url::parse("https://example.com/ext2.raw").unwrap(),
                sha384: hash2,
                path: Some(PathBuf::from("/var/lib/extensions/ext2.raw")),
            },
        ];

        let internal_refs: Vec<_> = internal_exts.iter().collect();
        assert!(extensions_match(&internal_refs, &hc_exts));
    }

    #[test]
    fn test_extensions_match_missing_extension() {
        let hash1 = Sha384Hash::from("a".repeat(96));
        let hash2 = Sha384Hash::from("b".repeat(96));

        let internal_exts = [ExtensionData {
            id: "ext1".to_string(),
            name: "ext1".to_string(),
            sha384: hash1.clone(),
            path: PathBuf::from("/var/lib/extensions/ext1.raw"),
            temp_path: PathBuf::from("/tmp/ext1.raw"),
            ext_type: ExtensionType::Sysext,
        }];

        let hc_exts = vec![
            Extension {
                url: Url::parse("https://example.com/ext1.raw").unwrap(),
                sha384: hash1,
                path: Some(PathBuf::from("/var/lib/extensions/ext1.raw")),
            },
            Extension {
                url: Url::parse("https://example.com/ext2.raw").unwrap(),
                sha384: hash2,
                path: Some(PathBuf::from("/var/lib/extensions/ext2.raw")),
            },
        ];

        let internal_refs: Vec<_> = internal_exts.iter().collect();
        assert!(!extensions_match(&internal_refs, &hc_exts));
    }

    #[test]
    fn test_internal_state_matches_engine_ctx_match() {
        let hash1 = Sha384Hash::from("a".repeat(96));
        let hash2 = Sha384Hash::from("b".repeat(96));
        let hash3 = Sha384Hash::from("c".repeat(96));
        let hash4 = Sha384Hash::from("d".repeat(96));

        let subsystem = ExtensionsSubsystem {
            extensions: vec![
                ExtensionData {
                    id: "sysext1".to_string(),
                    name: "sysext1".to_string(),
                    sha384: hash1.clone(),
                    path: PathBuf::from("/var/lib/extensions/sysext1.raw"),
                    temp_path: PathBuf::from("/tmp/sysext1.raw"),
                    ext_type: ExtensionType::Sysext,
                },
                ExtensionData {
                    id: "confext1".to_string(),
                    name: "confext1".to_string(),
                    sha384: hash2.clone(),
                    path: PathBuf::from("/var/lib/confexts/confext1.raw"),
                    temp_path: PathBuf::from("/tmp/confext1.raw"),
                    ext_type: ExtensionType::Confext,
                },
            ],
            extensions_old: vec![
                ExtensionData {
                    id: "sysext_old".to_string(),
                    name: "sysext_old".to_string(),
                    sha384: hash3.clone(),
                    path: PathBuf::from("/var/lib/extensions/sysext_old.raw"),
                    temp_path: PathBuf::from("/tmp/sysext_old.raw"),
                    ext_type: ExtensionType::Sysext,
                },
                ExtensionData {
                    id: "confext_old".to_string(),
                    name: "confext_old".to_string(),
                    sha384: hash4.clone(),
                    path: PathBuf::from("/var/lib/confexts/confext_old.raw"),
                    temp_path: PathBuf::from("/tmp/confext_old.raw"),
                    ext_type: ExtensionType::Confext,
                },
            ],
            staging_dir: PathBuf::from("/tmp/staging"),
        };

        let mut ctx = EngineContext::default();
        ctx.spec.os.sysexts = vec![Extension {
            url: Url::parse("https://example.com/sysext1.raw").unwrap(),
            sha384: hash1,
            path: Some(PathBuf::from("/var/lib/extensions/sysext1.raw")),
        }];
        ctx.spec.os.confexts = vec![Extension {
            url: Url::parse("https://example.com/confext1.raw").unwrap(),
            sha384: hash2,
            path: Some(PathBuf::from("/var/lib/confexts/confext1.raw")),
        }];
        ctx.spec_old.os.sysexts = vec![Extension {
            url: Url::parse("https://example.com/sysext_old.raw").unwrap(),
            sha384: hash3,
            path: Some(PathBuf::from("/var/lib/extensions/sysext_old.raw")),
        }];
        ctx.spec_old.os.confexts = vec![Extension {
            url: Url::parse("https://example.com/confext_old.raw").unwrap(),
            sha384: hash4,
            path: Some(PathBuf::from("/var/lib/confexts/confext_old.raw")),
        }];

        assert!(subsystem.internal_state_matches_engine_ctx(&ctx));
    }

    #[test]
    fn test_internal_state_matches_engine_ctx_mismatch() {
        // Subsystem is empty, i.e. if Finalize is separate from Stage and
        // internal state resets.
        let subsystem = ExtensionsSubsystem {
            extensions: vec![],
            extensions_old: vec![],
            staging_dir: PathBuf::from("/tmp/staging"),
        };

        let mut ctx = EngineContext::default();
        ctx.spec.os.sysexts = vec![
            Extension {
                url: Url::parse("https://example.com/sysext1.raw").unwrap(),
                sha384: Sha384Hash::from("a".repeat(96)),
                path: Some(PathBuf::from("/var/lib/extensions/sysext1.raw")),
            },
            Extension {
                url: Url::parse("https://example.com/sysext2.raw").unwrap(),
                sha384: Sha384Hash::from("b".repeat(96)),
                path: Some(PathBuf::from("/var/lib/extensions/sysext2.raw")),
            },
        ];

        assert!(!subsystem.internal_state_matches_engine_ctx(&ctx));
    }

    #[test]
    fn test_internal_state_matches_engine_ctx_hash_mismatch() {
        // Old and new sysexts are swapped, i.e. in auto-rollback scenario.
        let hash1 = Sha384Hash::from("a".repeat(96));
        let hash2 = Sha384Hash::from("b".repeat(96));

        let subsystem = ExtensionsSubsystem {
            extensions: vec![ExtensionData {
                id: "sysext1".to_string(),
                name: "sysext1".to_string(),
                sha384: hash1.clone(),
                path: PathBuf::from("/var/lib/extensions/sysext1.raw"),
                temp_path: PathBuf::from("/tmp/sysext1.raw"),
                ext_type: ExtensionType::Sysext,
            }],
            extensions_old: vec![ExtensionData {
                id: "sysext2".to_string(),
                name: "sysext2".to_string(),
                sha384: hash2.clone(),
                path: PathBuf::from("/var/lib/extensions/sysext2.raw"),
                temp_path: PathBuf::from("/tmp/sysext2.raw"),
                ext_type: ExtensionType::Sysext,
            }],
            staging_dir: PathBuf::from("/tmp/staging"),
        };

        let mut ctx = EngineContext::default();
        ctx.spec.os.sysexts = vec![Extension {
            url: Url::parse("https://example.com/sysext2.raw").unwrap(),
            sha384: hash2,
            path: Some(PathBuf::from("/var/lib/extensions/sysext2.raw")),
        }];
        ctx.spec_old.os.sysexts = vec![Extension {
            url: Url::parse("https://example.com/sysext1.raw").unwrap(),
            sha384: hash1,
            path: Some(PathBuf::from("/var/lib/extensions/sysext1.raw")),
        }];

        assert!(!subsystem.internal_state_matches_engine_ctx(&ctx));
    }

    #[test]
    fn test_internal_state_matches_engine_ctx_empty() {
        let subsystem = ExtensionsSubsystem::default();
        let ctx = EngineContext::default();

        assert!(subsystem.internal_state_matches_engine_ctx(&ctx));
    }
}

#[cfg(feature = "functional-test")]
#[cfg_attr(not(test), allow(unused_imports, dead_code))]
mod functional_tests {
    use super::*;

    use std::fs;

    use tempfile::{NamedTempFile, TempDir};

    use pytest_gen::functional_test;

    #[functional_test]
    fn test_attach_device_and_mount_unmount() {
        // Create a minimal ext4 filesystem image
        let temp_file = NamedTempFile::new().unwrap();
        let image_path = temp_file.path();

        // Create a 1MB ext4 filesystem
        Dependency::Mkfs
            .cmd()
            .args([
                "-t",
                "ext4",
                "-q",
                "-L",
                "test",
                image_path.to_str().unwrap(),
                "1M",
            ])
            .run_and_check()
            .unwrap();

        // Create a temporary mount point
        let mount_dir = TempDir::new().unwrap();
        let mount_path = mount_dir.path();

        let device = attach_device_and_mount(image_path, mount_path).unwrap();

        // Verify the device path looks correct (should be /dev/loopX)
        assert!(device.starts_with("/dev/loop"));

        // Verify the filesystem is mounted
        let mountinfo = fs::read_to_string("/proc/mounts").unwrap();
        assert!(
            mountinfo.contains(mount_path.to_str().unwrap()),
            "Mount path should appear in /proc/mounts"
        );

        detach_device_and_unmount(device.clone(), mount_path).unwrap();
        osutils::udevadm::settle().unwrap();

        // Verify the filesystem is no longer mounted
        let mountinfo_after = fs::read_to_string("/proc/mounts").unwrap();
        assert!(
            !mountinfo_after.contains(mount_path.to_str().unwrap()),
            "Mount path should not appear in /proc/mounts after unmount"
        );

        // Verify the loop device is no longer in use
        let losetup_output = Dependency::Losetup
            .cmd()
            .arg("-l")
            .output_and_check()
            .unwrap();
        assert!(
            !losetup_output.contains(&device),
            "Loop device should not appear in losetup -l after detach"
        );
    }

    #[functional_test]
    fn test_attach_device_mount_failure_cleanup() {
        // Create a file that cannot be mounted as a filesystem
        let temp_file = NamedTempFile::new().unwrap();
        let image_path = temp_file.path();
        fs::write(image_path, b"not a valid filesystem").unwrap();

        // Create a temporary mount point
        let mount_dir = TempDir::new().unwrap();
        let mount_path = mount_dir.path();

        // Attempt to attach and mount - should fail
        let result = attach_device_and_mount(image_path, mount_path);
        assert!(result.is_err(), "Should fail to mount invalid filesystem");
        osutils::udevadm::settle().unwrap();

        // Verify no loop devices are left attached
        let losetup_output = Dependency::Losetup
            .cmd()
            .arg("-l")
            .output_and_check()
            .unwrap();
        assert!(
            !losetup_output.contains(image_path.to_str().unwrap()),
            "Loop device should be cleaned up after mount failure"
        );
    }
}
