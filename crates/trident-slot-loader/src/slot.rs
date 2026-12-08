//! Boot slot identity and kernel-command-line selection.

use anyhow::{anyhow, ensure, Error};
use strum_macros::{Display, EnumString, IntoStaticStr};

/// Slot selected by the bootloader kernel command line.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Display, EnumString, IntoStaticStr)]
#[strum(serialize_all = "lowercase")]
pub(super) enum Slot {
    A,
    B,
}

impl Slot {
    /// Selects one slot from a complete kernel command line.
    ///
    /// Exactly one `acl.slot=a|b` argument is required. Missing, unsupported,
    /// or duplicate values fail rather than choosing a fallback slot.
    pub(super) fn from_cmdline(cmdline: &str) -> Result<Self, Error> {
        let mut values = cmdline
            .split_ascii_whitespace()
            .filter_map(|word| word.strip_prefix("acl.slot="));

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
    pub(super) fn name(self) -> &'static str {
        self.into()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slot_is_explicit_and_unambiguous() {
        assert_eq!(Slot::from_cmdline("quiet acl.slot=a").unwrap(), Slot::A);
        assert_eq!(
            Slot::from_cmdline("acl.slot=b console=tty0").unwrap(),
            Slot::B
        );

        for invalid in [
            "",
            "acl.slot=A",
            "acl.slot=c",
            "acl.slot=a acl.slot=a",
            "acl.slot=a acl.slot=b",
        ] {
            Slot::from_cmdline(invalid).unwrap_err();
        }
    }
}
