//! Initrd entry point: configure diagnostics, select a command and delegate its workflow.

use std::process::ExitCode;

use anyhow::Error;
use log::info;

mod activation;
mod cli;
mod constants;
mod context;
mod diagnostics;
mod platform;
mod recovery;

use context::LoaderContext;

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

    let Some(context) = diagnostics::run_phase("context_loading", LoaderContext::load)? else {
        info!("event=loader_noop reason=store_absent");
        return Ok(());
    };

    info!(
        "event=command_start version={} recover={recover} store={} host_store={}",
        env!("CARGO_PKG_VERSION"),
        context.store().display(),
        context.host_store().display()
    );

    info!("event=slot_selected slot={}", context.active_slot_name());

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
            context.active_slot_name(),
            context.sysroot().display(),
            context.runtime().display()
        );

        activation::run(&context, mode)
    }
}
