//! Terminal presentation for the development-only replay.

use std::{
    io::{self, IsTerminal},
    time::{Duration, Instant},
};

use anyhow::{ensure, Error};
use crossterm::event::{self, Event as TerminalEvent, KeyCode, KeyEventKind};
use tokio::{signal, time};

use crate::{
    engine::{Command, Update},
    preview::{Replay, Scenario},
};

use super::{
    model::{Model, Screen},
    render, Display,
};

/// Match the live console's refresh rate without coupling its controller to preview timing.
const FRAME_INTERVAL: Duration = Duration::from_millis(100);
/// Drain pasted input without starving replay updates.
const INPUT_EVENTS_PER_FRAME: usize = 256;
/// Keep replay slow enough to change verbosity while messages are arriving.
const RECORD_INTERVAL: Duration = Duration::from_millis(150);

/// Runs on the caller's terminal; Q exits without starting any live installer setup.
pub(crate) async fn run(scenario: Scenario) -> Result<(), Error> {
    ensure!(
        io::stdin().is_terminal() && io::stdout().is_terminal(),
        "--ui-preview requires an interactive terminal"
    );
    let mut model = Model::new();
    let mut replay = Replay::new(scenario)?;
    let mut next_record = Instant::now();
    let mut display = Display::new(false)?;
    loop {
        if replay.active() && Instant::now() >= next_record {
            if let Some(record) = replay.next() {
                model.update(replay.state(), Update::Record(record));
            }
            next_record = Instant::now() + RECORD_INTERVAL;
        }
        display
            .terminal
            .draw(|frame| render::render(frame, &model))?;
        for _ in 0..INPUT_EVENTS_PER_FRAME {
            if !event::poll(Duration::ZERO)? {
                break;
            }
            let TerminalEvent::Key(key) = event::read()? else {
                continue;
            };
            if !matches!(key.kind, KeyEventKind::Press | KeyEventKind::Repeat) {
                continue;
            }
            if !model.verbosity_open
                && !matches!(model.screen, Screen::StreamUrl | Screen::HostConfigUrl)
                && matches!(key.code, KeyCode::Char('q' | 'Q'))
            {
                return Ok(());
            }
            if let Some(action) = model.key(key, replay.active()) {
                handle_action(&mut model, action, &mut replay)?;
            }
        }
        tokio::select! {
            _ = time::sleep(FRAME_INTERVAL) => {}
            result = signal::ctrl_c() => {
                result?;
                return Ok(());
            }
        }
    }
}

/// Translates a simulated controller update into the same presentation used for live events.
fn handle_action(model: &mut Model, action: Command, replay: &mut Replay) -> Result<(), Error> {
    let update = replay.command(action, model.screen == Screen::Recovery)?;
    model.update(replay.state(), update);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use crossterm::event::{KeyEvent, KeyModifiers};
    use log::LevelFilter;
    use ratatui::{backend::TestBackend, Terminal};

    /// Exercise the live verbosity picker rather than setting its filter directly.
    fn verbosity(model: &mut Model, digit: char) {
        for code in [KeyCode::Char('v'), KeyCode::Char(digit), KeyCode::Enter] {
            model.key(KeyEvent::new(code, KeyModifiers::NONE), true);
        }
    }

    /// Sample completions use the real model without enabling automatic machine actions.
    #[test]
    fn replay_reaches_both_results_without_scheduling_reboot() {
        for (scenario, screen) in [
            (Scenario::Success, Screen::Success),
            (Scenario::Error, Screen::Error),
        ] {
            let mut model = Model::new();
            let mut replay = Replay::new(scenario).unwrap();
            while let Some(record) = replay.next() {
                model.update(replay.state(), Update::Record(record));
            }
            assert_eq!(model.screen, screen);
            assert!(model.state.reboot_at.is_none());
            if scenario == Scenario::Error {
                assert!(model.state.details.contains("No such file or directory"));
            }
        }
    }

    /// Raising verbosity must reveal retained records rather than leave blank history.
    #[test]
    fn info_to_trace_renders_previously_hidden_history() {
        for (width, height) in [(80, 24), (80, 40), (160, 50)] {
            let mut model = Model::new();
            verbosity(&mut model, '4');
            assert_eq!(model.verbosity, LevelFilter::Info);
            let mut replay = Replay::new(Scenario::Success).unwrap();
            for _ in 0..32 {
                let record = replay.next().unwrap();
                model.update(replay.state(), Update::Record(record));
            }
            let history = model
                .logs
                .iter()
                .map(|entry| entry.message.clone())
                .collect::<Vec<_>>();
            let mut terminal = Terminal::new(TestBackend::new(width, height)).unwrap();
            let text = |terminal: &Terminal<TestBackend>| {
                terminal
                    .backend()
                    .buffer()
                    .content
                    .iter()
                    .map(|cell| cell.symbol())
                    .collect::<String>()
            };
            model.scroll = usize::MAX;
            terminal
                .draw(|frame| render::render(frame, &model))
                .unwrap();
            assert!(!text(&terminal).contains("Executing 'lsblk"));
            verbosity(&mut model, '6');
            assert_eq!(model.verbosity, LevelFilter::Trace);
            assert_eq!(
                model
                    .logs
                    .iter()
                    .map(|entry| entry.message.clone())
                    .collect::<Vec<_>>(),
                history
            );
            model.scroll = usize::MAX;
            terminal
                .draw(|frame| render::render(frame, &model))
                .unwrap();
            let rendered = text(&terminal);
            assert!(
                rendered.contains("Loading datastore"),
                "{width}x{height}: {rendered}"
            );
            assert!(
                rendered.contains("Executing 'lsblk"),
                "{width}x{height}: {rendered}"
            );
        }
    }

    /// Preview action handling must stay on the notice-only path for shell and power requests.
    #[test]
    fn machine_actions_are_replaced_with_notices() {
        let mut model = Model::new();
        let mut replay = Replay::new(Scenario::Success).unwrap();
        while let Some(record) = replay.next() {
            model.update(replay.state(), Update::Record(record));
        }
        for action in [Command::Shell, Command::Reboot, Command::Poweroff] {
            handle_action(&mut model, action, &mut replay).unwrap();
            assert!(model.logs.back().unwrap().message.contains("is simulated"));
            assert!(!replay.active());
        }
    }
}
