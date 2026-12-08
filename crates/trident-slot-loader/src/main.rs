//! Initrd entry point: configure diagnostics, select a command and delegate its workflow.

use std::{fs, process::ExitCode};

use anyhow::{Context, Error};
use log::info;

mod activation;
mod cli;
mod config;
mod diagnostics;
mod platform;
mod recovery;
mod slot;

use config::LoaderPaths;
use slot::Slot;

const CMDLINE_PATH: &str = "/proc/cmdline";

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
        let cmdline = fs::read_to_string(CMDLINE_PATH).context("reading kernel command line")?;

        Slot::from_cmdline(&cmdline)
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
