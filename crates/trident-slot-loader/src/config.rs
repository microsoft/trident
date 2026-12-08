//! Environment parsing and path derivation. This module performs no filesystem I/O.
//!
//! These settings are independent systemd environment variables, not a serialized
//! document. Explicit parsing preserves non-UTF8 errors and keeps recovery independent
//! from activation settings. Serde is reserved for the versioned JSON manifest.

use std::{
    env,
    ffi::OsString,
    fmt,
    path::{Component, Path, PathBuf},
};

use anyhow::{anyhow, bail, ensure, Error};
use log::LevelFilter;

const DEFAULT_STORE: &str = "/var/lib/aclslot";
const SYSROOT: &str = "/sysroot";
const RUNTIME_ROOT: &str = "/run";

/// Confext activation belongs either to our writable-overlay preparation or to systemd, never both.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum ConfextMode {
    /// Retain read-only mounts and publish their /etc directories for Bootengine.
    Overlay,
    /// Publish native confext links; the loader must not mount these images.
    Systemd,
}

impl ConfextMode {
    /// Parses one explicit confext backend without fallback.
    fn parse(value: &str) -> Result<Self, Error> {
        match value {
            "overlay" => Ok(Self::Overlay),
            "systemd" => Ok(Self::Systemd),
            _ => bail!("unsupported CONFEXT_MODE {value:?}; expected overlay or systemd"),
        }
    }
}

impl fmt::Display for ConfextMode {
    /// Formats the environment value accepted by [`ConfextMode::parse`].
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::Overlay => "overlay",
            Self::Systemd => "systemd",
        })
    }
}

/// Slot selected by the bootloader kernel command line.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Slot {
    A,
    B,
}

impl Slot {
    /// Selects one slot from a complete kernel command line.
    ///
    /// Exactly one `acl.slot=a|b` argument is required. Missing, unsupported,
    /// or duplicate values fail rather than choosing a fallback slot.
    pub(super) fn parse(cmdline: &str) -> Result<Self, Error> {
        let mut values = cmdline
            .split_ascii_whitespace()
            .filter_map(|word| word.strip_prefix("acl.slot="));
        let slot = match values.next() {
            Some("a") => Self::A,
            Some("b") => Self::B,
            other => bail!("missing or invalid acl.slot: {other:?}"),
        };

        ensure!(values.next().is_none(), "duplicate acl.slot");
        Ok(slot)
    }

    /// Returns the stable directory component used by the slot store.
    ///
    /// The value is already validated and is safe to append to owned paths.
    pub(super) fn name(self) -> &'static str {
        match self {
            Self::A => "a",
            Self::B => "b",
        }
    }
}

impl fmt::Display for Slot {
    /// Formats the stable lowercase slot name.
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(self.name())
    }
}

/// Keeps initrd access paths distinct from the host paths stored in native symlinks.
pub(super) struct Paths {
    /// Root of the mounted target OS.
    sysroot: PathBuf,
    /// Ephemeral initrd runtime root.
    runtime: PathBuf,
    /// Store path as seen after switching root.
    host_store: PathBuf,
    /// Store path as seen from the initrd.
    store: PathBuf,
}

impl Paths {
    /// Builds the standard initrd path set.
    ///
    /// `TRIDEN_SLOT_STORE` may override the host-visible store path. All path
    /// validation remains identical to [`Paths::new`].
    pub(super) fn from_environment() -> Result<Self, Error> {
        let store = env::var_os("TRIDEN_SLOT_STORE").unwrap_or_else(|| DEFAULT_STORE.into());
        Self::new(SYSROOT.into(), RUNTIME_ROOT.into(), store.into())
    }

    /// Validates roots and derives the initrd view of the persistent store.
    ///
    /// Every input must be an absolute, non-root path containing only normal
    /// components. This function derives paths only and performs no I/O.
    pub(super) fn new(
        sysroot: PathBuf,
        runtime: PathBuf,
        host_store: PathBuf,
    ) -> Result<Self, Error> {
        for path in [&sysroot, &runtime, &host_store] {
            ensure!(
                path.is_absolute()
                    && path != Path::new("/")
                    && path
                        .components()
                        .skip(1)
                        .all(|part| matches!(part, Component::Normal(_))),
                "expected a non-root absolute path without parent traversal: {}",
                path.display()
            );
        }

        let store = sysroot.join(host_store.strip_prefix("/")?);
        Ok(Self {
            sysroot,
            runtime,
            host_store,
            store,
        })
    }

    /// Returns the persistent store path as visible from the initrd.
    ///
    /// Use this path for reads and marker updates before switching root.
    pub(super) fn store(&self) -> &Path {
        &self.store
    }

    /// Returns the same persistent store path as visible after switching root.
    ///
    /// Use this form only for native symlink targets, not initrd file access.
    pub(super) fn host_store(&self) -> &Path {
        &self.host_store
    }

    /// Returns the ephemeral runtime root used for links and handoff state.
    ///
    /// Callers must preserve unrelated entries beneath this shared root.
    pub(super) fn runtime(&self) -> &Path {
        &self.runtime
    }

    /// Returns the mounted target OS root.
    ///
    /// The path is validated but its mount and contents remain caller requirements.
    pub(super) fn sysroot(&self) -> &Path {
        &self.sysroot
    }

    /// Returns the selected slot directory in the initrd store view.
    ///
    /// The path is derived only; callers must separately require the directory.
    pub(super) fn slot_dir(&self, slot: Slot) -> PathBuf {
        self.store.join(slot.name())
    }

    /// Returns the root reserved for loader-owned confext mountpoints.
    ///
    /// Activation may create descendants but must not publish paths outside it.
    pub(super) fn mount_root(&self) -> PathBuf {
        self.runtime.join("trident-slot-loader/etc")
    }

    /// Returns the atomic Bootengine handoff path.
    ///
    /// Only syntactically loader-owned content may be replaced or removed.
    pub(super) fn lowerdirs(&self) -> PathBuf {
        self.runtime.join("trident-slot-loader/etc-lowerdirs")
    }
}

/// Reads and validates activation-only environment settings.
///
/// Call this only for the activation workflow. Invalid values fail explicitly;
/// they never select a different backend.
pub(super) fn activation_from_environment() -> Result<ConfextMode, Error> {
    activation(&|name| env::var_os(name))
}

/// Reads and validates the recovery toggle.
///
/// This deliberately ignores all activation settings so malformed activation
/// configuration cannot suppress marker-gated recovery.
pub(super) fn recovery_from_environment() -> Result<bool, Error> {
    recovery(&|name| env::var_os(name))
}

/// Reads the console log level before logger initialization.
///
/// Missing values default to `info`; non-UTF8 or unknown levels fail startup.
pub(super) fn log_level_from_environment() -> Result<LevelFilter, Error> {
    setting(
        &|name| env::var_os(name),
        "TRIDENT_SLOT_LOADER_LOG_LEVEL",
        "info",
    )?
    .parse()
    .map_err(|error| anyhow!("invalid TRIDENT_SLOT_LOADER_LOG_LEVEL: {error}"))
}

/// Parses activation settings from an injectable environment reader.
fn activation(environment: &impl Fn(&str) -> Option<OsString>) -> Result<ConfextMode, Error> {
    let mode = setting(environment, "LOADER_MODE", "acl")?;
    ensure!(
        mode == "acl",
        "unsupported LOADER_MODE {mode:?}; expected acl"
    );

    ConfextMode::parse(&setting(environment, "CONFEXT_MODE", "overlay")?)
}

/// Parses the recovery toggle from an injectable environment reader.
fn recovery(environment: &impl Fn(&str) -> Option<OsString>) -> Result<bool, Error> {
    match setting(environment, "REBOOT_ON_UPDATE_LOADER_ERROR", "true")?.as_str() {
        "true" => Ok(true),
        "false" => Ok(false),
        other => bail!("invalid REBOOT_ON_UPDATE_LOADER_ERROR {other:?}; expected true or false"),
    }
}

/// Reads one UTF-8 setting or returns its explicit default.
fn setting(
    environment: &impl Fn(&str) -> Option<OsString>,
    name: &str,
    default: &str,
) -> Result<String, Error> {
    environment(name).map_or_else(
        || Ok(default.to_string()),
        |value| {
            value
                .into_string()
                .map_err(|value| anyhow!("{name} is not UTF-8: {value:?}"))
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{collections::HashMap, os::unix::ffi::OsStringExt};

    #[test]
    fn modes_are_typed_and_invalid_values_do_not_fall_back() {
        assert_eq!(activation(&|_| None).unwrap(), ConfextMode::Overlay);
        assert!(recovery(&|_| None).unwrap());
        let values = HashMap::from([
            ("CONFEXT_MODE", "systemd"),
            ("REBOOT_ON_UPDATE_LOADER_ERROR", "false"),
        ]);
        let environment = |name: &str| values.get(name).map(OsString::from);
        assert_eq!(activation(&environment).unwrap(), ConfextMode::Systemd);
        assert!(!recovery(&environment).unwrap());
        activation(&|_| Some("invalid".into())).unwrap_err();
        recovery(&|_| Some("invalid".into())).unwrap_err();
        activation(&|_| Some(OsString::from_vec(vec![0xff]))).unwrap_err();
    }

    #[test]
    fn recovery_does_not_depend_on_activation_settings() {
        assert!(recovery(&|name| { (name == "CONFEXT_MODE").then(|| "invalid".into()) }).unwrap());
    }

    #[test]
    fn one_store_path_produces_distinct_initrd_and_host_views() {
        let paths = Paths::new("/sysroot".into(), "/run".into(), DEFAULT_STORE.into()).unwrap();
        assert_eq!(paths.store(), Path::new("/sysroot/var/lib/aclslot"));
        assert_eq!(paths.host_store(), Path::new(DEFAULT_STORE));
        for invalid in ["relative", "/", "/var/../etc"] {
            assert!(Paths::new("/sysroot".into(), "/run".into(), invalid.into()).is_err());
        }
    }

    #[test]
    fn slot_is_explicit_and_unambiguous() {
        assert_eq!(Slot::parse("quiet acl.slot=a").unwrap(), Slot::A);
        assert_eq!(Slot::parse("acl.slot=b console=tty0").unwrap(), Slot::B);
        for invalid in [
            "",
            "acl.slot=A",
            "acl.slot=c",
            "acl.slot=a acl.slot=a",
            "acl.slot=a acl.slot=b",
        ] {
            Slot::parse(invalid).unwrap_err();
        }
    }
}
