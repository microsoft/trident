use std::{
    fs::{self, File, OpenOptions, Permissions},
    io::{ErrorKind, Read, Write},
    os::{
        fd::AsFd,
        linux::fs::MetadataExt,
        unix::fs::{MetadataExt as UnixMetadataExt, OpenOptionsExt, PermissionsExt},
    },
    path::{self, Path, PathBuf},
};

use anyhow::{anyhow, bail, ensure, Context, Error};
use nix::unistd::{self, Gid, Uid};
use tempfile::NamedTempFile;
use walkdir::WalkDir;

/// Creates a file and all parent directories if they don't exist
pub fn create_file<S>(path: S) -> Result<File, Error>
where
    S: AsRef<Path>,
{
    if let Some(parent) = path.as_ref().parent() {
        create_dirs(parent)?;
    }

    File::create(path.as_ref()).context(format!(
        "Could not create file: {}",
        path.as_ref().display()
    ))
}

/// Opens a truncated file for writing, creating missing parent directories.
///
/// New files are created with no permissions beyond `mode`, and the final mode
/// is normalized to exactly `mode` for both new and existing files. Existing
/// contents are preserved if that permission update fails.
pub fn create_file_mode<S>(path: S, mode: u32) -> Result<File, Error>
where
    S: AsRef<Path>,
{
    let file = open_file_mode(path.as_ref(), mode)?;
    file.set_permissions(Permissions::from_mode(mode))
        .context(format!(
            "Could not set permissions {:#o} for file {}",
            mode,
            path.as_ref().display()
        ))?;
    // Truncating during open would destroy existing contents before permissions are normalized.
    file.set_len(0).context(format!(
        "Could not truncate file: {}",
        path.as_ref().display()
    ))?;
    Ok(file)
}

/// Opens a file for writing, creating missing parent directories.
///
/// For a new file, `mode` is applied at creation and may be made more
/// restrictive by the process umask. Existing files are not truncated.
fn open_file_mode(path: impl AsRef<Path>, mode: u32) -> Result<File, Error> {
    let path = path.as_ref();
    if let Some(parent) = path.parent() {
        create_dirs(parent)?;
    }

    OpenOptions::new()
        .write(true)
        .create(true)
        .mode(mode)
        .open(path)
        .with_context(|| format!("Could not create file: {}", path.display()))
}

/// Creates all directories in a path if they don't exist
pub fn create_dirs<S>(path: S) -> Result<(), Error>
where
    S: AsRef<Path>,
{
    fs::create_dir_all(path.as_ref()).context(format!(
        "Could not create path: {}",
        path.as_ref().display()
    ))
}

/// Creates a file with a random name in the specified location
/// It creates all parent directories if they don't exist
pub fn create_random_file<S>(location: S) -> Result<(File, PathBuf), Error>
where
    S: AsRef<Path>,
{
    create_dirs(location.as_ref())?;
    tempfile::NamedTempFile::new_in(location)
        .context("Failed to create temporary file")?
        .keep()
        .context("Failed to persist file")
}

/// Reads the content of a file and trims it
pub fn read_file_trim<S>(file_path: &S) -> Result<String, Error>
where
    S: AsRef<Path>,
{
    let content = fs::read_to_string(file_path.as_ref()).context(format!(
        "Could not read file contents: {:?}",
        file_path.as_ref()
    ))?;
    Ok(content.trim().to_string())
}

/// Prepends to a file
pub fn prepend_file<S>(path: S, must_exist: bool, new_contents: &[u8]) -> Result<(), Error>
where
    S: AsRef<Path>,
{
    let mut mode = 0o600;
    let mut content = new_contents.to_owned();
    if path.as_ref().exists() {
        if !path.as_ref().is_file() {
            bail!("Path exists but is not a file: {}", path.as_ref().display());
        }

        mode = fs::metadata(path.as_ref())
            .context(format!(
                "Could not get metadata for {}",
                path.as_ref().display()
            ))?
            .permissions()
            .mode();

        File::open(path.as_ref())
            .context(format!("Could not open file: {}", path.as_ref().display()))?
            .read_to_end(&mut content)
            .context(format!(
                "Failed to read existing contents of {}",
                path.as_ref().display(),
            ))?;
    } else if must_exist {
        bail!("Path does not exist: {}", path.as_ref().display());
    }

    let mut file = create_file_mode(path.as_ref(), mode).context(format!(
        "Could not create file: {}",
        path.as_ref().display()
    ))?;

    file.write_all(&content).context(format!(
        "Could not write to file: {}",
        path.as_ref().display()
    ))?;

    Ok(())
}

/// Writes `contents` to a file, creating missing parent directories.
///
/// Existing files are truncated and the final file mode is set to `mode`.
pub fn write_file<S>(path: S, mode: u32, contents: &[u8]) -> Result<(), Error>
where
    S: AsRef<Path>,
{
    let mut file = create_file_mode(path.as_ref(), mode).context(format!(
        "Could not create file: {}",
        path.as_ref().display()
    ))?;

    file.write_all(contents).context(format!(
        "Could not write to file: {}",
        path.as_ref().display()
    ))?;

    Ok(())
}

pub fn get_owner_uid<S>(path: S) -> Result<u32, Error>
where
    S: AsRef<Path>,
{
    Ok(path
        .as_ref()
        .metadata()
        .context(format!(
            "Failed to get metadata for {}",
            path.as_ref().display()
        ))?
        .st_uid())
}

pub fn get_owner_gid<S>(path: S) -> Result<u32, Error>
where
    S: AsRef<Path>,
{
    Ok(path
        .as_ref()
        .metadata()
        .context(format!(
            "Failed to get metadata for {}",
            path.as_ref().display()
        ))?
        .st_gid())
}

pub fn clean_directory<S>(path: S) -> Result<(), Error>
where
    S: AsRef<Path>,
{
    let path = path.as_ref();
    if !path.exists() {
        return Ok(());
    }

    if !path.is_dir() {
        bail!("Path exists but is not a directory: {}", path.display());
    }

    fs::read_dir(path)
        .context(format!(
            "Failed to read contents of directory {}",
            path.display()
        ))?
        .try_for_each(|entry| {
            let path = entry.context("Failed to read entry")?.path();
            if path.is_dir() {
                fs::remove_dir_all(&path)
                    .with_context(|| format!("Failed to remove directory: {}", path.display()))
            } else {
                fs::remove_file(&path)
                    .with_context(|| format!("Failed to remove file: {}", path.display()))
            }
        })
}

/// Canonicalizes the longest existing prefix, then appends any missing components.
///
/// Resolves symlinks in the existing prefix without requiring the full path to
/// exist. Errors other than "not found" are propagated.
fn canonicalize_allow_missing(path: &Path) -> Result<PathBuf, Error> {
    match fs::canonicalize(path) {
        Ok(path) => Ok(path),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(canonicalize_allow_missing(
            path.parent().context("Missing path parent")?,
        )?
        .join(path.file_name().context("Missing path name")?)),
        Err(error) => Err(error.into()),
    }
}

/// Rejects equal paths or either path containing the other.
/// Resolves existing ancestors, including links, even when a suffix does not exist yet.
pub fn ensure_disjoint_paths(from: impl AsRef<Path>, to: impl AsRef<Path>) -> Result<(), Error> {
    let from = canonicalize_allow_missing(&path::absolute(from)?)?;
    let to = canonicalize_allow_missing(&path::absolute(to)?)?;
    ensure!(
        !from.starts_with(&to) && !to.starts_with(&from),
        "Source and destination paths overlap"
    );
    Ok(())
}

/// Copies a regular file or directory tree, preserving empty directories.
///
/// Rejects overlapping paths, source links and special files. Callers must ensure
/// that the destination tree and its ancestors contain no symlinks, and that no
/// destination file is a hard link to a source file. These conditions are not
/// checked: destination symlinks are followed, and hard-linked aliases can truncate
/// source files. Extra destination entries are retained; errors can leave a partial
/// copy, so callers needing preflight validation must perform it separately.
pub fn copy_recursively(from: impl AsRef<Path>, to: impl AsRef<Path>) -> Result<(), Error> {
    let from = from.as_ref();
    let to = to.as_ref();
    ensure_disjoint_paths(from, to)?;
    for entry in WalkDir::new(from)
        .follow_links(false)
        .follow_root_links(false)
    {
        let entry = entry?;
        let destination = if entry.depth() == 0 {
            to.to_path_buf()
        } else {
            to.join(entry.path().strip_prefix(from)?)
        };
        if entry.file_type().is_dir() {
            fs::create_dir_all(&destination).with_context(|| {
                format!(
                    "Failed to create destination directory: {}",
                    destination.display()
                )
            })?;
        } else {
            ensure!(
                entry.file_type().is_file(),
                "Not a regular file: {}",
                entry.path().display()
            );
            fs::copy(entry.path(), &destination).with_context(|| {
                format!(
                    "Failed to copy '{}' to '{}'",
                    entry.path().display(),
                    destination.display()
                )
            })?;
        }
    }
    Ok(())
}

/// Removes a file, link or directory tree without following a root link.
/// Missing entries are ignored.
pub fn remove_recursively_if_exists(path: impl AsRef<Path>) -> Result<(), Error> {
    let path = path.as_ref();
    match fs::symlink_metadata(path) {
        Ok(metadata) if metadata.is_dir() => fs::remove_dir_all(path)?,
        Ok(_) => fs::remove_file(path)?,
        Err(error) if error.kind() == ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    Ok(())
}

/// Read the current process umask from `/proc/self/status` (thread-safe).
fn read_umask() -> Result<u32, Error> {
    let status =
        fs::read_to_string("/proc/self/status").context("Failed to read /proc/self/status")?;
    for line in status.lines() {
        if let Some(val) = line.strip_prefix("Umask:") {
            return u32::from_str_radix(val.trim(), 8)
                .context("Failed to parse umask from /proc/self/status");
        }
    }
    bail!("Umask field not found in /proc/self/status")
}

/// Atomically replace `path` with `content`.
///
/// Writes to a temp file in the same directory, fsyncs, preserves ownership,
/// permissions, and extended attributes from the original file (if it
/// exists), then renames. This guarantees that readers never see a partial
/// write.
pub fn atomic_write_file(path: &Path, content: &str) -> Result<(), Error> {
    atomic_write_file_inner(path, content, None)
}

/// Like [`atomic_write_file`], but applies `permissions` to the replacement.
pub fn atomic_write_file_with_permissions(
    path: &Path,
    content: &str,
    permissions: Permissions,
) -> Result<(), Error> {
    atomic_write_file_inner(path, content, Some(permissions))
}

fn atomic_write_file_inner(
    path: &Path,
    content: &str,
    permissions: Option<Permissions>,
) -> Result<(), Error> {
    let parent = path.parent().context("Cannot determine parent directory")?;

    let mut tmp = NamedTempFile::new_in(parent)
        .with_context(|| format!("Failed to create temp file in '{}'", parent.display()))?;

    tmp.write_all(content.as_bytes())
        .with_context(|| format!("Failed to write temp file for '{}'", path.display()))?;

    tmp.flush()
        .with_context(|| format!("Failed to flush temp file for '{}'", path.display()))?;

    // Preserve ownership and metadata from the original file, or apply
    // 0666 & !umask for new files to match fs::write / open(O_CREAT) behavior.
    let final_permissions = match fs::metadata(path) {
        Ok(metadata) => {
            unistd::fchown(
                tmp.as_file().as_fd(),
                Some(Uid::from_raw(metadata.uid())),
                Some(Gid::from_raw(metadata.gid())),
            )
            .with_context(|| {
                format!(
                    "Failed to set ownership on temp file for '{}'",
                    path.display()
                )
            })?;

            for name in xattr::list(path).with_context(|| {
                format!(
                    "Failed to list extended attributes for '{}'",
                    path.display()
                )
            })? {
                if let Some(value) = xattr::get(path, &name).with_context(|| {
                    format!(
                        "Failed to read extended attribute '{}' for '{}'",
                        name.to_string_lossy(),
                        path.display()
                    )
                })? {
                    xattr::set(tmp.path(), &name, &value).with_context(|| {
                        format!(
                            "Failed to set extended attribute '{}' on temp file for '{}'",
                            name.to_string_lossy(),
                            path.display()
                        )
                    })?;
                }
            }

            permissions.unwrap_or_else(|| metadata.permissions())
        }
        Err(e) if e.kind() == ErrorKind::NotFound => {
            // New file: apply 0666 masked by the process umask, matching
            // fs::write / open(O_CREAT, 0666) behavior. Read umask from
            // /proc/self/status to avoid the thread-unsafe umask(2) dance.
            permissions.unwrap_or(Permissions::from_mode(0o666 & !read_umask()?))
        }
        Err(e) => {
            return Err(
                Error::new(e).context(format!("Failed to read metadata for '{}'", path.display()))
            );
        }
    };

    // Restoring a POSIX ACL can change group-class mode bits to its mask.
    fs::set_permissions(tmp.path(), final_permissions).with_context(|| {
        format!(
            "Failed to set permissions on temp file for '{}'",
            path.display()
        )
    })?;

    // Persist the final content and metadata state before the rename.
    tmp.as_file()
        .sync_all()
        .with_context(|| format!("Failed to fsync temp file for '{}'", path.display()))?;

    tmp.persist(path)
        .map_err(|e| anyhow!("Atomic rename failed for '{}': {}", path.display(), e.error))?;

    // Best-effort sync of the parent directory so the rename (directory entry
    // update) is durable across power loss. If this fails the file content is
    // still correct — only the rename durability guarantee is weakened.
    if let Some(parent) = path.parent() {
        if let Ok(dir) = File::open(parent) {
            let _ = dir.sync_all();
        }
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::os::unix::fs as unix_fs;

    use nix::sys::stat::Mode;
    use tempfile::tempdir;

    #[test]
    fn test_open_file_mode_restricts_permissions_at_creation() {
        let temp = tempdir().unwrap();
        let path = temp.path().join("nested/config");

        let file = open_file_mode(&path, 0o600).unwrap();
        let mode = file.metadata().unwrap().permissions().mode() & 0o777;

        assert_eq!(
            mode & 0o077,
            0,
            "Unexpected group or other access: {mode:04o}"
        );
    }

    #[test]
    fn test_write_file_creates_parents_sets_mode_and_truncates() {
        let temp = tempdir().unwrap();
        let path = temp.path().join("nested/config");

        write_file(&path, 0o640, b"original contents").unwrap();
        assert_eq!(fs::read(&path).unwrap(), b"original contents");
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o640
        );

        write_file(&path, 0o600, b"new").unwrap();
        assert_eq!(fs::read(&path).unwrap(), b"new");
        assert_eq!(
            fs::metadata(path).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }

    #[test]
    fn test_copy_recursively_preserves_empty_directories_and_root_files() {
        let temp = tempdir().unwrap();
        let source = temp.path().join("source");
        let destination = temp.path().join("destination");
        fs::create_dir_all(source.join("nested/empty")).unwrap();
        fs::write(source.join("nested/payload.new"), b"payload").unwrap();
        fs::create_dir_all(&destination).unwrap();
        fs::write(destination.join("retained"), b"retained").unwrap();
        copy_recursively(&source, &destination).unwrap();
        assert!(destination.join("nested/empty").is_dir());
        assert_eq!(
            fs::read(destination.join("nested/payload.new")).unwrap(),
            b"payload"
        );
        assert_eq!(fs::read(destination.join("retained")).unwrap(), b"retained");
        let file = temp.path().join("file");
        copy_recursively(source.join("nested/payload.new"), &file).unwrap();
        assert_eq!(fs::read(&file).unwrap(), b"payload");
        copy_recursively(&source, source.join("child")).unwrap_err();
        assert!(!source.join("child").exists());
    }

    #[test]
    fn test_copy_recursively_reports_failed_file_paths() {
        let temp = tempdir().unwrap();
        let source = temp.path().join("source");
        let destination = temp.path().join("destination");
        fs::create_dir(&source).unwrap();
        fs::create_dir_all(destination.join("payload")).unwrap();
        fs::write(source.join("payload"), b"payload").unwrap();

        let error = copy_recursively(&source, &destination).unwrap_err();
        let message = error.to_string();
        assert!(message.contains(source.join("payload").to_str().unwrap()));
        assert!(message.contains(destination.join("payload").to_str().unwrap()));
        assert_eq!(fs::read(source.join("payload")).unwrap(), b"payload");
        assert!(destination.join("payload").is_dir());
    }

    #[test]
    fn test_copy_recursively_rejects_source_links_and_special_files() {
        let temp = tempdir().unwrap();
        let outside = temp.path().join("outside");
        fs::create_dir(&outside).unwrap();
        fs::write(outside.join("payload"), b"outside").unwrap();
        let file_link = temp.path().join("file-link");
        let directory_link = temp.path().join("directory-link");
        let fifo = temp.path().join("fifo");
        unix_fs::symlink(outside.join("payload"), &file_link).unwrap();
        unix_fs::symlink(&outside, &directory_link).unwrap();
        unistd::mkfifo(&fifo, Mode::S_IRUSR).unwrap();
        for source in [&file_link, &directory_link, &fifo] {
            let destination = temp.path().join("destination");
            copy_recursively(source, &destination).unwrap_err();
            assert!(!destination.exists());
        }
        assert_eq!(fs::read(outside.join("payload")).unwrap(), b"outside");
    }

    #[test]
    fn test_ensure_disjoint_paths_resolves_existing_ancestors() {
        let temp = tempdir().unwrap();
        let source = temp.path().join("source");
        let alias = temp.path().join("alias");
        fs::create_dir(&source).unwrap();
        unix_fs::symlink(&source, &alias).unwrap();
        ensure_disjoint_paths(&source, &alias).unwrap_err();
        ensure_disjoint_paths(&source, alias.join("missing/child")).unwrap_err();
        ensure_disjoint_paths(alias.join("missing/child"), &source).unwrap_err();
        ensure_disjoint_paths(&source, temp.path().join("other/missing")).unwrap();
    }

    #[test]
    fn test_remove_recursively_if_exists_preserves_link_targets() {
        let temp = tempdir().unwrap();
        let outside = temp.path().join("outside");
        fs::create_dir(&outside).unwrap();
        fs::write(outside.join("payload"), b"outside").unwrap();
        let link = temp.path().join("link");
        unix_fs::symlink(&outside, &link).unwrap();
        remove_recursively_if_exists(&link).unwrap();
        remove_recursively_if_exists(&link).unwrap();
        assert!(!link.exists());
        assert_eq!(fs::read(outside.join("payload")).unwrap(), b"outside");
        let entry = temp.path().join("entry");
        fs::create_dir_all(entry.join("nested")).unwrap();
        fs::write(entry.join("nested/payload"), b"payload").unwrap();
        remove_recursively_if_exists(&entry).unwrap();
        fs::write(&entry, b"file").unwrap();
        remove_recursively_if_exists(&entry).unwrap();
        assert!(!entry.exists());
    }

    #[test]
    fn test_create_file() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("some/path").join("test.txt");
        create_file(&path).unwrap();
        assert!(path.exists());
        assert!(path.is_file());
    }

    #[test]
    fn test_create_file_mode() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.txt");
        let file = create_file_mode(&path, 0o600).unwrap();
        assert!(path.exists());
        assert!(path.is_file());
        // Bitwise AND to ignore the file type
        assert_eq!(file.metadata().unwrap().permissions().mode() & 0o777, 0o600);
    }

    #[test]
    fn test_create_dirs() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test").join("test2");
        create_dirs(&path).unwrap();
        assert!(path.exists());
    }

    #[test]
    fn test_prepend_file() {
        let dir = tempdir().unwrap();
        let (mut file, path) = create_random_file(&dir).unwrap();

        let heading = "hello world\n";
        let contents = indoc::indoc! {r#"
            line 1
            line 2
            line 3
        "#};
        let expected = format!("{heading}{contents}");

        file.write_all(contents.as_bytes()).unwrap();
        file.flush().unwrap();
        // Close file
        drop(file);

        // Check that the contents are correct
        assert_eq!(fs::read(&path).unwrap(), contents.as_bytes());
        // Prepend the heading
        prepend_file(&path, false, heading.as_bytes()).unwrap();
        // Check that the new contents are correct
        assert_eq!(fs::read(&path).unwrap(), expected.as_bytes());

        // Assert that file is created when requested
        let nonexistent_path = dir.path().join("nonexistent");
        assert!(!nonexistent_path.exists());
        prepend_file(&nonexistent_path, false, heading.as_bytes()).unwrap();
        assert!(nonexistent_path.exists());

        // Assert error when file does not exist and must_exist=true
        let nonexistent_path = dir.path().join("nonexistent2");
        assert!(!nonexistent_path.exists());
        assert!(prepend_file(&nonexistent_path, true, heading.as_bytes()).is_err());
    }

    #[test]
    fn test_read_file_trim() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.txt");
        let contents = indoc::indoc! {r#"

                 line 1    


        "#};
        fs::write(&path, contents).unwrap();
        assert_eq!(read_file_trim(&path).unwrap(), "line 1");
    }

    #[test]
    fn test_get_owner_uid() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.txt");
        // Create a file, the owner should be the same as the current process
        let _ = create_file(&path).unwrap();

        // Yeah, this is silly, but it's the only way to get the current
        // process' UID without using an external crate
        assert_eq!(
            get_owner_uid(path).unwrap(),
            get_owner_uid("/proc/self").unwrap()
        );
    }

    #[test]
    fn test_get_owner_gid() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.txt");
        // Create a file, the owner should be the same as the current process
        let _ = create_file(&path).unwrap();

        // Yeah, this is silly, but it's the only way to get the current
        // process' GID without using an external crate
        assert_eq!(
            get_owner_gid(&path).unwrap(),
            get_owner_gid("/proc/self").unwrap()
        );
    }

    #[test]
    fn test_clean_directory() {
        let test_dir = tempdir().unwrap();

        // Create a bunch of files in the tempdir
        let files = (0..10)
            .map(|i| test_dir.path().join(format!("test_file_{i}")))
            .collect::<Vec<PathBuf>>();
        files.iter().for_each(|file| {
            create_file(file).unwrap();
        });

        // Create a bunch of directories in the tempdir
        let dirs = (0..10)
            .map(|i| test_dir.path().join(format!("test_dir_{i}")))
            .collect::<Vec<PathBuf>>();
        dirs.iter().for_each(|dir| {
            create_dirs(dir).unwrap();
            create_file(dir.join("test_file")).unwrap();
        });

        clean_directory(&test_dir).unwrap();

        // Assert that the directory still exists
        assert!(test_dir.path().exists(), "Directory should still exist");

        // Assert that all files and directories are gone
        files.iter().for_each(|file| {
            assert!(!file.exists(), "File should not exist: {}", file.display());
        });

        dirs.iter().for_each(|dir| {
            assert!(
                !dir.exists(),
                "Directory should not exist: {}",
                dir.display()
            );
        });
    }

    #[test]
    fn test_atomic_write_creates_new_file() {
        let tmp = tempdir().unwrap();
        let path = tmp.path().join("new_file.conf");

        atomic_write_file(&path, "hello\n").unwrap();

        assert_eq!(fs::read_to_string(&path).unwrap(), "hello\n");
    }

    #[test]
    fn test_atomic_write_new_file_respects_umask() {
        let tmp = tempdir().unwrap();
        let path = tmp.path().join("new_default.conf");

        let expected = 0o666 & !read_umask().unwrap();

        atomic_write_file(&path, "hello\n").unwrap();

        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(
            mode, expected,
            "New file should get 0666 & !umask ({expected:04o}), got {mode:04o}"
        );
    }

    #[test]
    fn test_atomic_write_replaces_existing_file() {
        let tmp = tempdir().unwrap();
        let path = tmp.path().join("existing.conf");
        fs::write(&path, "old content\n").unwrap();

        atomic_write_file(&path, "new content\n").unwrap();

        assert_eq!(fs::read_to_string(&path).unwrap(), "new content\n");
    }

    #[test]
    fn test_atomic_write_preserves_permissions() {
        let tmp = tempdir().unwrap();
        let path = tmp.path().join("perms.conf");
        fs::write(&path, "original\n").unwrap();
        fs::set_permissions(&path, Permissions::from_mode(0o640)).unwrap();

        atomic_write_file(&path, "updated\n").unwrap();

        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o640, "Expected mode 0640, got {mode:04o}");
    }

    #[test]
    fn test_atomic_write_applies_explicit_permissions() {
        let tmp = tempdir().unwrap();
        let path = tmp.path().join("explicit-perms.conf");
        fs::write(&path, "original\n").unwrap();
        fs::set_permissions(&path, Permissions::from_mode(0o600)).unwrap();

        atomic_write_file_with_permissions(&path, "updated\n", Permissions::from_mode(0o444))
            .unwrap();

        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o444, "Expected mode 0444, got {mode:04o}");
    }

    #[test]
    fn test_atomic_write_preserves_extended_attributes() {
        let tmp = tempdir().unwrap();
        let path = tmp.path().join("xattrs.conf");
        fs::write(&path, "original\n").unwrap();
        xattr::set(&path, "user.trident-test", b"preserved").unwrap();

        atomic_write_file(&path, "updated\n").unwrap();

        assert_eq!(
            xattr::get(&path, "user.trident-test").unwrap().unwrap(),
            b"preserved"
        );
    }

    #[test]
    fn test_atomic_write_explicit_permissions_override_acl_mask() {
        fn acl_entry(tag: u16, permissions: u16, id: u32) -> [u8; 8] {
            let mut entry = [0; 8];
            entry[0..2].copy_from_slice(&tag.to_le_bytes());
            entry[2..4].copy_from_slice(&permissions.to_le_bytes());
            entry[4..8].copy_from_slice(&id.to_le_bytes());
            entry
        }

        let tmp = tempdir().unwrap();
        let path = tmp.path().join("acl.conf");
        fs::write(&path, "original\n").unwrap();
        fs::set_permissions(&path, Permissions::from_mode(0o640)).unwrap();

        let mut acl = 2u32.to_le_bytes().to_vec();
        acl.extend(acl_entry(0x01, 0o6, u32::MAX));
        acl.extend(acl_entry(0x02, 0o4, 12345));
        acl.extend(acl_entry(0x04, 0o4, u32::MAX));
        acl.extend(acl_entry(0x10, 0o7, u32::MAX));
        acl.extend(acl_entry(0x20, 0o0, u32::MAX));
        xattr::set(&path, "system.posix_acl_access", &acl).unwrap();

        atomic_write_file_with_permissions(&path, "updated\n", Permissions::from_mode(0o640))
            .unwrap();

        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o640, "Expected mode 0640, got {mode:04o}");
        assert!(xattr::get(&path, "system.posix_acl_access")
            .unwrap()
            .is_some());
    }

    #[test]
    fn test_atomic_write_empty_content() {
        let tmp = tempdir().unwrap();
        let path = tmp.path().join("empty.conf");

        atomic_write_file(&path, "").unwrap();

        assert_eq!(fs::read_to_string(&path).unwrap(), "");
    }
}
