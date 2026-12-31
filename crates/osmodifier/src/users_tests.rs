// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

use super::*;

use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::{Command, ExitStatus, Stdio},
    thread,
    time::{Duration, Instant},
};

use tempfile::TempDir;

#[derive(Debug, PartialEq, Eq)]
struct SnapshotEntry {
    path: PathBuf,
    dev: u64,
    ino: u64,
    mode: u32,
    uid: u32,
    gid: u32,
    nlink: u64,
    contents: Option<Vec<u8>>,
    link_target: Option<PathBuf>,
}

fn current_account() -> (String, u32, u32) {
    let account = nix::unistd::User::from_uid(nix::unistd::getuid())
        .expect("current account lookup should succeed")
        .expect("the current uid should have an account");
    (account.name, account.uid.as_raw(), account.gid.as_raw())
}

fn context_with_home(
    root: &Path,
    username: &str,
    uid: u32,
    gid: u32,
    home: &str,
) -> OsModifierContext {
    fs::create_dir_all(root.join("etc")).unwrap();
    fs::write(
        root.join("etc/passwd"),
        format!("{username}:x:{uid}:{gid}:Test User:{home}:/bin/sh\n"),
    )
    .unwrap();
    OsModifierContext {
        root: root.to_path_buf(),
    }
}

fn temp_context(temp: &TempDir, home: &str) -> (OsModifierContext, String, u32, u32) {
    let (username, uid, gid) = current_account();
    let ctx = context_with_home(temp.path(), &username, uid, gid, home);
    (ctx, username, uid, gid)
}

fn metadata_identity(path: &Path) -> (u64, u64, u32, u32, u32, u64) {
    let metadata = fs::symlink_metadata(path).unwrap();
    (
        metadata.dev(),
        metadata.ino(),
        metadata.mode(),
        metadata.uid(),
        metadata.gid(),
        metadata.nlink(),
    )
}

fn snapshot_tree(root: &Path) -> Vec<SnapshotEntry> {
    fn visit(path: &Path, entries: &mut Vec<SnapshotEntry>) {
        let metadata = fs::symlink_metadata(path).unwrap();
        let file_type = metadata.file_type();
        let contents = file_type.is_file().then(|| fs::read(path).unwrap());
        let link_target = file_type.is_symlink().then(|| fs::read_link(path).unwrap());
        entries.push(SnapshotEntry {
            path: path.to_path_buf(),
            dev: metadata.dev(),
            ino: metadata.ino(),
            mode: metadata.mode(),
            uid: metadata.uid(),
            gid: metadata.gid(),
            nlink: metadata.nlink(),
            contents,
            link_target,
        });
        if file_type.is_dir() {
            let mut children: Vec<_> = fs::read_dir(path)
                .unwrap()
                .map(|entry| entry.unwrap().path())
                .collect();
            children.sort();
            for child in children {
                visit(&child, entries);
            }
        }
    }

    let mut entries = Vec::new();
    visit(root, &mut entries);
    entries
}

fn assert_no_temporary_entries(ssh_dir: &Path) {
    let entries: Vec<_> = fs::read_dir(ssh_dir)
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(
        entries,
        vec![std::ffi::OsString::from("authorized_keys")],
        "only authorized_keys should remain in .ssh"
    );
}

fn run_fifo_child(
    root: &Path,
    username: &str,
    include_existing: bool,
    marker: &Path,
) -> Option<ExitStatus> {
    let mut child = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "users::users_tests::test_fifo_authorized_keys_rejected_without_blocking",
        ])
        .env("OSMODIFIER_FIFO_CHILD", "1")
        .env("OSMODIFIER_FIFO_ROOT", root)
        .env("OSMODIFIER_FIFO_USER", username)
        .env("OSMODIFIER_FIFO_MARKER", marker)
        .env(
            "OSMODIFIER_FIFO_INCLUDE_EXISTING",
            include_existing.to_string(),
        )
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            return Some(status);
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            return child.wait().ok();
        }
        thread::sleep(Duration::from_millis(10));
    }
}

#[test]
fn test_context_pinned_home_and_ssh_layout() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path().join("root");
    fs::create_dir_all(&root).unwrap();
    let outside_home = temp.path().join("outside-home");
    fs::create_dir_all(&outside_home).unwrap();
    fs::write(
        outside_home.join("neighbor.txt"),
        "leave this file unchanged",
    )
    .unwrap();

    let (username, uid, gid) = current_account();
    let escaping_ctx = context_with_home(&root, &username, uid, gid, "/../outside-home");
    let before = snapshot_tree(temp.path());
    let result = write_ssh_keys(&escaping_ctx, &username, &["key-outside".into()], false);
    assert!(
        result.is_err(),
        "home resolution must stay within the context root"
    );
    assert_eq!(snapshot_tree(temp.path()), before);
    assert_eq!(
        fs::read_to_string(outside_home.join("neighbor.txt")).unwrap(),
        "leave this file unchanged"
    );
    assert!(
        !outside_home.join(".ssh").exists(),
        "a rejected home must not gain a .ssh directory"
    );

    let nested_home = "/mnt/homes/test-user";
    let ctx = context_with_home(&root, &username, uid, gid, nested_home);
    let home = ctx.path(nested_home);
    fs::create_dir_all(&home).unwrap();
    write_ssh_keys(&ctx, &username, &["nested-key".into()], false).unwrap();
    assert_eq!(
        fs::read_to_string(home.join(".ssh/authorized_keys")).unwrap(),
        "nested-key\n"
    );
    let ssh_metadata = fs::metadata(home.join(".ssh")).unwrap();
    assert_eq!(ssh_metadata.mode() & 0o777, 0o700);
    assert_eq!(ssh_metadata.uid(), uid);
    assert_eq!(ssh_metadata.gid(), gid);
    assert_eq!(
        fs::read_to_string(outside_home.join("neighbor.txt")).unwrap(),
        "leave this file unchanged"
    );
}

#[test]
fn test_fifo_authorized_keys_rejected_without_blocking() {
    if std::env::var_os("OSMODIFIER_FIFO_CHILD").is_some() {
        let root = PathBuf::from(std::env::var_os("OSMODIFIER_FIFO_ROOT").unwrap());
        let username = std::env::var("OSMODIFIER_FIFO_USER").unwrap();
        let marker = PathBuf::from(std::env::var_os("OSMODIFIER_FIFO_MARKER").unwrap());
        fs::write(marker, "child started").unwrap();
        let include_existing = std::env::var("OSMODIFIER_FIFO_INCLUDE_EXISTING")
            .unwrap()
            .parse::<bool>()
            .unwrap();
        let ctx = OsModifierContext { root: root.clone() };
        let before = snapshot_tree(&root);
        let result = write_ssh_keys(&ctx, &username, &["new-key".into()], include_existing);
        assert!(result.is_err(), "FIFO authorized_keys should be rejected");
        assert_eq!(snapshot_tree(&root), before);
        return;
    }

    let temp = tempfile::tempdir().unwrap();
    let home_field = "/home/test-user";
    let (ctx, username, _, _) = temp_context(&temp, home_field);
    let ssh_dir = ctx.path(home_field).join(".ssh");
    fs::create_dir_all(&ssh_dir).unwrap();
    let fifo = ssh_dir.join("authorized_keys");
    nix::unistd::mkfifo(
        &fifo,
        nix::sys::stat::Mode::S_IRUSR | nix::sys::stat::Mode::S_IWUSR,
    )
    .unwrap();
    let before = snapshot_tree(temp.path());
    let preserve_marker = temp.path().join("preserve-child-started");
    let replace_marker = temp.path().join("replace-child-started");

    let preserve_status = run_fifo_child(&ctx.root, &username, true, &preserve_marker);
    let replace_status = run_fifo_child(&ctx.root, &username, false, &replace_marker);
    let preserve_started = preserve_marker.exists();
    let replace_started = replace_marker.exists();
    let _ = fs::remove_file(preserve_marker);
    let _ = fs::remove_file(replace_marker);

    assert!(preserve_started, "preserve-mode child test did not start");
    assert!(replace_started, "replace-mode child test did not start");
    assert!(
        preserve_status.is_some_and(|status| status.success()),
        "preserve-mode FIFO operation must reject and exit without blocking"
    );
    assert!(
        replace_status.is_some_and(|status| status.success()),
        "replace-mode FIFO operation must reject and exit without blocking"
    );
    assert_eq!(snapshot_tree(temp.path()), before);
}

#[test]
fn test_rejected_layouts_leave_entries_unchanged() {
    for layout in [
        "linked home",
        "dangling home",
        "non-directory home",
        "linked ssh directory",
        "dangling ssh directory",
        "non-directory ssh entry",
        "linked authorized_keys",
        "dangling authorized_keys",
        "directory authorized_keys",
        "multiply linked authorized_keys",
    ] {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("root");
        let (username, uid, gid) = current_account();
        let home_field = "/home/test-user";
        let ctx = context_with_home(&root, &username, uid, gid, home_field);
        let home = ctx.path(home_field);
        let neighbor = root.join("neighbor.txt");
        fs::write(&neighbor, "neighbor contents").unwrap();
        let neighbor_identity = metadata_identity(&neighbor);

        match layout {
            "linked home" => {
                let target_home = temp.path().join("target-home");
                fs::create_dir_all(&target_home).unwrap();
                fs::create_dir_all(home.parent().unwrap()).unwrap();
                std::os::unix::fs::symlink(&target_home, &home).unwrap();
                fs::write(target_home.join("neighbor.txt"), "linked-home neighbor").unwrap();
            }
            "dangling home" => {
                fs::create_dir_all(home.parent().unwrap()).unwrap();
                std::os::unix::fs::symlink(temp.path().join("missing-home"), &home).unwrap();
            }
            "non-directory home" => {
                fs::create_dir_all(home.parent().unwrap()).unwrap();
                fs::write(&home, "not a directory").unwrap();
            }
            "linked ssh directory" | "dangling ssh directory" => {
                fs::create_dir_all(&home).unwrap();
                let ssh = home.join(".ssh");
                if layout == "linked ssh directory" {
                    let target = temp.path().join("target-ssh");
                    fs::create_dir_all(&target).unwrap();
                    fs::write(target.join("authorized_keys"), "linked ssh contents").unwrap();
                    std::os::unix::fs::symlink(target, &ssh).unwrap();
                } else {
                    std::os::unix::fs::symlink(temp.path().join("missing-ssh"), &ssh).unwrap();
                }
            }
            "non-directory ssh entry" => {
                fs::create_dir_all(&home).unwrap();
                fs::write(home.join(".ssh"), "not a directory").unwrap();
            }
            "linked authorized_keys" | "dangling authorized_keys" => {
                let ssh = home.join(".ssh");
                fs::create_dir_all(&ssh).unwrap();
                if layout == "linked authorized_keys" {
                    let target = temp.path().join("target-keys");
                    fs::write(&target, "linked key contents").unwrap();
                    std::os::unix::fs::symlink(target, ssh.join("authorized_keys")).unwrap();
                } else {
                    std::os::unix::fs::symlink(
                        temp.path().join("missing-keys"),
                        ssh.join("authorized_keys"),
                    )
                    .unwrap();
                }
            }
            "directory authorized_keys" => {
                fs::create_dir_all(home.join(".ssh/authorized_keys")).unwrap();
            }
            "multiply linked authorized_keys" => {
                let ssh = home.join(".ssh");
                fs::create_dir_all(&ssh).unwrap();
                let target = temp.path().join("target-keys");
                fs::write(&target, "shared key contents").unwrap();
                fs::hard_link(target, ssh.join("authorized_keys")).unwrap();
            }
            _ => unreachable!(),
        }

        let before = snapshot_tree(temp.path());
        let target_before = if layout == "linked home" {
            Some(fs::read_to_string(temp.path().join("target-home/neighbor.txt")).unwrap())
        } else if layout == "linked ssh directory" {
            Some(fs::read_to_string(temp.path().join("target-ssh/authorized_keys")).unwrap())
        } else if layout == "linked authorized_keys" {
            Some(fs::read_to_string(temp.path().join("target-keys")).unwrap())
        } else if layout == "multiply linked authorized_keys" {
            Some(fs::read_to_string(temp.path().join("target-keys")).unwrap())
        } else {
            None
        };

        let result = write_ssh_keys(&ctx, &username, &["new-key".into()], true);
        assert!(result.is_err(), "{layout} should be rejected");
        assert_eq!(snapshot_tree(temp.path()), before, "{layout}");
        let replace_result = write_ssh_keys(&ctx, &username, &["new-key".into()], false);
        assert!(
            replace_result.is_err(),
            "{layout} should be rejected in replacement mode"
        );
        assert_eq!(
            snapshot_tree(temp.path()),
            before,
            "{layout} in replacement mode"
        );
        assert_eq!(
            fs::read(&neighbor).unwrap(),
            b"neighbor contents",
            "{layout}"
        );
        assert_eq!(metadata_identity(&neighbor), neighbor_identity, "{layout}");
        if let Some(before) = target_before {
            let target = match layout {
                "linked home" => temp.path().join("target-home/neighbor.txt"),
                "linked ssh directory" => temp.path().join("target-ssh/authorized_keys"),
                _ => temp.path().join("target-keys"),
            };
            assert_eq!(fs::read_to_string(target).unwrap(), before, "{layout}");
        }
    }
}

#[test]
fn test_existing_keys_preserved_exactly() {
    let temp = tempfile::tempdir().unwrap();
    let home_field = "/home/test-user";
    let (ctx, username, uid, gid) = temp_context(&temp, home_field);
    let ssh_dir = ctx.path(home_field).join(".ssh");
    fs::create_dir_all(&ssh_dir).unwrap();
    let auth_keys = ssh_dir.join("authorized_keys");
    fs::write(&auth_keys, "old-a\n\nold-b\n").unwrap();
    let original_inode = fs::metadata(&auth_keys).unwrap().ino();

    write_ssh_keys(
        &ctx,
        &username,
        &["old-a".into(), "new-key".into(), "new-key".into()],
        true,
    )
    .unwrap();

    assert_eq!(
        fs::read_to_string(&auth_keys).unwrap(),
        "old-a\nold-b\nold-a\nnew-key\nnew-key\n"
    );
    let metadata = fs::metadata(&auth_keys).unwrap();
    assert_ne!(
        metadata.ino(),
        original_inode,
        "replacement should install a new file entry"
    );
    assert_eq!(metadata.mode() & 0o777, 0o600);
    assert_eq!(metadata.uid(), uid);
    assert_eq!(metadata.gid(), gid);
    assert_no_temporary_entries(&ssh_dir);
}

#[test]
fn test_existing_keys_replaced() {
    let temp = tempfile::tempdir().unwrap();
    let home_field = "/home/test-user";
    let (ctx, username, uid, gid) = temp_context(&temp, home_field);
    let ssh_dir = ctx.path(home_field).join(".ssh");
    fs::create_dir_all(&ssh_dir).unwrap();
    fs::set_permissions(&ssh_dir, fs::Permissions::from_mode(0o755)).unwrap();
    let auth_keys = ssh_dir.join("authorized_keys");
    fs::write(&auth_keys, "old-key\n").unwrap();
    let original_inode = fs::metadata(&auth_keys).unwrap().ino();

    write_ssh_keys(
        &ctx,
        &username,
        &["replacement".into(), "replacement".into()],
        false,
    )
    .unwrap();

    assert_eq!(
        fs::read_to_string(&auth_keys).unwrap(),
        "replacement\nreplacement\n"
    );
    let ssh_metadata = fs::metadata(&ssh_dir).unwrap();
    let key_metadata = fs::metadata(&auth_keys).unwrap();
    assert_eq!(ssh_metadata.mode() & 0o777, 0o700);
    assert_eq!(ssh_metadata.uid(), uid);
    assert_eq!(ssh_metadata.gid(), gid);
    assert_eq!(key_metadata.mode() & 0o777, 0o600);
    assert_eq!(key_metadata.uid(), uid);
    assert_eq!(key_metadata.gid(), gid);
    assert_eq!(key_metadata.nlink(), 1);
    assert_ne!(
        key_metadata.ino(),
        original_inode,
        "replacement should install a new file entry"
    );
    assert_no_temporary_entries(&ssh_dir);
}

#[test]
fn test_empty_key_list_preserves_empty_contract() {
    let temp = tempfile::tempdir().unwrap();
    let home_field = "/home/test-user";
    let (ctx, username, _, _) = temp_context(&temp, home_field);
    let ssh_dir = ctx.path(home_field).join(".ssh");
    fs::create_dir_all(&ssh_dir).unwrap();
    let auth_keys = ssh_dir.join("authorized_keys");
    fs::write(&auth_keys, "old-key\n").unwrap();
    let original_inode = fs::metadata(&auth_keys).unwrap().ino();

    write_ssh_keys(&ctx, &username, &[], false).unwrap();

    assert_eq!(fs::read_to_string(&auth_keys).unwrap(), "\n");
    assert_ne!(
        fs::metadata(&auth_keys).unwrap().ino(),
        original_inode,
        "replacement should install a new file entry"
    );
    assert_no_temporary_entries(&ssh_dir);
}

#[test]
fn test_successful_write_metadata_and_atomic_entry() {
    let temp = tempfile::tempdir().unwrap();
    let home_field = "/mnt/home/test-user";
    let (ctx, username, uid, gid) = temp_context(&temp, home_field);
    let ssh_dir = ctx.path(home_field).join(".ssh");
    fs::create_dir_all(&ssh_dir).unwrap();
    fs::set_permissions(&ssh_dir, fs::Permissions::from_mode(0o755)).unwrap();
    let auth_keys = ssh_dir.join("authorized_keys");
    fs::write(&auth_keys, "before\n").unwrap();
    let original_inode = fs::metadata(&auth_keys).unwrap().ino();

    write_ssh_keys(&ctx, &username, &["after".into()], false).unwrap();

    let ssh_metadata = fs::metadata(&ssh_dir).unwrap();
    let key_metadata = fs::metadata(&auth_keys).unwrap();
    assert_eq!(fs::read_to_string(&auth_keys).unwrap(), "after\n");
    assert_eq!(ssh_metadata.mode() & 0o777, 0o700);
    assert_eq!(ssh_metadata.uid(), uid);
    assert_eq!(ssh_metadata.gid(), gid);
    assert_eq!(key_metadata.mode() & 0o777, 0o600);
    assert_eq!(key_metadata.uid(), uid);
    assert_eq!(key_metadata.gid(), gid);
    assert_eq!(key_metadata.nlink(), 1);
    assert_ne!(
        key_metadata.ino(),
        original_inode,
        "replacement should install a new file entry"
    );
    assert_no_temporary_entries(&ssh_dir);
}

#[test]
fn test_write_failure_removes_partial_temp() {
    let temp = tempfile::tempdir().unwrap();
    let (_, uid, gid) = current_account();
    let absent_user = format!("factory_atomic_key_absent_{}", std::process::id());
    assert!(
        nix::unistd::User::from_name(&absent_user)
            .unwrap()
            .is_none(),
        "test account should not exist in NSS"
    );
    let home_field = "/home/test-user";
    let ctx = context_with_home(temp.path(), &absent_user, uid, gid, home_field);
    let ssh_dir = ctx.path(home_field).join(".ssh");
    fs::create_dir_all(&ssh_dir).unwrap();
    let auth_keys = ssh_dir.join("authorized_keys");
    fs::write(&auth_keys, "keep-existing\n").unwrap();
    fs::set_permissions(&auth_keys, fs::Permissions::from_mode(0o640)).unwrap();
    let original_identity = metadata_identity(&auth_keys);

    let result = write_ssh_keys(&ctx, &absent_user, &["new-key".into()], false);

    assert!(result.is_err());
    assert_eq!(fs::read_to_string(&auth_keys).unwrap(), "keep-existing\n");
    assert_eq!(metadata_identity(&auth_keys), original_identity);
    let entries: Vec<PathBuf> = fs::read_dir(&ssh_dir)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .collect();
    assert_eq!(entries, vec![auth_keys]);
}
