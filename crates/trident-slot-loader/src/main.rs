//! Initrd entry point: configure diagnostics, select a command and delegate its workflow.

use std::process::ExitCode;

use anyhow::Error;
use log::info;

mod activation;
mod cli;
mod context;
mod diagnostics;
mod platform;
mod recovery;

use context::{LoaderContext, LoaderPaths};

/// Initializes diagnostics and converts the selected workflow result into a process status.
fn main() -> ExitCode {
    let result = context::log_level_from_environment()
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

    let context = diagnostics::run_phase("slot_detection", || LoaderContext::from_cmdline(paths))?;
    platform::directory(context.slot_dir())?;
    info!("event=slot_selected slot={}", context.active_slot());

    if recover {
        let enabled =
            diagnostics::run_phase("recovery_configuration", context::recovery_from_environment)?;

        diagnostics::run_phase("recovery", || {
            recovery::run(&context, enabled, &platform::System)
        })
    } else {
        let mode = diagnostics::run_phase(
            "activation_configuration",
            context::activation_from_environment,
        )?;

        info!(
            "event=configuration_ready slot={} confext_mode={mode} sysroot={} runtime={}",
            context.active_slot(),
            context.sysroot().display(),
            context.runtime().display()
        );

        activation::run(&context, mode)
    }
}
