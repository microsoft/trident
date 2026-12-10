//! Development-only servicing replay; no live client, systemd or disk operations.

use std::{time::Instant, vec::IntoIter};

use anyhow::{bail, Context, Error};
use clap::ValueEnum;
use log::Level;

use trident_client::{
    Completion, LogLevel, LogRecord, RebootDisposition, RemoteError, RemoteErrorCategory,
    ServicingEvent, ServicingKind,
};

use crate::{
    client::Event,
    config::SerialVerbosity,
    diagnostics::{self, Record},
    engine::{Command, State, Update},
};

/// Real VM log excerpts plus command-trace samples, with machine-specific values removed.
const LOG_SAMPLE: &str = include_str!("logs.json");

/// Selects the final servicing result after the same sample log stream.
#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
pub(crate) enum Scenario {
    Success,
    Error,
}

/// Owns simulated servicing state, using the same transitions as the live engine.
pub(crate) struct Replay {
    /// State observed by the preview, never a live servicing controller.
    state: State,
    /// Remaining sample events for this run.
    pending: IntoIter<Event>,
    /// False once all sample events have been presented.
    active: bool,
    /// Reused when source entry or Retry restarts the sample.
    scenario: Scenario,
}

impl Replay {
    /// Loads sample data without opening a terminal or starting live installer setup.
    pub(crate) fn new(scenario: Scenario) -> Result<Self, Error> {
        Ok(Self {
            state: State::new(),
            pending: replay(scenario)?,
            active: true,
            scenario,
        })
    }

    /// Exposes the same read-only state contract used by the live frontend.
    pub(crate) fn state(&self) -> &State {
        &self.state
    }

    /// Indicates whether more sample events are being replayed.
    pub(crate) fn active(&self) -> bool {
        self.active
    }

    /// Applies one sample through real redaction and servicing-state interpretation.
    pub(crate) fn next(&mut self) -> Option<Record> {
        match self.pending.next() {
            Some(event) => Some(self.state.event(diagnostics::redact_event(event))),
            None => {
                self.active = false;
                None
            }
        }
    }

    /// Recovery sources restart the sample; machine actions only produce a notice.
    /// `details_visible` keeps notices in the recovery page's existing details panel.
    pub(crate) fn command(
        &mut self,
        command: Command,
        details_visible: bool,
    ) -> Result<Update, Error> {
        let event = match command {
            Command::Start(_) | Command::Retry if !self.active => {
                self.pending = replay(self.scenario)?;
                self.active = true;
                self.state.started = Instant::now();
                return Ok(Update::AttemptStarted);
            }
            Command::Start(_) | Command::Retry => Event::InstallerLog {
                level: Level::Warn,
                message: "UI PREVIEW: wait for the current replay to finish".into(),
            },
            Command::InvalidInput(details) => Event::Error {
                details,
                uncertain: false,
            },
            Command::Shell | Command::Reboot | Command::Poweroff => {
                let action = if matches!(command, Command::Reboot | Command::Poweroff)
                    && !self.state.can_power(self.active)
                {
                    "BlockedPower".into()
                } else {
                    format!("{command:?}")
                };
                let message = format!("UI PREVIEW: {action} is simulated");
                self.state.source = format!("{message} - Q: quit");
                if details_visible {
                    self.state.details = message.clone();
                }
                Event::InstallerLog {
                    level: Level::Info,
                    message,
                }
            }
        };
        Ok(Update::Record(
            self.state.event(diagnostics::redact_event(event)),
        ))
    }
}

/// Builds the same domain events produced by the live gRPC worker.
fn replay(scenario: Scenario) -> Result<IntoIter<Event>, Error> {
    let mut events = vec![
        Event::Prepared {
            description: format!("UI PREVIEW ({scenario:?}) - Q: quit"),
            reboot: false,
            serial_verbosity: SerialVerbosity::Debug,
        },
        Event::Response(ServicingEvent::Started { timestamp: None }),
    ];
    let records: Vec<(String, String)> =
        serde_json::from_str(LOG_SAMPLE).context("Invalid UI preview log sample")?;
    for (level, message) in records {
        let level = match level.as_str() {
            "trace" => LogLevel::Trace,
            "debug" => LogLevel::Debug,
            "info" => LogLevel::Info,
            "warn" => LogLevel::Warn,
            other => bail!("Unsupported UI preview log level '{other}'"),
        };
        events.push(Event::Response(ServicingEvent::Log(LogRecord {
            timestamp: None,
            level,
            message,
            module: String::new(),
            target: String::new(),
            location: None,
        })));
    }
    let completed = match scenario {
        Scenario::Success => Ok(Completion {
            reboot: RebootDisposition::Required,
            servicing_kind: Some(ServicingKind::CleanInstall),
            image_hash: None,
        }),
        Scenario::Error => Err(RemoteError {
            category: RemoteErrorCategory::Servicing,
            subkind: "write-netplan-config".into(),
            message: concat!(
                "Trident failed due to a servicing error\n\nContext:\n",
                "    0: Failed to execute a clean install\n",
                "    1: Failed to execute in chroot\n",
                "    2: Step 'Configure' failed for subsystem 'network'\n",
                "    3: Failed to write Netplan config\n",
                "    4: Failed to open Netplan configuration file /etc/netplan/99-trident.yaml\n",
                "    5: No such file or directory (os error 2)"
            )
            .into(),
            error_message: "Failed to write Netplan config".into(),
            location: None,
        }),
    };
    events.push(Event::Response(ServicingEvent::Completed(completed)));
    Ok(events.into_iter())
}
