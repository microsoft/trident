use std::{
    path::{Path, PathBuf},
    thread,
    time::{Duration, Instant},
};

use crate::mdadm;

/// Stop the RAID array if it exists.
pub fn stop_if_exists(raid_path: impl AsRef<Path>) {
    if raid_path.as_ref().exists() {
        mdadm::stop(raid_path.as_ref()).unwrap();
    }
}

/// Wait for a newly created test array to finish its initial resync.
pub fn wait_for_sync(raid_path: impl AsRef<Path>) {
    let device = raid_path.as_ref().canonicalize().unwrap();
    let state_path = Path::new("/sys/class/block")
        .join(device.file_name().unwrap())
        .join("md/sync_action");
    let started = Instant::now();
    while std::fs::read_to_string(&state_path).unwrap().trim() != "idle" {
        assert!(
            started.elapsed() < Duration::from_secs(120),
            "RAID array {} did not finish its initial resync",
            device.display()
        );
        thread::sleep(Duration::from_millis(100));
    }
}

/// Verify that the RAID array was created on the specified devices.
pub fn verify_raid_creation(raid_path: impl AsRef<Path>, devices: Vec<PathBuf>) {
    let raid_devices = mdadm::detail(raid_path.as_ref()).unwrap();
    // Check if the RAID array was created on the specified devices
    assert_eq!(raid_devices.devices.len(), devices.len());
    for (i, device) in devices.iter().enumerate() {
        assert_eq!(&raid_devices.devices[i], device);
    }
}
