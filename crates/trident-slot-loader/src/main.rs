//! Initrd entry point: configure diagnostics, select a command and delegate its workflow.

use std::{env, process::ExitCode};

use anyhow::{bail, Error};
use log::info;

mod activation;
mod config;
mod diagnostics;
mod platform;
mod recovery;

const CMDLINE_PATH: &str = "/proc/cmdline";
const MAX_CMDLINE_BYTES: u64 = 64 * 1024;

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

fn run() -> Result<(), Error> {
    let arguments: Vec<_> = env::args_os().skip(1).collect();
    let recover = match arguments.as_slice() {
        [] => false,
        [argument] if argument == "--recover" => true,
        [argument] if argument == "--help" => {
            println!("Usage: trident-slot-loader [--recover | --version | --help]");
            return Ok(());
        }
        [argument] if argument == "--version" => {
            println!("trident-slot-loader {}", env!("CARGO_PKG_VERSION"));
            return Ok(());
        }
        _ => bail!("expected no arguments, --recover, --version or --help"),
    };
    let paths = diagnostics::stage("configuration", config::Paths::from_environment)?;
    info!(
        "event=command_start version={} recover={recover} store={} host_store={}",
        env!("CARGO_PKG_VERSION"),
        paths.store().display(),
        paths.host_store().display()
    );
    if !diagnostics::stage("store_lookup", || platform::directory_exists(paths.store()))? {
        info!("event=loader_noop reason=store_absent");
        return Ok(());
    }
    let slot = diagnostics::stage("slot_detection", || {
        config::Slot::parse(&platform::read_bounded(CMDLINE_PATH, MAX_CMDLINE_BYTES)?)
    })?;
    let slot_dir = paths.slot_dir(slot);
    platform::directory(&slot_dir)?;
    info!("event=slot_selected slot={slot}");
    if recover {
        let enabled =
            diagnostics::stage("recovery_configuration", config::recovery_from_environment)?;
        diagnostics::stage("recovery", || {
            recovery::run(&slot_dir, enabled, &platform::System)
        })
    } else {
        let mode = diagnostics::stage(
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
