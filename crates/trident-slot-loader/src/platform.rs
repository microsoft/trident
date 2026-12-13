//! Initrd filesystem and process operations behind narrow test seams.
//!
//! Callers must exclude concurrent untrusted writers. These checks are not a mount namespace sandbox.

use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::Instant,
};

use anyhow::{ensure, Context, Error};
use libc::{self, O_NOFOLLOW, O_NONBLOCK};
use log::debug;

const SYSTEMD_DISSECT: &str = "/usr/bin/systemd-dissect";
const SYSTEMCTL: &str = "/usr/bin/systemctl";

/// Checks whether a path exists as a chain of real directories.
///
/// A missing component returns `Ok(false)`. Symlinks, non-directories, dangling
/// links, and metadata errors fail instead of being treated as absence.
pub(super) fn directory_exists(path: impl AsRef<Path>) -> Result<bool, Error> {
    let mut current = PathBuf::new();
    for component in path.as_ref().components() {
        current.push(component);
        match fs::symlink_metadata(&current) {
            Ok(metadata) => ensure!(
                metadata.is_dir(),
                "{} is not a real directory",
                current.display()
            ),
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
            Err(error) => {
                return Err(error).with_context(|| format!("inspecting {}", current.display()))
            }
        }
    }

    Ok(true)
}

/// Requires an existing path made only of real directories.
///
/// This is equivalent to [`directory_exists`] with absence promoted to an error.
pub(super) fn directory(path: impl AsRef<Path>) -> Result<(), Error> {
    let path = path.as_ref();
    ensure!(
        directory_exists(path)?,
        "missing directory {}",
        path.display()
    );

    Ok(())
}

/// Requires an existing regular file without following its final component.
///
/// Every ancestor must be a real directory. The final path may not be a
/// symlink, directory, FIFO, device, or socket.
pub(super) fn regular_file(path: impl AsRef<Path>) -> Result<(), Error> {
    let path = path.as_ref();
    directory(path.parent().context("file has no parent")?)?;

    ensure!(
        fs::symlink_metadata(path)
            .with_context(|| format!("inspecting {}", path.display()))?
            .is_file(),
        "{} is not a regular file",
        path.display()
    );

    Ok(())
}

/// Reads one bounded UTF-8 regular file without following its final component.
///
/// The descriptor is opened nonblocking and checked after opening, so a
/// substituted FIFO cannot block the reader. Inputs larger than `limit` or
/// containing invalid UTF-8 fail.
pub(super) fn read_bounded(path: impl AsRef<Path>, limit: u64) -> Result<String, Error> {
    let path = path.as_ref();
    directory(path.parent().context("input has no parent")?)?;

    let file = OpenOptions::new()
        .read(true)
        .custom_flags(O_NOFOLLOW | O_NONBLOCK)
        .open(path)
        .with_context(|| format!("opening {}", path.display()))?;

    ensure!(
        file.metadata()
            .with_context(|| format!("checking open input {}", path.display()))?
            .is_file(),
        "{} is not a regular file",
        path.display()
    );

    let mut data = String::new();
    file.take(limit + 1)
        .read_to_string(&mut data)
        .with_context(|| format!("reading {}", path.display()))?;

    ensure!(
        data.len() as u64 <= limit,
        "{} exceeds {limit} bytes",
        path.display()
    );

    Ok(data)
}

/// Creates missing directories without traversing symlinked ancestors.
///
/// Existing components must be real directories. Creation stops at the first
/// conflict and never replaces an existing entry.
pub(super) fn create_directory(path: impl AsRef<Path>) -> Result<(), Error> {
    let mut current = PathBuf::new();
    for component in path.as_ref().components() {
        current.push(component);
        match fs::symlink_metadata(&current) {
            Ok(metadata) => ensure!(
                metadata.is_dir(),
                "{} is not a real directory",
                current.display()
            ),
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                fs::create_dir(&current)
                    .with_context(|| format!("creating {}", current.display()))?;
            }
            Err(error) => {
                return Err(error).with_context(|| format!("inspecting {}", current.display()))
            }
        }
    }

    Ok(())
}

/// Removes one regular file owned by the caller.
///
/// Missing files or ancestors return `Ok(false)`. Symlinks, directories, and
/// special files fail and are never unlinked.
pub(super) fn remove_regular(path: impl AsRef<Path>) -> Result<bool, Error> {
    let path = path.as_ref();
    let parent = path.parent().context("file has no parent")?;
    if !directory_exists(parent)? {
        return Ok(false);
    }

    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            ensure!(
                metadata.is_file(),
                "refusing to remove non-regular file {}",
                path.display()
            );

            fs::remove_file(path).with_context(|| format!("removing {}", path.display()))?;
            Ok(true)
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error).with_context(|| format!("inspecting {}", path.display())),
    }
}

/// Persists prior directory-entry changes before activation succeeds.
///
/// The directory must already exist and be openable for synchronization.
pub(super) fn sync_directory(path: impl AsRef<Path>) -> Result<(), Error> {
    let path = path.as_ref();
    File::open(path)?
        .sync_all()
        .with_context(|| format!("synchronizing {}", path.display()))
}

/// Read-only DDI mount effects used by activation.
pub(super) trait ImageMounter {
    /// Failure may leave a partial mount; the caller must attempt cleanup before releasing its path.
    fn mount(&self, image: &Path, target: &Path) -> Result<(), Error>;
    /// Releases one attempted mount.
    fn unmount(&self, target: &Path) -> Result<(), Error>;
}

/// Reboot effect used only by marker-gated recovery.
pub(super) trait Rebooter {
    /// Requests a reset only; never modifies boot selection.
    fn reboot(&self) -> Result<(), Error>;
}

/// Real initrd mount and reboot effects.
pub(super) struct System;

impl ImageMounter for System {
    /// Mounts one DDI read-only without fsck or growth.
    fn mount(&self, image: &Path, target: &Path) -> Result<(), Error> {
        checked(
            Command::new(SYSTEMD_DISSECT)
                .args([
                    "--no-pager",
                    "--read-only",
                    "--fsck=no",
                    "--growfs=no",
                    "--mount",
                ])
                .arg(image)
                .arg(target),
        )
    }

    /// Unmounts one DDI through the same helper.
    fn unmount(&self, target: &Path) -> Result<(), Error> {
        checked(
            Command::new(SYSTEMD_DISSECT)
                .args(["--no-pager", "--umount"])
                .arg(target),
        )
    }
}

impl Rebooter for System {
    /// Asks systemd to start a nonblocking reboot.
    fn reboot(&self) -> Result<(), Error> {
        checked(Command::new(SYSTEMCTL).args(["--no-block", "reboot"]))
    }
}

/// Runs a helper with null stdin and streamed diagnostics.
fn checked(command: &mut Command) -> Result<(), Error> {
    let start = Instant::now();
    debug!("event=helper_start command={command:?}");

    let status = command
        .stdin(Stdio::null())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .status()
        .with_context(|| format!("executing {command:?}"))?;

    debug!(
        "event=helper_exit command={command:?} status={status} elapsed_ms={}",
        start.elapsed().as_millis()
    );

    ensure!(
        status.success(),
        "{command:?} returned {status}; helper diagnostics were written to stderr"
    );

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{ffi::CString, os::unix::fs as unix_fs};

    #[test]
    fn missing_directories_are_distinguished_from_symlinked_ancestors() {
        let root = tempfile::tempdir().unwrap();
        assert!(!directory_exists(root.path().join("absent")).unwrap());
        unix_fs::symlink("absent", root.path().join("alias")).unwrap();
        directory_exists(root.path().join("alias/nested")).unwrap_err();
        create_directory(root.path().join("alias/nested")).unwrap_err();
        assert!(!root.path().join("absent").exists());
    }

    #[test]
    fn reads_are_bounded_and_do_not_follow_symlinks_or_wait_on_fifos() {
        let root = tempfile::tempdir().unwrap();
        let file = root.path().join("input");
        fs::write(&file, "1234").unwrap();
        assert_eq!(read_bounded(&file, 4).unwrap(), "1234");
        read_bounded(&file, 3).unwrap_err();
        unix_fs::symlink(&file, root.path().join("alias")).unwrap();
        read_bounded(root.path().join("alias"), 4).unwrap_err();
        let fifo = CString::new(root.path().join("fifo").as_os_str().as_encoded_bytes()).unwrap();
        // SAFETY: the C string is valid for this call and mkfifo retains no pointer.
        assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);
        read_bounded(root.path().join("fifo"), 4).unwrap_err();
    }

    #[test]
    fn helper_start_and_exit_failures_have_command_context() {
        let error = checked(&mut Command::new("/usr/bin/false")).unwrap_err();
        assert!(format!("{error:#}").contains("/usr/bin/false"));
        let root = tempfile::tempdir().unwrap();
        let error = checked(&mut Command::new(root.path().join("missing-helper"))).unwrap_err();
        assert!(format!("{error:#}").contains("missing-helper"));
    }
}
