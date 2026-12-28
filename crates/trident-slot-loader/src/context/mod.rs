//! Boot-scoped configuration, paths and active-slot identity.

use std::path::{Path, PathBuf};

use anyhow::Error;

use crate::platform;

mod config;
mod slot;

pub(super) use config::{
    activation_from_environment, log_level_from_environment, recovery_from_environment,
    ConfextMode, LoaderPaths,
};

pub(super) use slot::ActiveSlot;

/// Immutable boot context shared by activation and recovery.
pub(super) struct LoaderContext {
    /// Validated initrd and host path views.
    paths: LoaderPaths,
    /// Slot selected by the kernel command line for this boot.
    active_slot: ActiveSlot,
}

impl LoaderContext {
    /// Loads one complete boot context.
    ///
    /// An absent optional store returns `Ok(None)` without requiring
    /// `acl.slot`. An existing store requires a valid active slot and its
    /// corresponding directory before returning `Some`.
    pub(super) fn load() -> Result<Option<Self>, Error> {
        let paths = LoaderPaths::from_environment()?;
        if !platform::directory_exists(paths.store())? {
            return Ok(None);
        }

        let context = Self {
            paths,
            active_slot: ActiveSlot::from_cmdline()?,
        };

        platform::directory(context.slot_dir())?;

        Ok(Some(context))
    }

    /// Constructs a context with an explicit active slot for tests.
    ///
    /// This bypasses kernel-command-line I/O while preserving the same
    /// immutable path/slot relationship used in production.
    #[cfg(test)]
    pub(super) fn new(paths: LoaderPaths, active_slot: ActiveSlot) -> Self {
        Self { paths, active_slot }
    }

    /// Returns the active slot selected for this boot.
    ///
    /// The value is validated once during context construction and is
    /// immutable for the context lifetime.
    pub(super) fn active_slot_name(&self) -> &'static str {
        self.active_slot.name()
    }

    /// Returns the persistent store path as visible from the initrd.
    ///
    /// This path is not slot-specific and is used by the absent-store check.
    pub(super) fn store(&self) -> &Path {
        self.paths.store()
    }

    /// Returns the persistent store path as visible after switching root.
    ///
    /// Native activation links use this view as their target prefix.
    pub(super) fn host_store(&self) -> &Path {
        self.paths.host_store()
    }

    /// Returns the ephemeral runtime root for links and handoff state.
    ///
    /// Callers must preserve unrelated entries beneath this shared root.
    pub(super) fn runtime(&self) -> &Path {
        self.paths.runtime()
    }

    /// Returns the mounted target OS root.
    ///
    /// Confext compatibility checks resolve factory metadata beneath it.
    pub(super) fn sysroot(&self) -> &Path {
        self.paths.sysroot()
    }

    /// Returns the active slot directory in the initrd store view.
    ///
    /// The active slot is already bound, so callers cannot accidentally
    /// combine these paths with another slot.
    pub(super) fn slot_dir(&self) -> PathBuf {
        self.store().join(self.active_slot.name())
    }

    /// Returns the root reserved for loader-owned confext mountpoints.
    ///
    /// Activation may create descendants but must not publish paths outside it.
    pub(super) fn mount_root(&self) -> PathBuf {
        self.runtime().join("trident-slot-loader/etc")
    }

    /// Returns the atomic Bootengine handoff path.
    ///
    /// Only syntactically loader-owned content may be replaced or removed.
    pub(super) fn lowerdirs(&self) -> PathBuf {
        self.runtime().join("trident-slot-loader/etc-lowerdirs")
    }
}
