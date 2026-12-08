//! Initrd entry point: configure diagnostics, select a command and delegate its workflow.

use std::process::ExitCode;

use anyhow::Error;
use log::info;

mod activation;
mod cli;
mod config;
mod diagnostics;
mod platform;
mod recovery;
mod slot;

use config::LoaderPaths;

const CMDLINE_PATH: &str = "/proc/cmdline";
const MAX_CMDLINE_BYTES: u64 = 64 * 1024;

/// Initializes diagnostics and converts the selected workflow result into a process status.
fn main() -> ExitCode {
    let result = config::log_level_from_environment()
        .and_then(diagnostics::init)
        .and_then(|_| run());

    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            diagnostics::report_failure(&error);
            ExitCode::FAILURE
        }
    }
}

/// Parses the command and delegates to activation or independent recovery.
fn run() -> Result<(), Error> {
    let command = cli::parse();
    let recover = command == cli::Command::Recover;

    let paths = diagnostics::run_phase("configuration", LoaderPaths::from_environment)?;
    info!(
        "event=command_start version={} recover={recover} store={} host_store={}",
        env!("CARGO_PKG_VERSION"),
        paths.store().display(),
        paths.host_store().display()
    );

    if !diagnostics::run_phase("store_lookup", || platform::directory_exists(paths.store()))? {
        info!("event=loader_noop reason=store_absent");
        return Ok(());
    }

    let slot = diagnostics::run_phase("slot_detection", || {
        slot::Slot::from_cmdline(&platform::read_bounded(CMDLINE_PATH, MAX_CMDLINE_BYTES)?)
    })?;

    let slot_dir = paths.slot_dir(slot);
    platform::directory(&slot_dir)?;
    info!("event=slot_selected slot={slot}");

    if recover {
        let enabled =
            diagnostics::run_phase("recovery_configuration", config::recovery_from_environment)?;

        diagnostics::run_phase("recovery", || {
            recovery::run(&slot_dir, enabled, &platform::System)
        })
    } else {
        let mode = diagnostics::run_phase(
            "activation_configuration",
            config::activation_from_environment,
        )?;

        info!(
            "event=configuration_ready slot={slot} confext_mode={mode} sysroot={} runtime={}",
            paths.sysroot().display(),
            paths.runtime().display()
        );

        activation::run(&paths, slot, mode, &platform::System)
    }
}
