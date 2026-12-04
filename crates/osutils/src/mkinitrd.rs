use std::{io::Write, os::unix::fs::PermissionsExt, path::Path};

use anyhow::{Context, Error};
use log::debug;
use tempfile::NamedTempFile;

use trident_api::error::{ReportError, ServicingError, TridentError};

use crate::{dependencies::Dependency, udevadm};

/// Verity workaround script
///
/// We rely on systemd's `Uphold=` directive to ensure that the
/// `systemd-veritysetup@root.service` service is started automatically if/when
/// the required partitions become available.
///
/// The script below scans the `BindsTo=` directive of the service file and
/// creates an override file for each partition listed in the directive.
pub const VERITY_RACE_CONDITION_WORKAROUND: &str = r#"
SERVICE_FILE=/run/systemd/generator/systemd-veritysetup\@root.service
OVERRIDE_ROOT=/etc/systemd/system

if [ -f $SERVICE_FILE ]; then
    echo "File $SERVICE_FILE exists. Injecting verity workaround..."
    SERVICE_NAME="${SERVICE_FILE##*/}"
    echo "Service name: $SERVICE_NAME"
    PARTITIONS=$(cat $SERVICE_FILE | sed -n 's/BindsTo=//p')
    for PARTITION in $PARTITIONS; do
        echo "Injecting override for partition: $PARTITION"
        mkdir -p $OVERRIDE_ROOT/$PARTITION.d/
        OVERRIDE_FILE=$OVERRIDE_ROOT/$PARTITION.d/override.conf
        cat << EOF > $OVERRIDE_FILE
[Unit]
Upholds=$SERVICE_NAME
EOF
        echo "Created '$OVERRIDE_FILE' with contents:"
        cat $OVERRIDE_FILE
        printf "\n"
    done
    systemctl daemon-reload
fi
"#;

/// Generate a new initrd image using either mkinitrd or dracut.
///
/// If mkinitrd is available, it will be used. Azl 3.0 doesn't have mkinitrd anymore, so dracut is
/// used instead.
///
/// A udev rescan is performed before regenerating. The primary rescan happens
/// earlier in storage::initialize_block_devices(), but this ensures dracut sees clean state even
/// if that earlier rescan was skipped or failed.
pub fn execute(debug: bool) -> Result<(), TridentError> {
    // Ensure the kernel's device table is current before dracut scans it.
    // The primary udev rescan runs after block device setup (storage/mod.rs), but we repeat
    // it here in case mkinitrd is called from a different path or the earlier rescan failed.
    debug!("Triggering udev rescan before initrd regeneration");
    if let Err(e) = udevadm::trigger() {
        debug!("udevadm trigger failed, continuing: {e}");
    }
    if let Err(e) = udevadm::settle() {
        debug!("udevadm settle failed, continuing: {e}");
    }

    if Path::new("/usr/bin/mkinitrd").exists() {
        Dependency::Mkinitrd
            .cmd()
            .run_and_check()
            .structured(ServicingError::RegenerateInitrd)
    } else {
        run_dracut(debug).structured(ServicingError::RegenerateInitrd)
    }
}

/// Wrapper around dracut to regenerate the initrd with specific options
fn run_dracut(debug: bool) -> Result<(), Error> {
    // Create a temp file
    let mut script = NamedTempFile::new().context("Failed to create temporary file")?;
    // Write the worakround script to the temp file
    script
        .write(VERITY_RACE_CONDITION_WORKAROUND.as_bytes())
        .context("Failed to write script to temporary file")?;

    // Flush the temp file
    script.flush().context("Failed to flush temporary file")?;

    // Set the permissions of the temp file to 755
    std::fs::set_permissions(script.path(), std::fs::Permissions::from_mode(0o755))
        .context("Failed to set permissions of temporary file")?;

    let mut cmd = Dependency::Dracut.cmd().with_arg("--force");

    if debug {
        cmd.arg("--debug").arg("-L").arg("6");
    }

    cmd.arg("--regenerate-all")
        .arg("--zstd")
        .arg("--include")
        .arg("/usr/lib/locale")
        .arg("/usr/lib/locale")
        .arg("--include")
        .arg(script.path())
        .arg("/lib/dracut/hooks/cmdline/10-verity-workaround.sh")
        .run_and_check()
        .context("Failed to run dracut")
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink, process::Command};

    use super::VERITY_RACE_CONDITION_WORKAROUND;

    #[test]
    fn test_verity_workaround_without_basename() {
        let temp = tempfile::tempdir().unwrap();
        let service = temp.path().join("systemd-veritysetup@root.service");
        let overrides = temp.path().join("overrides");
        let bin = temp.path().join("bin");
        fs::create_dir(&bin).unwrap();
        fs::write(&service, "BindsTo=dev-root.device dev-root-hash.device\n").unwrap();
        for (name, target) in [
            ("cat", "/bin/cat"),
            ("sed", "/bin/sed"),
            ("mkdir", "/bin/mkdir"),
            ("systemctl", "/bin/true"),
        ] {
            symlink(target, bin.join(name)).unwrap();
        }
        let script = VERITY_RACE_CONDITION_WORKAROUND
            .replace(
                r"SERVICE_FILE=/run/systemd/generator/systemd-veritysetup\@root.service",
                &format!("SERVICE_FILE={}", service.display()),
            )
            .replace(
                "OVERRIDE_ROOT=/etc/systemd/system",
                &format!("OVERRIDE_ROOT={}", overrides.display()),
            );
        let output = Command::new("/bin/sh")
            .args(["-c", &script])
            .env("PATH", &bin)
            .output()
            .unwrap();
        assert!(output.status.success(), "{:?}", output);
        for partition in ["dev-root.device", "dev-root-hash.device"] {
            assert_eq!(
                fs::read_to_string(overrides.join(format!("{partition}.d/override.conf"))).unwrap(),
                "[Unit]\nUpholds=systemd-veritysetup@root.service\n"
            );
        }
    }
}

#[cfg(feature = "functional-test")]
#[cfg_attr(not(test), allow(unused_imports, dead_code))]
mod functional_test {
    use super::*;

    use pytest_gen::functional_test;

    use crate::osrelease;

    #[functional_test]
    fn test_regenerate_initrd() {
        let pattern = if osrelease::is_azl3().unwrap() {
            "/boot/initramfs-*.azl3.img"
        } else if osrelease::is_azl4().unwrap() {
            "/boot/initramfs-*.azl4*.img"
        } else {
            "/boot/initrd.img-*"
        };

        let initrd_path = glob::glob(pattern).unwrap().next();
        let original = &initrd_path;
        if let Some(initrd_path) = &initrd_path {
            std::fs::remove_file(initrd_path.as_ref().unwrap()).unwrap();
        }

        execute(false).unwrap();

        // Some initrd should have been created
        let initrd_path = glob::glob(pattern).unwrap().next();
        assert!(initrd_path.is_some());

        // And the filename should match the original, if it previously existed
        if let Some(original) = original {
            let initrd_path = initrd_path.unwrap().unwrap();
            assert_eq!(original.as_ref().unwrap(), &initrd_path);
        }
    }
}
