// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

//! User management — create/update users, passwords, SSH keys, groups.

use std::{
    fs,
    io::{Read, Write},
    os::fd::{AsFd, OwnedFd},
    path::Path,
};

use anyhow::{bail, Context, Error};
use log::{debug, info};
use nix::{
    errno::Errno,
    fcntl::{self, renameat, AtFlags, OFlag},
    libc,
    sys::stat::{self, fstat, fstatat, mkdirat, Mode as StatMode},
    unistd::{self, Gid, Uid, User},
};
use osutils::dependencies::Dependency;

use crate::{
    config::{MICUser, PasswordType},
    OsModifierContext,
};

use osutils::files::atomic_write_file;

// Shadow file field indices (0-based, colon-delimited).
const SHADOW_FIELD_PASSWORD: usize = 1;
const SHADOW_FIELD_LAST_CHANGE: usize = 2;
const SHADOW_FIELD_MAX_AGE: usize = 4;
const SHADOW_TOTAL_FIELDS: usize = 9;

// Passwd file field indices (0-based, colon-delimited).
const PASSWD_FIELD_HOME: usize = 5;
const PASSWD_FIELD_SHELL: usize = 6;

// SSH permissions.
const SSH_DIR_MODE: u32 = 0o700;
const AUTHORIZED_KEYS_MODE: u32 = 0o600;

/// Add or update all configured users.
pub fn add_or_update_users(ctx: &OsModifierContext, users: &[MICUser]) -> Result<(), Error> {
    for user in users {
        add_or_update_user(ctx, user)
            .with_context(|| format!("Failed to configure user '{}'", user.name))?;
    }
    Ok(())
}

fn add_or_update_user(ctx: &OsModifierContext, user: &MICUser) -> Result<(), Error> {
    // Hash the password if needed
    let hashed_password = match &user.password {
        Some(pwd) => match pwd.password_type {
            PasswordType::PlainText => Some(hash_password(&pwd.value)?),
            PasswordType::Hashed => {
                validate_shadow_value(&pwd.value).context("Invalid hashed password value")?;
                Some(pwd.value.clone())
            }
            PasswordType::Locked => None,
        },
        None => None,
    };

    let is_locked = user
        .password
        .as_ref()
        .is_some_and(|p| p.password_type == PasswordType::Locked);

    let user_exists = check_user_exists(&user.name)?;

    if user_exists {
        debug!("User '{}' already exists, updating", user.name);
        if user.uid.is_some() {
            bail!(
                "Cannot change UID for existing user '{}'. \
                 Remove the UID field or delete the user first.",
                user.name
            );
        }
        if user.home_directory.is_some() {
            bail!(
                "Cannot change home directory for existing user '{}'. \
                 Remove the home directory field or delete the user first.",
                user.name
            );
        }

        // Update password if provided
        if let Some(ref hash) = hashed_password {
            update_user_password(ctx, &user.name, hash)?;
        } else if is_locked {
            // Lock the account by writing a locked marker to /etc/shadow
            lock_user_password(ctx, &user.name)?;
        }
    } else {
        info!("Creating user '{}'", user.name);
        create_user(user)?;

        // Set password after creation via chpasswd (avoids leaking hash in
        // /proc/cmdline that useradd -p would cause).
        if let Some(ref hash) = hashed_password {
            set_password_via_chpasswd(&user.name, hash)?;
        } else if is_locked {
            // Explicitly lock rather than relying on useradd's default shadow
            // entry (which happens to be `!!` on AZL but is not guaranteed).
            lock_user_password(ctx, &user.name)?;
        }
    }

    // Set password expiry
    if let Some(days) = user.password_expires_days {
        set_password_expiry(ctx, &user.name, days)?;
    }

    // Update groups (only run usermod -g for existing users — for new users
    // the primary group was already set via useradd -g).
    if let Some(ref primary) = user.primary_group {
        if user_exists {
            set_primary_group(&user.name, primary)?;
        }
    }
    if !user.secondary_groups.is_empty() {
        set_secondary_groups(&user.name, &user.secondary_groups)?;
    }

    // SSH keys
    if !user.ssh_public_keys.is_empty() {
        write_ssh_keys(ctx, &user.name, &user.ssh_public_keys, user_exists)?;
    }

    // Startup command
    if let Some(ref cmd) = user.startup_command {
        set_startup_command(ctx, &user.name, cmd)?;
    }

    Ok(())
}

fn check_user_exists(username: &str) -> Result<bool, Error> {
    let output = Dependency::Id
        .cmd()
        .args(["-u", username])
        .output()
        .with_context(|| format!("Failed to run 'id' for user '{username}'"))?;

    if output.success() {
        return Ok(true);
    }

    // Go's UserExists discriminates "no such user" from real errors.
    // Only treat the expected "no such user" stderr as not-found;
    // propagate everything else (permission denied, command-not-found, etc.).
    let stderr = output.error_output().to_lowercase();
    if stderr.contains("no such user") {
        return Ok(false);
    }

    bail!(
        "Unexpected error checking if user '{username}' exists: {}",
        output.error_output()
    )
}

/// Validate that a value is safe to write into /etc/shadow or pass to chpasswd.
/// Colons would corrupt the colon-delimited format; newlines would break line parsing.
fn validate_shadow_value(value: &str) -> Result<(), Error> {
    if value.contains(':') {
        bail!("Value contains ':' which would corrupt /etc/shadow format");
    }
    if value.contains('\n') || value.contains('\r') {
        bail!("Value contains newline which would corrupt /etc/shadow format");
    }
    Ok(())
}

fn hash_password(plaintext: &str) -> Result<String, Error> {
    let raw = Dependency::Openssl
        .cmd()
        .with_arg("passwd")
        .with_arg("-6")
        .with_arg("-stdin")
        .with_stdin(plaintext.as_bytes())
        .raw_output_and_check()
        .context("Failed to hash password with openssl")?;

    let stdout =
        String::from_utf8(raw.stdout).context("openssl passwd produced non-UTF-8 output")?;

    Ok(stdout.trim().to_string())
}

fn create_user(user: &MICUser) -> Result<(), Error> {
    let mut cmd = Dependency::Useradd.cmd();

    cmd.arg("-m"); // Create home directory

    // Password is set separately via chpasswd to avoid leaking the hash
    // through /proc/cmdline (useradd -p is world-readable).

    if let Some(uid) = user.uid {
        cmd.arg("-u").arg(uid.to_string());
    }

    if let Some(ref home) = user.home_directory {
        cmd.arg("-d").arg(home);
    }

    if let Some(ref primary_group) = user.primary_group {
        cmd.arg("-g").arg(primary_group);
    }

    cmd.arg(&user.name);

    cmd.run_and_check()
        .with_context(|| format!("Failed to create user '{}'", user.name))?;

    Ok(())
}

fn update_user_password(ctx: &OsModifierContext, username: &str, hash: &str) -> Result<(), Error> {
    debug!("Updating password for user '{username}'");
    let shadow_path = ctx.path("/etc/shadow");

    let content = fs::read_to_string(&shadow_path)
        .with_context(|| format!("Failed to read '{}'", shadow_path.display()))?;

    let mut found = false;
    let updated: Vec<String> = content
        .lines()
        .map(|line| {
            let fields: Vec<&str> = line.split(':').collect();
            if fields.len() >= 2 && fields[0] == username {
                found = true;
                let mut new_fields: Vec<String> = fields.iter().map(|f| f.to_string()).collect();
                new_fields[SHADOW_FIELD_PASSWORD] = hash.to_string();
                new_fields.join(":")
            } else {
                line.to_string()
            }
        })
        .collect();

    if !found {
        bail!("User '{username}' not found in shadow file");
    }

    let mut result = updated.join("\n");
    if content.ends_with('\n') {
        result.push('\n');
    }

    atomic_write_file(&shadow_path, &result)
}

/// Set password on a newly created user via chpasswd -e (stdin), avoiding
/// leaking the hash through /proc/cmdline.
fn set_password_via_chpasswd(username: &str, hash: &str) -> Result<(), Error> {
    debug!("Setting password for new user '{username}' via chpasswd");
    let input = format!("{username}:{hash}\n");

    Dependency::Chpasswd
        .cmd()
        .with_arg("-e")
        .with_stdin(input.into_bytes())
        .run_and_check()
        .with_context(|| format!("Failed to set password for '{username}' via chpasswd"))?;

    Ok(())
}

/// Lock a user's password by writing the locked marker into /etc/shadow.
///
/// Uses `*` (not `!`) because Azure Linux's sshd is built with `UsePAM=no`,
/// where `!` means "fully disabled including SSH key login" but `*` means
/// "password disabled, SSH key login still works." Matches Go's
/// `UpdateUserPassword` behavior.
fn lock_user_password(ctx: &OsModifierContext, username: &str) -> Result<(), Error> {
    debug!("Locking password for user '{username}'");
    update_user_password(ctx, username, "*")
}

fn set_password_expiry(ctx: &OsModifierContext, username: &str, days: u64) -> Result<(), Error> {
    debug!("Setting password expiry for '{username}' to {days} days");

    // Validate range matching Go's PasswordExpiresDaysIsValid (upper bound only;
    // trident's API uses u64 so -1 "never expires" is not reachable here).
    const UPPER_BOUND: u64 = 99999;
    if days > UPPER_BOUND {
        bail!("invalid value for password_expires_days ({days}), must be <= {UPPER_BOUND}");
    }

    let shadow_path = ctx.path("/etc/shadow");

    let content = fs::read_to_string(&shadow_path)
        .with_context(|| format!("Failed to read '{}'", shadow_path.display()))?;

    // Shadow field indices (0-based):
    // 0=login, 1=password, 2=lastChange, 3=minAge, 4=maxAge,
    // 5=warnPeriod, 6=inactivity, 7=expiration, 8=reserved

    let mut found = false;
    let mut parse_err: Option<String> = None;
    let updated: Vec<String> = content
        .lines()
        .map(|line| {
            let fields: Vec<&str> = line.split(':').collect();
            if !fields.is_empty() && fields[0] == username {
                if fields.len() != SHADOW_TOTAL_FIELDS {
                    parse_err = Some(format!(
                        "invalid shadow entry for user '{}': expected {} fields, found {}",
                        username,
                        SHADOW_TOTAL_FIELDS,
                        fields.len()
                    ));
                    return line.to_string();
                }
                found = true;
                let mut new_fields: Vec<String> = fields.iter().map(|f| f.to_string()).collect();

                // Ensure lastChange field is populated so password aging
                // has a reference point for when the clock started.
                if new_fields[SHADOW_FIELD_LAST_CHANGE].is_empty() {
                    match days_since_unix_epoch() {
                        Ok(d) => new_fields[SHADOW_FIELD_LAST_CHANGE] = d.to_string(),
                        Err(e) => {
                            parse_err = Some(format!("{e:#}"));
                            return line.to_string();
                        }
                    }
                }

                // Validate that lastChange is numeric — password aging
                // depends on it even though we no longer use it directly.
                if new_fields[SHADOW_FIELD_LAST_CHANGE].parse::<i64>().is_err() {
                    parse_err = Some(format!(
                        "failed to parse lastChange field '{}' for user '{username}'",
                        new_fields[SHADOW_FIELD_LAST_CHANGE]
                    ));
                    return line.to_string();
                }

                // Set maxAge (field 4) = number of days the password is valid.
                // This is equivalent to `chage -M <days>`. The previous Go
                // implementation incorrectly wrote to the account expiration
                // field (field 7), which would disable the entire account
                // rather than enforce password rotation.
                new_fields[SHADOW_FIELD_MAX_AGE] = days.to_string();
                new_fields.join(":")
            } else {
                line.to_string()
            }
        })
        .collect();

    if let Some(err) = parse_err {
        bail!("{err}");
    }

    if !found {
        bail!("User '{username}' not found in shadow file for password expiry");
    }

    let mut result = updated.join("\n");
    if content.ends_with('\n') {
        result.push('\n');
    }

    atomic_write_file(&shadow_path, &result)
}

/// Return the number of days since the Unix epoch (1970-01-01).
fn days_since_unix_epoch() -> Result<i64, Error> {
    use std::time::{SystemTime, UNIX_EPOCH};
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .context("System clock is set before the Unix epoch")?
        .as_secs() as i64;
    Ok(secs / 86400)
}

fn set_primary_group(username: &str, group: &str) -> Result<(), Error> {
    debug!("Setting primary group for '{username}' to '{group}'");
    Dependency::Usermod
        .cmd()
        .args(["-g", group, username])
        .run_and_check()
        .with_context(|| format!("Failed to set primary group for '{username}'"))?;

    Ok(())
}

fn set_secondary_groups(username: &str, groups: &[String]) -> Result<(), Error> {
    let groups_str = groups.join(",");
    debug!("Setting secondary groups for '{username}' to '{groups_str}'");
    Dependency::Usermod
        .cmd()
        .args(["-a", "-G", &groups_str, username])
        .run_and_check()
        .with_context(|| format!("Failed to set secondary groups for '{username}'"))?;

    Ok(())
}

fn write_ssh_keys(
    ctx: &OsModifierContext,
    username: &str,
    keys: &[String],
    include_existing: bool,
) -> Result<(), Error> {
    let home = get_home_dir(ctx, username)?;
    let root_fd = open_context_root(ctx)?;
    let pinned_home = open_pinned_home(&root_fd, ctx, &home)?;
    revalidate_pinned_home(&root_fd, &pinned_home)?;

    let (ssh_dir, ssh_identity) = open_or_create_ssh_dir(&pinned_home.fd)?;
    revalidate_pinned_directories(&root_fd, &pinned_home, &ssh_dir, &ssh_identity)?;
    let authorized = open_authorized_keys(&ssh_dir, include_existing)?;
    let mut all_keys = authorized.existing_keys.clone();
    all_keys.extend(keys.iter().cloned());
    let content = all_keys.join("\n") + "\n";

    let (temp_name, temp_file) = create_private_temp(&ssh_dir)?;
    let mut temp = TemporaryFile::new(&ssh_dir, temp_name, temp_file);

    set_ownership(username, temp.file.as_fd())
        .context("Failed to set ownership on temporary authorized_keys file")?;
    stat::fchmod(
        temp.file.as_fd(),
        StatMode::from_bits_truncate(AUTHORIZED_KEYS_MODE),
    )
    .context("Failed to set temporary authorized_keys permissions")?;

    temp.file_mut()
        .write_all(content.as_bytes())
        .context("Failed to write temporary authorized_keys file")?;
    temp.file_mut()
        .sync_all()
        .context("Failed to sync temporary authorized_keys file")?;

    stat::fchmod(&ssh_dir, StatMode::from_bits_truncate(SSH_DIR_MODE))
        .context("Failed to set .ssh directory permissions")?;
    set_ownership(username, &ssh_dir).context("Failed to set ownership on .ssh directory")?;

    #[cfg(test)]
    run_authorized_keys_test_hook();

    revalidate_pinned_directories(&root_fd, &pinned_home, &ssh_dir, &ssh_identity)?;
    revalidate_authorized_keys(&ssh_dir, &authorized)?;
    revalidate_temp_file(&ssh_dir, &temp)?;
    renameat(&ssh_dir, temp.name.as_str(), &ssh_dir, "authorized_keys")
        .context("Failed to atomically replace authorized_keys")?;
    temp.keep();

    debug!(
        "Wrote {} SSH key(s) for '{username}' through pinned .ssh directory",
        keys.len()
    );
    Ok(())
}

#[derive(Clone, Copy)]
struct FileIdentity {
    dev: u64,
    ino: u64,
    nlink: u64,
}

struct AuthorizedKeys {
    initial: Option<FileIdentity>,
    existing_keys: Vec<String>,
    pinned: Option<OwnedFd>,
}

struct PinnedDirectory {
    fd: OwnedFd,
    components: Vec<(std::ffi::OsString, FileIdentity)>,
}

struct TemporaryFile<'a> {
    ssh_dir: &'a OwnedFd,
    name: String,
    file: fs::File,
    active: bool,
}

impl<'a> TemporaryFile<'a> {
    fn new(ssh_dir: &'a OwnedFd, name: String, file: fs::File) -> Self {
        Self {
            ssh_dir,
            name,
            file,
            active: true,
        }
    }

    fn file_mut(&mut self) -> &mut fs::File {
        &mut self.file
    }

    fn keep(&mut self) {
        self.active = false;
    }
}

impl Drop for TemporaryFile<'_> {
    fn drop(&mut self) {
        if self.active {
            let _ = unistd::unlinkat(
                self.ssh_dir,
                self.name.as_str(),
                unistd::UnlinkatFlags::NoRemoveDir,
            );
        }
    }
}

/// Pin the context root and open the user's home component-by-component
/// without following symlinks.
fn open_context_root(ctx: &OsModifierContext) -> Result<OwnedFd, Error> {
    fcntl::open(
        &ctx.root,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        StatMode::empty(),
    )
    .with_context(|| format!("Failed to open context root '{}'", ctx.root.display()))
}

fn open_pinned_home(
    root_fd: &OwnedFd,
    ctx: &OsModifierContext,
    home: &Path,
) -> Result<PinnedDirectory, Error> {
    let relative = if ctx.root == Path::new("/") {
        home.strip_prefix("/")
            .context("Home directory must be an absolute path")?
    } else {
        home.strip_prefix(&ctx.root)
            .context("Home directory resolves outside the context root")?
    };

    let mut components = Vec::new();
    for component in relative.components() {
        match component {
            std::path::Component::Normal(name) => components.push(name),
            std::path::Component::RootDir
            | std::path::Component::ParentDir
            | std::path::Component::CurDir
            | std::path::Component::Prefix(_) => {
                bail!("Home directory contains an invalid path component")
            }
        }
    }

    let mut pinned = unistd::dup(root_fd).context("Failed to duplicate pinned context root")?;
    let mut identities = Vec::new();

    for component in components {
        pinned = fcntl::openat(
            &pinned,
            component,
            OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
            StatMode::empty(),
        )
        .with_context(|| {
            format!(
                "Failed to open pinned home component '{}'",
                component.to_string_lossy()
            )
        })?;
        let opened = fstat(&pinned).context("Failed to validate pinned home component")?;
        identities.push((
            component.to_os_string(),
            FileIdentity {
                dev: opened.st_dev,
                ino: opened.st_ino,
                nlink: opened.st_nlink,
            },
        ));
    }

    Ok(PinnedDirectory {
        fd: pinned,
        components: identities,
    })
}

fn open_or_create_ssh_dir(home_fd: &OwnedFd) -> Result<(OwnedFd, FileIdentity), Error> {
    let mut initial_identity = None;
    match fstatat(home_fd, ".ssh", AtFlags::AT_SYMLINK_NOFOLLOW) {
        Ok(initial) => {
            let file_type = initial.st_mode & libc::S_IFMT;
            if file_type != libc::S_IFDIR {
                bail!("'.ssh' exists but is not a real directory");
            }
            initial_identity = Some((initial.st_dev, initial.st_ino, initial.st_nlink));
        }
        Err(nix::errno::Errno::ENOENT) => {
            match mkdirat(home_fd, ".ssh", StatMode::from_bits_truncate(SSH_DIR_MODE)) {
                Ok(()) => {}
                Err(nix::errno::Errno::EEXIST) => {}
                Err(error) => return Err(error).context("Failed to create .ssh directory"),
            }
        }
        Err(error) => return Err(error).context("Failed to inspect .ssh directory"),
    }

    let ssh_fd = fcntl::openat(
        home_fd,
        ".ssh",
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        StatMode::empty(),
    )
    .context("Failed to open pinned .ssh directory")?;
    let opened = fstat(&ssh_fd).context("Failed to validate opened .ssh directory")?;
    if opened.st_mode & libc::S_IFMT != libc::S_IFDIR {
        bail!("'.ssh' is not a real directory");
    }
    if let Some((dev, ino, nlink)) = initial_identity {
        if opened.st_dev != dev || opened.st_ino != ino || opened.st_nlink != nlink {
            bail!("'.ssh' changed while it was being validated");
        }
    }
    Ok((
        ssh_fd,
        FileIdentity {
            dev: opened.st_dev,
            ino: opened.st_ino,
            nlink: opened.st_nlink,
        },
    ))
}

fn revalidate_pinned_home(root_fd: &OwnedFd, pinned: &PinnedDirectory) -> Result<(), Error> {
    let mut parent =
        unistd::dup(root_fd).context("Failed to duplicate context root for validation")?;
    for (name, identity) in &pinned.components {
        let stat = fstatat(&parent, name.as_os_str(), AtFlags::AT_SYMLINK_NOFOLLOW).with_context(
            || {
                format!(
                    "Failed to revalidate pinned home component '{}'",
                    name.to_string_lossy()
                )
            },
        )?;
        if stat.st_mode & libc::S_IFMT != libc::S_IFDIR
            || stat.st_dev != identity.dev
            || stat.st_ino != identity.ino
        {
            bail!("A pinned home component changed or was replaced");
        }
        parent = fcntl::openat(
            &parent,
            name.as_os_str(),
            OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
            StatMode::empty(),
        )
        .with_context(|| {
            format!(
                "Failed to reopen pinned home component '{}'",
                name.to_string_lossy()
            )
        })?;
    }
    let opened = fstat(&pinned.fd).context("Failed to validate pinned home descriptor")?;
    if let Some((_, identity)) = pinned.components.last() {
        if opened.st_dev != identity.dev || opened.st_ino != identity.ino {
            bail!("The pinned home directory changed or was replaced");
        }
    }
    Ok(())
}

fn revalidate_pinned_directories(
    root_fd: &OwnedFd,
    pinned_home: &PinnedDirectory,
    ssh_dir: &OwnedFd,
    ssh_identity: &FileIdentity,
) -> Result<(), Error> {
    revalidate_pinned_home(root_fd, pinned_home)?;

    let stat = fstatat(&pinned_home.fd, ".ssh", AtFlags::AT_SYMLINK_NOFOLLOW)
        .context("Failed to revalidate .ssh entry")?;
    let opened = fstat(ssh_dir).context("Failed to validate pinned .ssh descriptor")?;
    if stat.st_mode & libc::S_IFMT != libc::S_IFDIR
        || opened.st_mode & libc::S_IFMT != libc::S_IFDIR
        || stat.st_dev != ssh_identity.dev
        || stat.st_ino != ssh_identity.ino
        || opened.st_dev != ssh_identity.dev
        || opened.st_ino != ssh_identity.ino
    {
        bail!("The .ssh directory changed or was replaced");
    }
    Ok(())
}

fn open_authorized_keys(
    ssh_dir: &OwnedFd,
    include_existing: bool,
) -> Result<AuthorizedKeys, Error> {
    let initial_stat = match fstatat(ssh_dir, "authorized_keys", AtFlags::AT_SYMLINK_NOFOLLOW) {
        Ok(stat) => Some(stat),
        Err(Errno::ENOENT) => None,
        Err(error) => return Err(error).context("Failed to inspect authorized_keys"),
    };

    let mut pinned = None;
    let mut existing_keys = Vec::new();
    let initial = match initial_stat {
        None => None,
        Some(stat) => {
            let file_type = stat.st_mode & libc::S_IFMT;
            if file_type != libc::S_IFREG {
                bail!("authorized_keys is not a regular file");
            }
            if stat.st_nlink != 1 {
                bail!("authorized_keys must not have multiple links");
            }
            let identity = FileIdentity {
                dev: stat.st_dev,
                ino: stat.st_ino,
                nlink: stat.st_nlink,
            };

            let open_flags = if include_existing {
                OFlag::O_RDONLY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC | OFlag::O_NONBLOCK
            } else {
                OFlag::O_PATH | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC
            };
            let fd = fcntl::openat(ssh_dir, "authorized_keys", open_flags, StatMode::empty())
                .context("Failed to open pinned authorized_keys")?;
            let opened = fstat(&fd).context("Failed to validate opened authorized_keys")?;
            if opened.st_mode & libc::S_IFMT != libc::S_IFREG
                || opened.st_nlink != 1
                || opened.st_dev != identity.dev
                || opened.st_ino != identity.ino
                || opened.st_nlink != identity.nlink
            {
                bail!("authorized_keys changed while it was being validated");
            }

            if include_existing {
                let read_fd = unistd::dup(&fd)
                    .context("Failed to duplicate pinned authorized_keys descriptor")?;
                let mut file = fs::File::from(read_fd);
                let mut existing = String::new();
                file.read_to_string(&mut existing)
                    .context("Failed to read pinned authorized_keys")?;
                existing_keys = existing
                    .lines()
                    .filter(|line| !line.is_empty())
                    .map(str::to_string)
                    .collect();
            }
            pinned = Some(fd);
            Some(identity)
        }
    };

    Ok(AuthorizedKeys {
        initial,
        existing_keys,
        pinned,
    })
}

fn revalidate_authorized_keys(ssh_dir: &OwnedFd, authorized: &AuthorizedKeys) -> Result<(), Error> {
    if let (Some(initial), Some(pinned)) = (authorized.initial.as_ref(), authorized.pinned.as_ref())
    {
        let opened =
            fstat(pinned).context("Failed to validate pinned authorized_keys descriptor")?;
        if opened.st_mode & libc::S_IFMT != libc::S_IFREG
            || opened.st_nlink != 1
            || opened.st_dev != initial.dev
            || opened.st_ino != initial.ino
            || opened.st_nlink != initial.nlink
        {
            bail!("pinned authorized_keys descriptor no longer identifies the original entry");
        }
    }

    match fstatat(ssh_dir, "authorized_keys", AtFlags::AT_SYMLINK_NOFOLLOW) {
        Ok(stat) => {
            let identity = match authorized.initial.as_ref() {
                Some(initial) => initial,
                None => bail!("authorized_keys appeared while the update was in progress"),
            };
            if stat.st_mode & libc::S_IFMT != libc::S_IFREG
                || stat.st_nlink != 1
                || stat.st_dev != identity.dev
                || stat.st_ino != identity.ino
                || stat.st_nlink != identity.nlink
            {
                bail!("authorized_keys changed before it could be replaced");
            }
        }
        Err(Errno::ENOENT) => {
            if authorized.initial.is_some() {
                bail!("authorized_keys disappeared before it could be replaced");
            }
        }
        Err(error) => return Err(error).context("Failed to revalidate authorized_keys"),
    }
    Ok(())
}

fn revalidate_temp_file(ssh_dir: &OwnedFd, temp: &TemporaryFile<'_>) -> Result<(), Error> {
    let stat = fstatat(ssh_dir, temp.name.as_str(), AtFlags::AT_SYMLINK_NOFOLLOW)
        .context("Failed to revalidate temporary authorized_keys entry")?;
    let opened =
        fstat(temp.file.as_fd()).context("Failed to validate temporary file descriptor")?;
    if stat.st_mode & libc::S_IFMT != libc::S_IFREG
        || opened.st_mode & libc::S_IFMT != libc::S_IFREG
        || stat.st_dev != opened.st_dev
        || stat.st_ino != opened.st_ino
        || stat.st_nlink != 1
        || opened.st_nlink != 1
    {
        bail!("Temporary authorized_keys file no longer identifies the created entry");
    }
    Ok(())
}

fn create_private_temp(ssh_dir: &OwnedFd) -> Result<(String, fs::File), Error> {
    for sequence in 0_u32..10_000 {
        let name = format!(".authorized_keys.tmp.{}.{}", std::process::id(), sequence);
        match fcntl::openat(
            ssh_dir,
            name.as_str(),
            OFlag::O_WRONLY | OFlag::O_CREAT | OFlag::O_EXCL | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
            StatMode::from_bits_truncate(AUTHORIZED_KEYS_MODE),
        ) {
            Ok(fd) => return Ok((name, fs::File::from(fd))),
            Err(Errno::EEXIST) => continue,
            Err(error) => {
                return Err(error)
                    .context("Failed to create private temporary authorized_keys file")
            }
        }
    }
    bail!("Failed to allocate a private temporary authorized_keys file")
}

#[cfg(test)]
std::thread_local! {
    static AUTHORIZED_KEYS_TEST_HOOK: std::cell::RefCell<Option<fn()>> =
        std::cell::RefCell::new(None);
}

#[cfg(test)]
fn run_authorized_keys_test_hook() {
    AUTHORIZED_KEYS_TEST_HOOK.with(|slot| {
        if let Some(hook) = slot.borrow_mut().take() {
            hook();
        }
    });
}

fn get_home_dir(ctx: &OsModifierContext, username: &str) -> Result<std::path::PathBuf, Error> {
    let passwd_path = ctx.path("/etc/passwd");
    let content = fs::read_to_string(&passwd_path)
        .with_context(|| format!("Failed to read '{}'", passwd_path.display()))?;

    for line in content.lines() {
        let fields: Vec<&str> = line.split(':').collect();
        if fields.len() >= 6 && fields[0] == username {
            return Ok(ctx.path(fields[PASSWD_FIELD_HOME]));
        }
    }

    bail!("Could not find home directory for user '{username}' in /etc/passwd")
}

fn set_ownership<Fd: AsFd>(username: &str, fd: Fd) -> Result<(), Error> {
    let user = User::from_name(username)
        .with_context(|| format!("Failed to resolve user '{username}'"))?
        .with_context(|| format!("Could not find NSS account for user '{username}'"))?;
    unistd::fchown(
        fd,
        Some(Uid::from_raw(user.uid.as_raw())),
        Some(Gid::from_raw(user.gid.as_raw())),
    )
    .with_context(|| format!("Failed to set descriptor ownership for user '{username}'"))?;
    Ok(())
}

fn set_startup_command(ctx: &OsModifierContext, username: &str, cmd: &str) -> Result<(), Error> {
    debug!("Setting startup command for '{username}' to '{cmd}'");

    // Validate: colons would corrupt the colon-delimited /etc/passwd format
    if cmd.contains(':') {
        bail!("Startup command for user '{username}' contains ':' which would corrupt /etc/passwd");
    }
    if cmd.contains('\n') || cmd.contains('\r') {
        bail!("Startup command for user '{username}' contains a newline");
    }

    let passwd_path = ctx.path("/etc/passwd");

    let content = fs::read_to_string(&passwd_path)
        .with_context(|| format!("Failed to read '{}'", passwd_path.display()))?;

    let mut found = false;
    let updated: Vec<String> = content
        .lines()
        .map(|line| {
            let fields: Vec<&str> = line.split(':').collect();
            if fields.len() >= 7 && fields[0] == username {
                found = true;
                let mut new_fields: Vec<String> = fields.iter().map(|f| f.to_string()).collect();
                new_fields[PASSWD_FIELD_SHELL] = cmd.to_string();
                new_fields.join(":")
            } else {
                line.to_string()
            }
        })
        .collect();

    if !found {
        bail!("User '{username}' not found in /etc/passwd");
    }

    let mut result = updated.join("\n");
    if content.ends_with('\n') {
        result.push('\n');
    }

    atomic_write_file(&passwd_path, &result)
}

#[allow(clippy::if_same_then_else)]
#[cfg(test)]
#[path = "users_tests.rs"]
mod users_tests;

#[cfg(test)]
mod implementation_tests {
    use super::*;

    use std::{
        fs,
        os::unix::fs::{MetadataExt, PermissionsExt},
        path::{Path, PathBuf},
    };

    fn install_hook(hook: fn()) {
        AUTHORIZED_KEYS_TEST_HOOK.with(|slot| *slot.borrow_mut() = Some(hook));
    }

    fn swap_authorized_keys_hook() {
        let replacement = std::env::var_os("OSMODIFIER_SWAP_REPLACEMENT")
            .expect("swap replacement fixture should be configured");
        let authorized = std::env::var_os("OSMODIFIER_SWAP_AUTHORIZED")
            .expect("authorized_keys fixture should be configured");
        fs::rename(replacement, authorized).expect("test entry replacement should succeed");
    }

    fn swap_ssh_directory_hook() {
        let ssh =
            std::env::var_os("OSMODIFIER_SWAP_SSH").expect("ssh fixture should be configured");
        let replacement = std::env::var_os("OSMODIFIER_SWAP_SSH_REPLACEMENT")
            .expect("replacement ssh fixture should be configured");
        let ssh = PathBuf::from(ssh);
        let replacement = PathBuf::from(replacement);
        let displaced = ssh.with_file_name(".ssh-displaced");
        fs::rename(&ssh, &displaced).expect("test .ssh displacement should succeed");
        fs::rename(replacement, &ssh).expect("test .ssh replacement should succeed");
    }

    #[test]
    fn test_write_ssh_keys_rejects_in_operation_entry_swap() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("root");
        let account = User::from_uid(nix::unistd::getuid())
            .expect("current account lookup should succeed")
            .expect("current uid should have an NSS account");
        let username = account.name.clone();
        fs::create_dir_all(root.join("etc")).unwrap();
        fs::write(
            root.join("etc/passwd"),
            format!(
                "{username}:x:{}:{}:Test:/home/test:/bin/sh\n",
                account.uid.as_raw(),
                account.gid.as_raw()
            ),
        )
        .unwrap();
        let home = root.join("home/test");
        let ssh = home.join(".ssh");
        fs::create_dir_all(&ssh).unwrap();
        fs::write(ssh.join("authorized_keys"), "old-key\n").unwrap();
        fs::write(ssh.join("neighbor"), "unchanged").unwrap();
        let replacement = ssh.join("replacement");
        fs::write(&replacement, "replacement-key\n").unwrap();
        let before_neighbor = fs::read(ssh.join("neighbor")).unwrap();

        std::env::set_var("OSMODIFIER_SWAP_REPLACEMENT", &replacement);
        std::env::set_var("OSMODIFIER_SWAP_AUTHORIZED", ssh.join("authorized_keys"));
        std::env::set_var("OSMODIFIER_WRITE_SSH_HOOK", "swap");
        std::env::set_var("OSMODIFIER_WRITE_SSH_HOOK_USER", &username);
        install_hook(swap_authorized_keys_hook);

        let ctx = OsModifierContext { root };
        let result = write_ssh_keys(&ctx, &username, &["new-key".to_string()], false);

        std::env::remove_var("OSMODIFIER_SWAP_REPLACEMENT");
        std::env::remove_var("OSMODIFIER_SWAP_AUTHORIZED");
        std::env::remove_var("OSMODIFIER_WRITE_SSH_HOOK");
        std::env::remove_var("OSMODIFIER_WRITE_SSH_HOOK_USER");
        assert!(
            result.is_err(),
            "entry replacement must invalidate the update"
        );
        assert_eq!(
            fs::read_to_string(ssh.join("authorized_keys")).unwrap(),
            "replacement-key\n"
        );
        assert_eq!(fs::read(ssh.join("neighbor")).unwrap(), before_neighbor);
        assert_no_partial_temp(&ssh);
    }

    #[test]
    fn test_write_ssh_keys_rejects_in_operation_directory_swap() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("root");
        let account = User::from_uid(nix::unistd::getuid())
            .expect("current account lookup should succeed")
            .expect("current uid should have an NSS account");
        let username = account.name.clone();
        fs::create_dir_all(root.join("etc")).unwrap();
        fs::write(
            root.join("etc/passwd"),
            format!(
                "{username}:x:{}:{}:Test:/home/test:/bin/sh\n",
                account.uid.as_raw(),
                account.gid.as_raw()
            ),
        )
        .unwrap();
        let home = root.join("home/test");
        let ssh = home.join(".ssh");
        fs::create_dir_all(&ssh).unwrap();
        fs::write(ssh.join("authorized_keys"), "old-key\n").unwrap();
        fs::write(ssh.join("neighbor"), "unchanged").unwrap();
        let replacement = home.join("replacement-ssh");
        fs::create_dir_all(&replacement).unwrap();
        fs::write(replacement.join("authorized_keys"), "replacement-dir-key\n").unwrap();
        fs::write(replacement.join("neighbor"), "replacement-neighbor").unwrap();

        std::env::set_var("OSMODIFIER_SWAP_SSH", &ssh);
        std::env::set_var("OSMODIFIER_SWAP_SSH_REPLACEMENT", &replacement);
        std::env::set_var("OSMODIFIER_WRITE_SSH_HOOK_USER", &username);
        install_hook(swap_ssh_directory_hook);

        let ctx = OsModifierContext { root };
        let result = write_ssh_keys(&ctx, &username, &["new-key".to_string()], false);

        std::env::remove_var("OSMODIFIER_SWAP_SSH");
        std::env::remove_var("OSMODIFIER_SWAP_SSH_REPLACEMENT");
        std::env::remove_var("OSMODIFIER_WRITE_SSH_HOOK_USER");
        assert!(
            result.is_err(),
            ".ssh replacement must invalidate the update: {result:?}"
        );
        assert_eq!(
            fs::read_to_string(ssh.join("authorized_keys")).unwrap(),
            "replacement-dir-key\n"
        );
        assert_eq!(
            fs::read_to_string(ssh.join("neighbor")).unwrap(),
            "replacement-neighbor"
        );
        assert_no_partial_temp(&ssh);
    }

    #[test]
    fn test_replace_mode_accepts_write_only_regular_key_file() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("root");
        let account = User::from_uid(nix::unistd::getuid())
            .expect("current account lookup should succeed")
            .expect("current uid should have an NSS account");
        let username = account.name.clone();
        fs::create_dir_all(root.join("etc")).unwrap();
        fs::write(
            root.join("etc/passwd"),
            format!(
                "{username}:x:{}:{}:Test:/home/test:/bin/sh\n",
                account.uid.as_raw(),
                account.gid.as_raw()
            ),
        )
        .unwrap();
        let home = root.join("home/test");
        let ssh = home.join(".ssh");
        fs::create_dir_all(&ssh).unwrap();
        let authorized = ssh.join("authorized_keys");
        fs::write(&authorized, "unreadable-key\n").unwrap();
        fs::set_permissions(&authorized, fs::Permissions::from_mode(0o200)).unwrap();

        let ctx = OsModifierContext { root };
        write_ssh_keys(&ctx, &username, &["new-key".to_string()], false).unwrap();

        assert_eq!(fs::read_to_string(authorized).unwrap(), "new-key\n");
    }

    fn assert_no_partial_temp(ssh: &Path) {
        let names: Vec<_> = fs::read_dir(ssh)
            .unwrap()
            .map(|entry| entry.unwrap().file_name())
            .collect();
        assert!(
            names
                .iter()
                .all(|name| !name.to_string_lossy().starts_with(".authorized_keys.tmp")),
            "temporary authorized_keys file should be removed"
        );
    }

    #[test]
    fn test_write_ssh_keys_cleans_partial_temp_on_failure() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("root");
        let username = "account-not-present-in-nss-atomic-test";
        fs::create_dir_all(root.join("etc")).unwrap();
        fs::write(
            root.join("etc/passwd"),
            format!("{username}:x:10002:10002:Test:/home/missing-nss:/bin/sh\n"),
        )
        .unwrap();
        let home = root.join("home/missing-nss");
        let ssh = home.join(".ssh");
        fs::create_dir_all(&ssh).unwrap();
        fs::write(ssh.join("authorized_keys"), "keep-existing\n").unwrap();
        fs::write(ssh.join("neighbor"), "neighbor-unchanged").unwrap();
        fs::set_permissions(&ssh, fs::Permissions::from_mode(0o755)).unwrap();
        let before = fs::metadata(ssh.join("authorized_keys")).unwrap();
        let before_neighbor = fs::read(ssh.join("neighbor")).unwrap();

        let ctx = OsModifierContext { root };
        let result = write_ssh_keys(&ctx, username, &["new-key".to_string()], true);

        assert!(result.is_err(), "missing NSS account should fail");
        assert_eq!(
            fs::read_to_string(ssh.join("authorized_keys")).unwrap(),
            "keep-existing\n"
        );
        let after = fs::metadata(ssh.join("authorized_keys")).unwrap();
        assert_eq!(after.ino(), before.ino());
        assert_eq!(after.mode(), before.mode());
        assert_eq!(after.uid(), before.uid());
        assert_eq!(after.gid(), before.gid());
        assert_eq!(fs::read(ssh.join("neighbor")).unwrap(), before_neighbor);
        assert_eq!(
            fs::read_dir(&ssh)
                .unwrap()
                .filter_map(|entry| entry.ok())
                .filter(|entry| entry
                    .file_name()
                    .to_string_lossy()
                    .starts_with(".authorized_keys.tmp"))
                .count(),
            0,
            "partial temporary file should be removed"
        );
    }
}
