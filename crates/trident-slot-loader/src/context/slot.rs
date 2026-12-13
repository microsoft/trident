//! Boot slot identity and kernel-command-line selection.

use std::fs;

use anyhow::{anyhow, ensure, Context, Error};
use strum_macros::{Display, EnumString, IntoStaticStr};

use crate::constants::{config::ACL_SLOT_PREFIX, paths::CMDLINE_PATH};

/// Slot selected by the bootloader kernel command line.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Display, EnumString, IntoStaticStr)]
#[strum(serialize_all = "lowercase")]
pub(crate) enum ActiveSlot {
    A,
    B,
}

impl ActiveSlot {
    /// Reads the kernel command line and selects the active slot.
    ///
    /// `/proc/cmdline` must be readable UTF-8 containing exactly one
    /// `acl.slot=a|b` argument. Missing, unsupported, or duplicate values fail
    /// rather than choosing a fallback slot.
    pub(crate) fn from_cmdline() -> Result<Self, Error> {
        let cmdline = fs::read_to_string(CMDLINE_PATH).context("reading kernel command line")?;

        Self::from_cmdline_contents(&cmdline)
    }

    /// Selects one active slot from complete kernel-command-line contents.
    fn from_cmdline_contents(cmdline: &str) -> Result<Self, Error> {
        let mut values = cmdline
            .split_ascii_whitespace()
            .filter_map(|word| word.strip_prefix(ACL_SLOT_PREFIX));

        let value = values.next();
        let slot = value
            .and_then(|value| value.parse().ok())
            .ok_or_else(|| anyhow!("missing or invalid acl.slot: {value:?}"))?;

        ensure!(values.next().is_none(), "duplicate acl.slot");
        Ok(slot)
    }

    /// Returns the stable directory component used by the slot store.
    ///
    /// The value is already validated and is safe to append to owned paths.
    pub(crate) fn name(self) -> &'static str {
        self.into()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slot_is_explicit_and_unambiguous() {
        assert_eq!(
            ActiveSlot::from_cmdline_contents("quiet acl.slot=a").unwrap(),
            ActiveSlot::A
        );

        assert_eq!(
            ActiveSlot::from_cmdline_contents("acl.slot=b console=tty0").unwrap(),
            ActiveSlot::B
        );

        for invalid in [
            "",
            "acl.slot=A",
            "acl.slot=c",
            "acl.slot=a acl.slot=a",
            "acl.slot=a acl.slot=b",
        ] {
            ActiveSlot::from_cmdline_contents(invalid).unwrap_err();
        }
    }
}
