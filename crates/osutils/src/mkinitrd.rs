use std::{
    fs::OpenOptions,
    io::Write,
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    path::Path,
};

use anyhow::{Context, Error};
use log::debug;
use tempfile::NamedTempFile;

use trident_api::error::{ReportError, ServicingError, TridentError};

use crate::dependencies::Dependency;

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
    SERVICE_NAME=$(basename $SERVICE_FILE)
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

const CAPTURE_INITRD_UUIDS: &str = r#"
printf 'BCF: BY-UUID LINKS %s POST-GENERATION PROBES\n' "$4"
ls -l -- "$1"

printf 'BCF: TARGET FSTAB\n'
cat -- "$3"

found=0
for image in "$2"/initramfs-*.img "$2"/initrd.img-*; do
    [[ -f "$image" ]] || continue
    found=$((found + 1))
    printf 'BCF: GENERATED INITRD UUID DEPENDENCIES: %s\n' "$image"
    lsinitrd "$image" \
        etc/fstab \
        etc/cmdline \
        'etc/cmdline.d/*.conf' \
        'lib/dracut/hooks/initqueue/finished/*' \
        'usr/lib/dracut/hooks/initqueue/finished/*' \
        'etc/systemd/system/*.mount' \
        'etc/systemd/system/*.device.d/*.conf'
    status=$?
    printf 'BCF: INITRD INSPECTION EXIT STATUS: %s\n' "$status"
done
if [[ "$found" -eq 0 ]]; then
    printf 'BCF: No generated initrd images found in %s\n' "$2"
fi
printf 'BCF: FINISHED UUID CAPTURE %s PROBES\n' "$4"
"#;

/// Generate a new initrd image using either mkinitrd or dracut.
///
/// If mkinitrd is available, it will be used. Azl 3.0 doesn't have mkinitrd anymore, so dracut is
/// used instead.
///
/// A best-effort udev refresh is performed before regenerating. The primary
/// refresh happens earlier in storage::initialize_block_devices().
pub fn execute(debug: bool) -> Result<(), TridentError> {
    let serial_debug = |message: &str| {
        debug!("{message}");
        // Do not wait for a carrier or a writable serial buffer.
        if let Ok(mut serial) = OpenOptions::new()
            .write(true)
            .custom_flags(nix::libc::O_NOCTTY | nix::libc::O_NONBLOCK)
            .open("/dev/ttyS0")
        {
            let _ = writeln!(serial, "{message}");
        }
    };

    let serial_command = |name: &str, dependency: Dependency, args: &[&str]| {
        serial_debug(&format!("BCF: CHECKING {name}"));
        match dependency.cmd().args(args).output() {
            Ok(output) => serial_debug(&format!(
                "BCF: {name}: success={}, exit code={:?}\n{}",
                output.success(),
                output.code(),
                output.output_report(),
            )),
            Err(error) => {
                serial_debug(&format!("BCF: {name} failed, continuing: {error}"));
            }
        }
        serial_debug(&format!("BCF: CHECKED {name}"));
    };

    for (name, dependency, args) in [
        ("udevadm trigger", Dependency::Udevadm, &["trigger"][..]),
        ("udevadm settle", Dependency::Udevadm, &["settle"][..]),
    ] {
        serial_command(name, dependency, args);
    }

    let result = if Path::new("/usr/bin/mkinitrd").exists() {
        Dependency::Mkinitrd
            .cmd()
            .run_and_check()
            .structured(ServicingError::RegenerateInitrd)
    } else {
        run_dracut(debug).structured(ServicingError::RegenerateInitrd)
    };

    // Preserve aliases and embedded dependencies before lsblk/blkid can affect discovery.
    let capture_uuid_state = |phase: &str| {
        serial_command(
            &format!("by-UUID links and generated initrd UUID dependencies {phase} probes"),
            Dependency::Bash,
            &[
                "-c",
                CAPTURE_INITRD_UUIDS,
                "bcf-initrd-uuid-capture",
                "/dev/disk/by-uuid",
                "/boot",
                "/etc/fstab",
                phase,
            ],
        );
    };
    capture_uuid_state("BEFORE");

    // Probe after regeneration to avoid masking a UUID-discovery race.
    for (name, dependency, args) in [
        (
            "lsblk /dev/nvme0n1 /dev/nvme1n1",
            Dependency::Lsblk,
            &[
                "--ascii",
                "--paths",
                "--output",
                "NAME,TYPE,FSTYPE,UUID,PARTUUID,PARTLABEL,MOUNTPOINTS",
                "/dev/nvme0n1",
                "/dev/nvme1n1",
            ][..],
        ),
        (
            "blkid -c /dev/null (all devices)",
            Dependency::Blkid,
            &["-c", "/dev/null"][..],
        ),
        (
            "udevadm info /dev/nvme0n1p1",
            Dependency::Udevadm,
            &["info", "--query=property", "--name=/dev/nvme0n1p1"][..],
        ),
    ] {
        serial_command(name, dependency, args);
    }

    capture_uuid_state("AFTER");

    result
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
    use super::*;

    fn capture_uuids(images: &[&str], inspector: &str, phase: &str) -> String {
        let fixture = tempfile::tempdir().unwrap();
        let uuid_dir = fixture.path().join("by-uuid");
        let boot_dir = fixture.path().join("boot");
        let bin_dir = fixture.path().join("bin");
        for dir in [&uuid_dir, &boot_dir, &bin_dir] {
            std::fs::create_dir(dir).unwrap();
        }
        // Keep a dangling old alias too: hiding it would lose the evidence.
        for uuid in ["old-uuid", "new-uuid"] {
            std::os::unix::fs::symlink("../../nvme0n1p3", uuid_dir.join(uuid)).unwrap();
        }
        let fstab = fixture.path().join("fstab");
        std::fs::write(&fstab, "UUID=new-uuid /boot/efi vfat defaults 0 2\n").unwrap();
        for image in images {
            std::fs::write(boot_dir.join(image), []).unwrap();
        }
        let lsinitrd = bin_dir.join("lsinitrd");
        std::fs::write(&lsinitrd, inspector).unwrap();
        std::fs::set_permissions(&lsinitrd, std::fs::Permissions::from_mode(0o755)).unwrap();
        let output = std::process::Command::new("/bin/bash")
            .args(["-c", CAPTURE_INITRD_UUIDS, "test-uuid-capture"])
            .arg(&uuid_dir)
            .arg(&boot_dir)
            .arg(&fstab)
            .arg(phase)
            .env(
                "PATH",
                format!(
                    "{}:{}",
                    bin_dir.display(),
                    std::env::var("PATH").unwrap_or_default()
                ),
            )
            .output()
            .unwrap();
        assert!(output.status.success());
        String::from_utf8(output.stdout).unwrap()
    }

    #[test]
    fn captures_dangling_aliases_before_inspecting_each_initrd() {
        let output = capture_uuids(
            &["initramfs-6.azl3.img", "initrd.img-6"],
            "#!/bin/sh\nprintf 'INSPECTING:%s\\n' \"$1\"\nprintf 'MEMBERS:%s\\n' \"$@\"\nexit 7\n",
            "BEFORE",
        );
        let first_inspection = output.find("INSPECTING:").unwrap();
        for alias in ["old-uuid -> ../../nvme0n1p3", "new-uuid -> ../../nvme0n1p3"] {
            assert!(output.find(alias).unwrap() < first_inspection);
        }
        assert!(output.contains("UUID=new-uuid /boot/efi vfat"));
        assert_eq!(output.matches("INSPECTING:").count(), 2);
        assert!(output.contains("/initramfs-6.azl3.img"));
        assert!(output.contains("/initrd.img-6"));
        assert!(output.contains("MEMBERS:etc/fstab"));
        assert!(output.contains("MEMBERS:etc/cmdline.d/*.conf"));
        assert!(output.contains("MEMBERS:usr/lib/dracut/hooks/initqueue/finished/*"));
        assert_eq!(
            output.matches("INITRD INSPECTION EXIT STATUS: 7").count(),
            2
        );
        assert!(output.contains("FINISHED UUID CAPTURE BEFORE PROBES"));
    }

    #[test]
    fn captures_links_and_fstab_when_no_initrd_exists() {
        let output = capture_uuids(&[], "#!/bin/sh\nexit 99\n", "AFTER");
        assert!(output.contains("old-uuid -> ../../nvme0n1p3"));
        assert!(output.contains("UUID=new-uuid /boot/efi vfat"));
        assert!(output.contains("No generated initrd images found"));
        assert!(!output.contains("INITRD INSPECTION EXIT STATUS"));
        assert!(output.contains("FINISHED UUID CAPTURE AFTER PROBES"));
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
