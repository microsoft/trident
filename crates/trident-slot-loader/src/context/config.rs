//! Environment parsing and path derivation. This module performs no filesystem I/O.
//!
//! These settings are independent systemd environment variables, not a serialized
//! document. Explicit parsing preserves non-UTF8 errors and keeps recovery independent
//! from activation settings. Serde is reserved for the versioned JSON manifest.

use std::{
    env,
    ffi::OsString,
    path::{Component, Path, PathBuf},
};

use anyhow::{anyhow, ensure, Error};
use log::LevelFilter;
use strum_macros::{Display, EnumString};

use crate::constants::{
    config::LOADER_MODE_ACL,
    defaults::{LOG_LEVEL, REBOOT_ON_UPDATE_LOADER_ERROR as DEFAULT_REBOOT_ON_UPDATE_LOADER_ERROR},
    environment::{
        CONFEXT_MODE, LOADER_MODE, REBOOT_ON_UPDATE_LOADER_ERROR, TRIDENT_SLOT_LOADER_LOG_LEVEL,
        TRIDEN_SLOT_STORE,
    },
    paths::{DEFAULT_STORE, RUNTIME_ROOT, SYSROOT},
};

/// Confext activation belongs either to our writable-overlay preparation or to systemd, never both.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Display, EnumString)]
#[strum(serialize_all = "lowercase")]
pub(crate) enum ConfextMode {
    /// Retain read-only mounts and publish their /etc directories for Bootengine.
    Overlay,
    /// Publish native confext links; the loader must not mount these images.
    Systemd,
}

impl ConfextMode {
    /// Parses one explicit confext backend without fallback.
    fn parse(value: &str) -> Result<Self, Error> {
        value.parse().map_err(|_| {
            anyhow!("unsupported {CONFEXT_MODE} {value:?}; expected overlay or systemd")
        })
    }
}

/// Keeps initrd access paths distinct from the host paths stored in native symlinks.
pub(crate) struct LoaderPaths {
    /// Root of the mounted target OS.
    sysroot: PathBuf,
    /// Ephemeral initrd runtime root.
    runtime: PathBuf,
    /// Store path as seen after switching root.
    host_store: PathBuf,
    /// Store path as seen from the initrd.
    store: PathBuf,
}

impl LoaderPaths {
    /// Builds the standard initrd path set.
    ///
    /// `TRIDEN_SLOT_STORE` may override the host-visible store path. All path
    /// validation remains identical to [`LoaderPaths::new`].
    pub(crate) fn from_environment() -> Result<Self, Error> {
        let store = env::var_os(TRIDEN_SLOT_STORE).unwrap_or_else(|| DEFAULT_STORE.into());
        Self::new(SYSROOT.into(), RUNTIME_ROOT.into(), store.into())
    }

    /// Validates roots and derives the initrd view of the persistent store.
    ///
    /// Every input must be an absolute, non-root path containing only normal
    /// components. This function derives paths only and performs no I/O.
    pub(crate) fn new(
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
    pub(crate) fn store(&self) -> &Path {
        &self.store
    }

    /// Returns the same persistent store path as visible after switching root.
    ///
    /// Use this form only for native symlink targets, not initrd file access.
    pub(crate) fn host_store(&self) -> &Path {
        &self.host_store
    }

    /// Returns the ephemeral runtime root used for links and handoff state.
    ///
    /// Callers must preserve unrelated entries beneath this shared root.
    pub(crate) fn runtime(&self) -> &Path {
        &self.runtime
    }

    /// Returns the mounted target OS root.
    ///
    /// The path is validated but its mount and contents remain caller requirements.
    pub(crate) fn sysroot(&self) -> &Path {
        &self.sysroot
    }
}

/// Reads and validates activation-only environment settings.
///
/// Call this only for the activation workflow. Invalid values fail explicitly;
/// they never select a different backend.
pub(crate) fn activation_from_environment() -> Result<ConfextMode, Error> {
    activation(&|name| env::var_os(name))
}

/// Reads and validates the recovery toggle.
///
/// This deliberately ignores all activation settings so malformed activation
/// configuration cannot suppress marker-gated recovery.
pub(crate) fn recovery_from_environment() -> Result<bool, Error> {
    recovery(&|name| env::var_os(name))
}

/// Reads the console log level before logger initialization.
///
/// Missing values default to `info`; non-UTF8 or unknown levels fail startup.
pub(crate) fn log_level_from_environment() -> Result<LevelFilter, Error> {
    setting(
        &|name| env::var_os(name),
        TRIDENT_SLOT_LOADER_LOG_LEVEL,
        LOG_LEVEL,
    )?
    .parse()
    .map_err(|error| anyhow!("invalid {TRIDENT_SLOT_LOADER_LOG_LEVEL}: {error}"))
}

/// Parses activation settings from an injectable environment reader.
fn activation(environment: &impl Fn(&str) -> Option<OsString>) -> Result<ConfextMode, Error> {
    let mode = setting(environment, LOADER_MODE, LOADER_MODE_ACL)?;
    ensure!(
        mode == LOADER_MODE_ACL,
        "unsupported {LOADER_MODE} {mode:?}; expected {LOADER_MODE_ACL}"
    );

    ConfextMode::parse(&setting(environment, CONFEXT_MODE, "overlay")?)
}

/// Parses the recovery toggle from an injectable environment reader.
fn recovery(environment: &impl Fn(&str) -> Option<OsString>) -> Result<bool, Error> {
    let value = setting(
        environment,
        REBOOT_ON_UPDATE_LOADER_ERROR,
        DEFAULT_REBOOT_ON_UPDATE_LOADER_ERROR,
    )?;

    value.parse().map_err(|_| {
        anyhow!("invalid {REBOOT_ON_UPDATE_LOADER_ERROR} {value:?}; expected a Boolean")
    })
}

/// Reads one UTF-8 setting or returns its explicit default.
fn setting(
    environment: &impl Fn(&str) -> Option<OsString>,
    name: &str,
    default: impl ToString,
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
            (CONFEXT_MODE, "systemd"),
            (REBOOT_ON_UPDATE_LOADER_ERROR, "false"),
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
        assert!(recovery(&|name| { (name == CONFEXT_MODE).then(|| "invalid".into()) }).unwrap());
    }

    #[test]
    fn one_store_path_produces_distinct_initrd_and_host_views() {
        let paths =
            LoaderPaths::new("/sysroot".into(), "/run".into(), DEFAULT_STORE.into()).unwrap();
        assert_eq!(paths.store(), Path::new("/sysroot/var/lib/aclslot"));
        assert_eq!(paths.host_store(), Path::new(DEFAULT_STORE));
        for invalid in ["relative", "/", "/var/../etc"] {
            assert!(LoaderPaths::new("/sysroot".into(), "/run".into(), invalid.into()).is_err());
        }
    }
}
