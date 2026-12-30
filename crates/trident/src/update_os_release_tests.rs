use std::{fs, path::Path, process::Command};

use super::*;
use pytest_gen::functional_test;
use tempfile::TempDir;
use trident_api::{
    config::{Disk, FileSystem, MountPoint, Operation, Partition, PartitionType, Storage},
    error::{ContainerConfigurationError, ErrorKind, InitializationError, InvalidInputError},
};

/// Run each scenario in a private filesystem so `/host` and `/etc` are fixtures.
#[functional_test(feature = "abupdate")]
fn test_update_uses_the_host_release_in_a_container() {
    const CHILD: &str = "TRIDENT_OS_RELEASE_TEST_CASE";
    if let Ok(case) = std::env::var(CHILD) {
        run_update_case(&case);
        return;
    }

    let exe = std::env::current_exe().unwrap();
    let mut failures = Vec::new();
    for (case, container, host_release, process_release) in [
        ("host_matches", true, Some("baremetal"), Some("container")),
        ("host_mismatch", true, Some("container"), Some("baremetal")),
        ("native", false, Some("container"), Some("baremetal")),
        ("missing_host_release", true, None, Some("container")),
        ("native_missing_release", false, Some("container"), None),
        ("missing_host_root", true, None, Some("baremetal")),
    ] {
        let root = TempDir::new().unwrap();
        for dir in ["etc", "tmp", "usr", "lib", "lib64"] {
            fs::create_dir_all(root.path().join(dir)).unwrap();
        }
        if case != "missing_host_root" {
            fs::create_dir_all(root.path().join("host/etc")).unwrap();
        }
        fs::write(root.path().join("test-bin"), []).unwrap();
        if let Some(variant) = process_release {
            fs::write(
                root.path().join("etc/os-release"),
                format!("ID=azurelinux\nVARIANT_ID={variant}\n"),
            )
            .unwrap();
        }
        if let Some(variant) = host_release {
            fs::write(
                root.path().join("host/etc/os-release"),
                format!("ID=azurelinux\nVARIANT_ID={variant}\n"),
            )
            .unwrap();
        }

        // A separate user and mount namespace prevents any writes to the real /host or /etc.
        let mut command = Command::new("unshare");
        command.args([
            "--user",
            "--map-root-user",
            "--mount",
            "--fork",
            "sh",
            "-c",
            "mount --bind /usr \"$1/usr\" && mount --bind /lib \"$1/lib\" && { if [ -d /lib64 ]; then mount --bind /lib64 \"$1/lib64\"; fi; } && mount --bind \"$2\" \"$1/test-bin\" && exec chroot \"$1\" /test-bin --exact update_os_release_tests::test_update_uses_the_host_release_in_a_container --nocapture",
            "sh",
        ]);
        command.arg(root.path()).arg(&exe).env(CHILD, case);
        if container {
            command.env("DOCKER_ENVIRONMENT", "1");
        } else {
            command.env_remove("DOCKER_ENVIRONMENT");
        }
        let output = command.output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        if !output.status.success() || !stdout.contains("test result: ok. 1 passed;") {
            failures.push(format!(
                "{case}:\n{}\n{}",
                stdout,
                String::from_utf8_lossy(&output.stderr)
            ));
        } else {
            println!("{case}: passed");
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// Execute the actual A/B update through its distro comparison without staging.
fn run_update_case(case: &str) {
    let release = if matches!(case, "missing_host_release" | "native_missing_release") {
        ""
    } else {
        "ID=azurelinux\nVARIANT_ID=baremetal\n"
    };
    let metadata = serde_json::json!({
        "version": "1.0",
        "osArch": std::env::consts::ARCH,
        "osRelease": release,
        "images": [],
    })
    .to_string();
    let file = fs::File::create("/tmp/image.cosi").unwrap();
    let mut tar = tar::Builder::new(file);
    let mut header = tar::Header::new_gnu();
    header.set_size(metadata.len() as u64);
    header.set_cksum();
    tar.append_data(&mut header, "metadata.json", metadata.as_bytes())
        .unwrap();
    tar.finish().unwrap();

    let config = HostConfiguration {
        image: Some(ConfigOsImage {
            url: Url::parse("file:///tmp/image.cosi").unwrap(),
            sha384: ImageSha384::Ignored,
        }),
        storage: Storage {
            disks: vec![Disk {
                id: "disk".into(),
                device: "/dev/test-disk".into(),
                partitions: vec![
                    Partition::new("root", 1_073_741_824u64),
                    Partition {
                        partition_type: PartitionType::Esp,
                        ..Partition::new("esp", 268_435_456u64)
                    },
                ],
                ..Default::default()
            }],
            filesystems: vec![
                FileSystem {
                    device_id: Some("root".into()),
                    source: Default::default(),
                    mount_point: Some("/".parse::<MountPoint>().unwrap()),
                    is_esp: false,
                },
                FileSystem {
                    device_id: Some("esp".into()),
                    source: Default::default(),
                    mount_point: Some("/boot".parse::<MountPoint>().unwrap()),
                    is_esp: true,
                },
            ],
            ..Default::default()
        },
        ..Default::default()
    };
    let mut datastore = DataStore::open_or_create(Path::new("/tmp/temporary.sqlite")).unwrap();
    datastore
        .persist(Path::new("/tmp/persistent.sqlite"))
        .unwrap();
    let mut trident = Trident {
        host_config: Some(config),
        orchestrator: None,
        is_stream_image: false,
    };
    let result = trident.update(&mut datastore, Operation::Finalize.into());
    match case {
        "host_mismatch" => {
            let error = result.unwrap_err();
            assert_eq!(
                error.kind(),
                &ErrorKind::InvalidInput(InvalidInputError::MismatchedOsRelease)
            );
        }
        "missing_host_root" => {
            let error = result.unwrap_err();
            assert_eq!(
                error.kind(),
                &ErrorKind::Initialization(InitializationError::ContainerConfiguration {
                    inner: ContainerConfigurationError::HostRootMountCheck {
                        host_root_path: "/host".to_owned(),
                    },
                })
            );
        }
        _ => {
            let _ = result.unwrap();
        }
    }
}
