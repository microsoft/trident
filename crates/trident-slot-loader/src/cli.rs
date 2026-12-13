//! Command-line parsing kept separate from initrd workflow selection.

use clap::Parser;

/// Workflow selected by the command line.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Command {
    /// Prepare the selected slot for boot.
    Activate,
    /// Recover from a failed pending activation.
    Recover,
}

/// Minimal initrd command line; activation remains the default workflow.
#[derive(Debug, Parser)]
#[command(
    name = "trident-slot-loader",
    version,
    about = "Prepare an ACL extension slot during early boot"
)]
struct Args {
    /// Request recovery instead of preparing the selected slot.
    #[arg(long)]
    recover: bool,
}

/// Parses the process arguments and returns the selected workflow.
///
/// Activation is the default. Clap prints help, version, or parse errors and
/// exits before this function returns.
pub(super) fn parse() -> Command {
    if Args::parse().recover {
        Command::Recover
    } else {
        Command::Activate
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    use clap::error::ErrorKind;

    #[test]
    fn activation_is_default_and_recovery_is_explicit() {
        assert!(!Args::try_parse_from(["loader"]).unwrap().recover);
        assert!(
            Args::try_parse_from(["loader", "--recover"])
                .unwrap()
                .recover
        );
    }

    #[test]
    fn clap_owns_help_version_and_invalid_argument_handling() {
        for (argument, kind) in [
            ("--help", ErrorKind::DisplayHelp),
            ("--version", ErrorKind::DisplayVersion),
            ("invalid", ErrorKind::UnknownArgument),
        ] {
            assert_eq!(
                Args::try_parse_from(["loader", argument])
                    .unwrap_err()
                    .kind(),
                kind
            );
        }
    }
}
