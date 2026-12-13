//! Console-first diagnostics with journald priority prefixes and monotonic phase timing.

use std::{
    io::{self, Write},
    time::Instant,
};

use anyhow::{anyhow, Context, Error};
use log::{error, info, log_enabled, Level, LevelFilter, Log, Metadata, Record};

const DEBUG_PRIORITY: u8 = 7;
const ERROR_PRIORITY: u8 = 3;
const INFO_PRIORITY: u8 = 6;
const WARNING_PRIORITY: u8 = 4;

/// Minimal console logger suitable before journald is available.
struct Stderr;

impl Log for Stderr {
    /// Applies the process-wide maximum log level.
    fn enabled(&self, metadata: &Metadata) -> bool {
        metadata.level() <= log::max_level()
    }

    /// Writes one escaped priority-prefixed record without panicking on I/O failure.
    fn log(&self, record: &Record) {
        // Logging must not panic while reporting an initrd failure.
        let _ = writeln!(io::stderr().lock(), "{}", format_record(record));
    }

    /// Performs no flush because each record writes directly to locked stderr.
    fn flush(&self) {}
}

/// Installs the process-wide console logger.
///
/// This must be called once before workflow logging. Repeated initialization
/// fails instead of replacing another process logger.
pub(super) fn init(level: LevelFilter) -> Result<(), Error> {
    log::set_logger(&Stderr).map_err(|error| anyhow!("initializing logger: {error}"))?;
    log::set_max_level(level);
    Ok(())
}

/// Adds the journald priority prefix expected on the console.
fn format_record(record: &Record) -> String {
    format_line(record.level(), &record.args().to_string())
}

/// Escapes line breaks so one event cannot forge another console record.
fn format_line(level: Level, message: &str) -> String {
    let priority = match level {
        Level::Error => ERROR_PRIORITY,
        Level::Warn => WARNING_PRIORITY,
        Level::Info => INFO_PRIORITY,
        Level::Debug | Level::Trace => DEBUG_PRIORITY,
    };

    let message = message.replace('\r', "\\r").replace('\n', "\\n");
    format!("<{priority}>trident-slot-loader: {message}")
}

/// Reports one fatal workflow error.
///
/// The configured logger is preferred. If logger setup failed or error logging
/// is disabled, the same escaped record is written directly to stderr.
pub(super) fn report_failure(error: &Error) {
    if log_enabled!(Level::Error) {
        error!("event=command_failed error={error:#}");
    } else {
        let _ = writeln!(
            io::stderr().lock(),
            "{}",
            format_line(
                Level::Error,
                &format!("event=command_failed error={error:#}")
            )
        );
    }
}

/// Runs one named phase with timing and error context.
///
/// A start record is emitted before invoking `operation`, so a stuck phase is
/// visible even if systemd times out the unit. Success and failure preserve the
/// operation result while adding the phase name to errors.
pub(super) fn run_phase<T>(
    name: &str,
    operation: impl FnOnce() -> Result<T, Error>,
) -> Result<T, Error> {
    let start = Instant::now();
    info!("event=phase_start phase={name}");

    let result = operation();
    let elapsed = start.elapsed().as_millis();

    match &result {
        Ok(_) => info!("event=phase_complete phase={name} elapsed_ms={elapsed}"),
        Err(_) => error!("event=phase_failed phase={name} elapsed_ms={elapsed}"),
    }

    result.with_context(|| format!("phase={name}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn console_records_keep_priority_and_cannot_inject_another_log_line() {
        let record = Record::builder()
            .level(Level::Error)
            .args(format_args!("event=failure\nforged"))
            .build();

        assert_eq!(
            format_record(&record),
            "<3>trident-slot-loader: event=failure\\nforged"
        );
    }

    #[test]
    fn failing_phases_preserve_the_original_error_and_add_the_phase() {
        let error = run_phase("mount", || -> Result<(), Error> {
            Err(anyhow!("image read failed"))
        })
        .unwrap_err();

        assert_eq!(format!("{error:#}"), "phase=mount: image read failed");
    }
}
