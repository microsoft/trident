//! Read-only confext mounts, compatibility validation and mount lifetime.
//!
//! Extension release files use `os-release` shell-like syntax rather than a
//! Serde data format. Parsing is explicit and never evaluates shell expressions.

use std::{
    collections::HashMap,
    env, fs,
    path::{Path, PathBuf},
};

use anyhow::{bail, ensure, Context, Error};
use log::{debug, info};

use crate::platform::{self, ImageMounter};

use super::plan::OverlayImage;

const DEFAULT_CONFEXT_SCOPE: &str = "system portable";
const MAX_RELEASE_BYTES: u64 = 64 * 1024;
type Fields = HashMap<String, String>;

/// Every attempted mount is retained until handoff commit or reverse-order cleanup.
pub(super) struct MountSet<'a, M: ImageMounter> {
    /// Effect adapter used for mount and unmount operations.
    mounter: &'a M,
    /// Fresh mountpoints in activation order.
    attempted: Vec<PathBuf>,
}

impl<'a, M: ImageMounter> MountSet<'a, M> {
    /// Starts an empty mount transaction.
    ///
    /// The adapter is borrowed for the transaction lifetime; no effects occur
    /// until [`MountSet::prepare`] is called.
    pub(super) fn new(mounter: &'a M) -> Self {
        Self {
            mounter,
            attempted: Vec::new(),
        }
    }

    /// Mounts and validates selected confexts in manifest order.
    ///
    /// Every attempted mountpoint is recorded before invoking the adapter so a
    /// partial mount can be cleaned up. On success, returned lowerdirs retain
    /// manifest precedence and remain mounted until commit or rollback.
    pub(super) fn prepare(
        &mut self,
        images: &[OverlayImage],
        host_root: &Path,
    ) -> Result<Vec<PathBuf>, Error> {
        if images.is_empty() {
            return Ok(Vec::new());
        }

        let host = host_release(host_root)?;
        let mut lowerdirs = Vec::with_capacity(images.len());

        for image in images {
            platform::create_directory(
                image
                    .mountpoint
                    .parent()
                    .context("mountpoint has no parent")?,
            )?;

            fs::create_dir(&image.mountpoint).with_context(|| {
                format!("creating fresh mountpoint {}", image.mountpoint.display())
            })?;

            self.attempted.push(image.mountpoint.clone());

            info!(
                "event=mount_start image={:?} source={} target={}",
                image.name,
                image.source.display(),
                image.mountpoint.display()
            );

            self.mounter
                .mount(&image.source, &image.mountpoint)
                .with_context(|| format!("mounting confext {:?}", image.name))?;

            let lower = validate_confext(&image.mountpoint, &image.name, &host)
                .with_context(|| format!("validating confext {:?}", image.name))?;

            info!(
                "event=mount_ready image={:?} lowerdir={}",
                image.name,
                lower.display()
            );

            lowerdirs.push(lower);
        }

        Ok(lowerdirs)
    }

    /// Unmounts every attempted mountpoint in reverse order.
    ///
    /// Cleanup continues after individual failures and returns every error.
    /// Failed unmounts retain their mountpoint for diagnosis.
    pub(super) fn rollback(&mut self) -> Vec<Error> {
        let mut errors = Vec::new();
        while let Some(path) = self.attempted.pop() {
            if let Err(error) = self
                .mounter
                .unmount(&path)
                .with_context(|| format!("unmounting {}", path.display()))
            {
                errors.push(error);
                continue;
            }

            if let Err(error) = fs::remove_dir(&path)
                .with_context(|| format!("removing mountpoint {}", path.display()))
            {
                errors.push(error);
            } else {
                debug!("event=mount_removed target={}", path.display());
            }
        }

        errors
    }
}

/// Factory OS release fields used for confext compatibility checks.
#[derive(Debug)]
struct HostRelease(Fields);

/// Resolves factory metadata inside the target OS, never the initrd.
fn host_release(root: &Path) -> Result<HostRelease, Error> {
    let root = root.canonicalize().context("resolving target root")?;
    let path = root
        .join("usr/lib/os-release")
        .canonicalize()
        .context("resolving factory os-release")?;

    ensure!(
        path.starts_with(root.join("usr")),
        "factory os-release escapes target /usr"
    );

    Ok(HostRelease(read_release(&path)?))
}

/// Validates the mounted `/etc` tree and returns its safe overlay lowerdir.
fn validate_confext(mount: &Path, name: &str, host: &HostRelease) -> Result<PathBuf, Error> {
    let lower = mount
        .join("etc")
        .canonicalize()
        .context("resolving confext /etc")?;

    let mounted_root = mount.canonicalize()?;

    ensure!(
        lower.starts_with(&mounted_root),
        "confext /etc escapes its mount"
    );

    ensure!(lower.is_dir(), "confext has no /etc directory");

    let release = lower
        .join("extension-release.d")
        .join(format!("extension-release.{name}"));

    let release = release
        .canonicalize()
        .with_context(|| format!("resolving {}", release.display()))?;

    ensure!(
        release.starts_with(&mounted_root),
        "extension-release escapes its mount"
    );

    let fields = read_release(&release)?;
    compatible(&fields, &host.0)?;
    Ok(lower)
}

/// Reads one bounded extension-release file.
fn read_release(path: &Path) -> Result<Fields, Error> {
    parse_release(&platform::read_bounded(path, MAX_RELEASE_BYTES)?)
        .with_context(|| format!("release metadata {}", path.display()))
}

/// Parses os-release syntax without evaluating shell expressions.
fn parse_release(data: &str) -> Result<Fields, Error> {
    ensure!(!data.contains('\0'), "NUL in release metadata");

    let mut fields = Fields::new();
    for line in data
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
    {
        let (key, value) = line.split_once('=').context("expected KEY=VALUE")?;
        ensure!(
            !key.is_empty()
                && key
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_'),
            "invalid release key {key:?}"
        );

        fields.insert(key.to_string(), unquote(value)?);
    }

    Ok(fields)
}

/// Decodes the quoting and escaping supported by os-release values.
fn unquote(value: &str) -> Result<String, Error> {
    let (value, double_quoted) =
        if let Some(first) = value.chars().next().filter(|ch| matches!(ch, '\'' | '"')) {
            ensure!(
                value.len() >= 2 && value.ends_with(first),
                "unterminated release value"
            );

            let inner = &value[1..value.len() - 1];
            if first == '\'' {
                ensure!(
                    !inner.contains('\''),
                    "concatenated release strings are unsupported"
                );

                return Ok(inner.to_string());
            }

            (inner, true)
        } else {
            (value, false)
        };

    let mut output = String::new();
    let mut characters = value.chars();

    while let Some(character) = characters.next() {
        if character == '\\' {
            let escaped = characters.next().context("trailing release escape")?;

            if double_quoted && !matches!(escaped, '$' | '`' | '"' | '\\') {
                output.push('\\');
            }

            output.push(escaped);
        } else {
            ensure!(
                character != '"' && (double_quoted || character != '\''),
                "unexpected quote in release value"
            );

            output.push(character);
        }
    }

    Ok(output)
}

/// Applies systemd confext identity, scope, architecture and version rules.
fn compatible(extension: &Fields, host: &Fields) -> Result<(), Error> {
    let value = |key| {
        extension
            .get(key)
            .map(String::as_str)
            .filter(|value| !value.is_empty())
    };

    ensure!(value("CONFEXT_ID").is_some(), "missing CONFEXT_ID");
    ensure!(
        value("CONFEXT_SCOPE")
            .unwrap_or(DEFAULT_CONFEXT_SCOPE)
            .split_ascii_whitespace()
            .any(|scope| scope == "system"),
        "confext does not allow system scope"
    );

    if let Some(architecture) = value("ARCHITECTURE").filter(|value| *value != "_any") {
        let native = match env::consts::ARCH {
            "x86_64" => "x86-64",
            "aarch64" => "arm64",
            other => bail!("unsupported loader architecture {other}"),
        };

        ensure!(
            architecture == native,
            "confext architecture {architecture} differs from {native}"
        );
    }

    let host_id = host
        .get("ID")
        .filter(|value| !value.is_empty())
        .context("target OS has no ID")?;

    if value("ID") == Some("_any") {
        return Ok(());
    }

    ensure!(
        value("ID") == Some(host_id.as_str()),
        "confext OS ID mismatch: expected {host_id:?}, got {:?}",
        value("ID")
    );

    let host_value = |key| {
        host.get(key)
            .map(String::as_str)
            .filter(|value| !value.is_empty())
    };

    match (
        host_value("CONFEXT_LEVEL"),
        value("CONFEXT_LEVEL"),
        host_value("VERSION_ID"),
    ) {
        (Some(expected), Some(actual), _) => ensure!(
            expected == actual,
            "CONFEXT_LEVEL mismatch: expected {expected:?}, got {actual:?}"
        ),
        (_, _, Some(version)) => ensure!(
            value("VERSION_ID") == Some(version),
            "VERSION_ID mismatch: expected {version:?}, got {:?}",
            value("VERSION_ID")
        ),
        _ => {}
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{fs, os::unix::fs as unix_fs};

    use indoc::indoc;

    #[test]
    fn factory_metadata_cannot_resolve_to_the_initrd_or_another_root() {
        let root = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        fs::create_dir_all(root.path().join("usr/lib")).unwrap();
        fs::write(outside.path().join("os-release"), "ID=wrong").unwrap();
        unix_fs::symlink(
            outside.path().join("os-release"),
            root.path().join("usr/lib/os-release"),
        )
        .unwrap();

        assert!(host_release(root.path())
            .unwrap_err()
            .to_string()
            .contains("escapes"));
    }

    #[test]
    fn confext_lowerdirs_and_release_metadata_cannot_escape_the_image_mount() {
        let root = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let host = HostRelease(parse_release("ID=acl\nVERSION_ID=3.0").unwrap());
        unix_fs::symlink(outside.path(), root.path().join("etc")).unwrap();
        validate_confext(root.path(), "defaults", &host).unwrap_err();
        fs::remove_file(root.path().join("etc")).unwrap();
        fs::create_dir_all(root.path().join("etc/extension-release.d")).unwrap();
        fs::write(
            outside.path().join("release"),
            "ID=_any\nCONFEXT_ID=defaults",
        )
        .unwrap();

        unix_fs::symlink(
            outside.path().join("release"),
            root.path()
                .join("etc/extension-release.d/extension-release.defaults"),
        )
        .unwrap();

        validate_confext(root.path(), "defaults", &host).unwrap_err();
    }

    #[test]
    fn oversized_or_nul_release_metadata_is_rejected() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("release");
        fs::write(&path, "x".repeat(MAX_RELEASE_BYTES as usize + 1)).unwrap();
        read_release(&path).unwrap_err();
        parse_release("ID=acl\0garbage").unwrap_err();
    }

    #[test]
    fn release_values_are_data_not_shell() {
        let fields = parse_release(indoc! {r#"
            # Comment
            ID=old
            ID="acl"
            CONFEXT_ID='defaults'
            QUOTED="a\"b"
            LITERAL='$(not-executed)'
            PRETTY_NAME="Vendor's OS"
        "#})
        .unwrap();

        assert_eq!(fields["ID"], "acl");
        assert_eq!(fields["QUOTED"], "a\"b");
        assert_eq!(fields["LITERAL"], "$(not-executed)");
        assert_eq!(fields["PRETTY_NAME"], "Vendor's OS");
        parse_release("ID=\"unfinished").unwrap_err();
        parse_release("ID='a'\"b\"").unwrap_err();
    }

    #[test]
    fn compatibility_accepts_any_or_matching_version_or_level() {
        let host = parse_release("ID=acl\nVERSION_ID=3.0\nCONFEXT_LEVEL=7").unwrap();
        for release in [
            "ID=_any\nCONFEXT_ID=defaults",
            "ID=acl\nVERSION_ID=3.0\nCONFEXT_ID=defaults",
            "ID=acl\nVERSION_ID=other\nCONFEXT_LEVEL=7\nCONFEXT_ID=defaults",
        ] {
            compatible(&parse_release(release).unwrap(), &host).unwrap();
        }

        for release in [
            "ID=other\nVERSION_ID=3.0\nCONFEXT_ID=defaults",
            "ID=acl\nVERSION_ID=old\nCONFEXT_ID=defaults",
            "ID=acl\nVERSION_ID=3.0\nCONFEXT_LEVEL=8\nCONFEXT_ID=defaults",
            "ID=_any\nCONFEXT_ID=defaults\nCONFEXT_SCOPE=initrd",
            "ID=_any\nCONFEXT_ID=defaults\nARCHITECTURE=wrong",
            "ID=_any",
        ] {
            compatible(&parse_release(release).unwrap(), &host).unwrap_err();
        }
    }
}
