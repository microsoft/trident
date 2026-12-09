//! Stable high-level names shared across loader workflows.

/// Configurable systemd environment variables.
pub(crate) mod environment {
    /// Selects native or loader-managed confext activation.
    pub(crate) const CONFEXT_MODE: &str = "CONFEXT_MODE";
    /// Selects the supported loader implementation.
    pub(crate) const LOADER_MODE: &str = "LOADER_MODE";
    /// Enables marker-gated reboot after loader failure.
    pub(crate) const REBOOT_ON_UPDATE_LOADER_ERROR: &str = "REBOOT_ON_UPDATE_LOADER_ERROR";
    /// Controls console diagnostic verbosity.
    pub(crate) const TRIDENT_SLOT_LOADER_LOG_LEVEL: &str = "TRIDENT_SLOT_LOADER_LOG_LEVEL";
    /// Overrides the persistent slot store path.
    pub(crate) const TRIDEN_SLOT_STORE: &str = "TRIDEN_SLOT_STORE";
}

/// Stable filesystem roots used by the loader contract.
pub(crate) mod paths {
    /// Default persistent slot store path on the target OS.
    pub(crate) const DEFAULT_STORE: &str = "/var/lib/aclslot";
    /// Ephemeral runtime root used during initrd boot.
    pub(crate) const RUNTIME_ROOT: &str = "/run";
    /// Mounted target OS root visible from the initrd.
    pub(crate) const SYSROOT: &str = "/sysroot";
}

/// Versioned manifest filename stored in each slot directory.
pub(crate) const SLOT_LOADER_MANIFEST_FILENAME: &str = "slot-loader.json";
