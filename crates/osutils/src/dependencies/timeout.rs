//! Bounded execution for dependency commands.
//!
//! Timed commands use Duct for process lifecycle control and anonymous Linux memfds for stdin,
//! stdout, and stderr. Memfds avoid pipe deadlocks from descendants retaining inherited
//! descriptors without placing command data on the active root filesystem.

use std::{
    fs::File,
    io::{Error as IoError, ErrorKind, Result as IoResult, Seek, SeekFrom, Write},
    os::unix::fs::FileExt,
    process::Output,
    thread,
    time::{Duration, Instant},
};

use duct::{cmd, Handle};
use nix::{
    fcntl::{fcntl, FcntlArg, OFlag, SealFlag},
    sys::memfd::{memfd_create, MFdFlags},
};

use super::{format_output_report, Command, Dependency, DependencyError};

/// Balances timeout responsiveness against wakeups while waiting for a child.
const COMMAND_TIMEOUT_POLL_INTERVAL: Duration = Duration::from_millis(10);
/// Anonymous file label used for timed command stdin.
const COMMAND_STDIN_MEMFD: &str = "trident-command-stdin";
/// Anonymous file label used for timed command stdout.
const COMMAND_STDOUT_MEMFD: &str = "trident-command-stdout";
/// Anonymous file label used for timed command stderr.
const COMMAND_STDERR_MEMFD: &str = "trident-command-stderr";
/// Keeps output memfds non-empty so truncating reopen attempts always fail after sealing.
const COMMAND_OUTPUT_SENTINEL: u8 = 0;

impl Command {
    /// Runs through Duct with standard streams backed by anonymous in-memory files.
    ///
    /// Duct's handle supports nonblocking status checks plus direct-child kill/reap. `unchecked`
    /// leaves nonzero exit classification to [`super::CommandOutput`], matching the no-timeout
    /// path. Without configured input, stdin is explicitly null to match
    /// `std::process::Command::output`.
    pub(super) fn output_with_timeout(
        &self,
        timeout: Duration,
        rendered_command: &str,
    ) -> Result<Output, Box<DependencyError>> {
        let mut expression = cmd(self.dependency.path()?, self.args.clone());

        // Duct's first applied environment wrapper wins for duplicate keys, so reverse iteration
        // preserves std::process::Command's last-write-wins behavior.
        for (key, value) in self.envs.iter().rev() {
            expression = expression.env(key, value);
        }

        if let Some(stdin_data) = &self.stdin_data {
            let mut stdin = create_command_memfd(COMMAND_STDIN_MEMFD)
                .map_err(|inner| could_not_execute(self.dependency, inner))?;
            stdin
                .write_all(stdin_data)
                .map_err(|inner| could_not_execute(self.dependency, inner))?;
            stdin
                .seek(SeekFrom::Start(0))
                .map_err(|inner| could_not_execute(self.dependency, inner))?;
            expression = expression.stdin_file(stdin);
        } else {
            expression = expression.stdin_null();
        }

        // Anonymous files cannot fill like pipes, and descendants retaining them cannot prevent
        // the parent from reading a fixed-length snapshot after the direct child exits or is killed.
        let stdout = create_command_output_memfd(COMMAND_STDOUT_MEMFD)
            .map_err(|inner| could_not_execute(self.dependency, inner))?;
        let stderr = create_command_output_memfd(COMMAND_STDERR_MEMFD)
            .map_err(|inner| could_not_execute(self.dependency, inner))?;
        expression = expression
            .stdout_file(
                stdout
                    .try_clone()
                    .map_err(|inner| could_not_execute(self.dependency, inner))?,
            )
            .stderr_file(
                stderr
                    .try_clone()
                    .map_err(|inner| could_not_execute(self.dependency, inner))?,
            )
            .unchecked();

        run_with_timeout(
            self.dependency,
            timeout,
            rendered_command,
            || expression.start(),
            |mut output| {
                output.stdout = read_command_output_memfd(&stdout)?;
                output.stderr = read_command_output_memfd(&stderr)?;
                Ok(output)
            },
            || {
                Ok((
                    read_command_output_memfd(&stdout)?,
                    read_command_output_memfd(&stderr)?,
                ))
            },
        )
    }
}

fn could_not_execute(dependency: Dependency, inner: IoError) -> Box<DependencyError> {
    Box::new(DependencyError::CouldNotExecute { dependency, inner })
}

/// Creates an anonymous file that disappears when its last descriptor closes.
fn create_command_memfd(name: &str) -> IoResult<File> {
    memfd_create(name, MFdFlags::MFD_CLOEXEC)
        .map(File::from)
        .map_err(IoError::from)
}

/// Creates append-only command output storage that cannot be truncated through `/dev/std*`.
fn create_command_output_memfd(name: &str) -> IoResult<File> {
    let mut file = memfd_create(name, MFdFlags::MFD_CLOEXEC | MFdFlags::MFD_ALLOW_SEALING)
        .map(File::from)
        .map_err(IoError::from)?;
    file.write_all(&[COMMAND_OUTPUT_SENTINEL])?;

    let flags = fcntl(&file, FcntlArg::F_GETFL).map_err(IoError::from)?;
    fcntl(
        &file,
        FcntlArg::F_SETFL(OFlag::from_bits_truncate(flags) | OFlag::O_APPEND),
    )
    .map_err(IoError::from)?;
    fcntl(&file, FcntlArg::F_ADD_SEALS(SealFlag::F_SEAL_SHRINK)).map_err(IoError::from)?;

    Ok(file)
}

/// Reads an output snapshot and removes its internal anti-truncation sentinel.
fn read_command_output_memfd(file: &File) -> IoResult<Vec<u8>> {
    let mut output = read_command_memfd(file)?;
    if output.first() != Some(&COMMAND_OUTPUT_SENTINEL) {
        return Err(IoError::other("command output sentinel was modified"));
    }

    output.remove(0);
    Ok(output)
}

/// Reads exactly the bytes available when the snapshot starts.
///
/// `read_at` does not alter the file offset shared with child processes. Fixing the length before
/// reading prevents a descendant that keeps appending from extending collection indefinitely.
fn read_command_memfd(file: &File) -> IoResult<Vec<u8>> {
    let length = usize::try_from(file.metadata()?.len())
        .map_err(|_| IoError::other("command output is too large to address"))?;
    let mut output = vec![0; length];
    let mut offset = 0;
    while offset < length {
        let file_offset =
            u64::try_from(offset).map_err(|_| IoError::other("command output offset overflow"))?;

        let read = file.read_at(&mut output[offset..], file_offset)?;
        if read == 0 {
            output.truncate(offset);
            break;
        }
        offset += read;
    }
    Ok(output)
}

/// Process lifecycle operations used by the timeout loop.
///
/// The production implementation delegates to Duct. Tests provide deterministic handles that
/// exercise lifecycle failures without starting real processes.
trait ProcessHandle: Sized {
    /// Returns output when the process has exited, or `None` while it is still running.
    fn try_wait(&self) -> IoResult<Option<&Output>>;
    /// Terminates and reaps the directly spawned process.
    fn kill(&self) -> IoResult<()>;
    /// Returns the process exit status.
    fn into_output(self) -> IoResult<Output>;
    /// Transfers a still-running child to background reaping.
    fn defer_reap(self) -> IoResult<()>;
}

impl ProcessHandle for Handle {
    fn try_wait(&self) -> IoResult<Option<&Output>> {
        self.try_wait()
    }

    fn kill(&self) -> IoResult<()> {
        self.kill()
    }

    fn into_output(self) -> IoResult<Output> {
        self.into_output()
    }

    fn defer_reap(self) -> IoResult<()> {
        thread::Builder::new()
            .name("trident-command-reaper".into())
            .spawn(move || {
                let _ = self.into_output();
            })
            .map(|_| ())
    }
}

/// Starts a process and enforces its execution deadline.
fn run_with_timeout<H: ProcessHandle>(
    dependency: Dependency,
    timeout: Duration,
    rendered_command: &str,
    start: impl FnOnce() -> IoResult<H>,
    mut collect_output: impl FnMut(Output) -> IoResult<Output>,
    mut collect_diagnostics: impl FnMut() -> IoResult<(Vec<u8>, Vec<u8>)>,
) -> Result<Output, Box<DependencyError>> {
    // Instant measures elapsed time, so changing the system clock cannot shorten or extend the
    // configured timeout.
    let deadline = Instant::now().checked_add(timeout).ok_or_else(|| {
        Box::new(DependencyError::CouldNotExecute {
            dependency,
            inner: IoError::new(ErrorKind::InvalidInput, "command timeout is too large"),
        })
    })?;

    let handle = start().map_err(|inner| DependencyError::CouldNotExecute { dependency, inner })?;

    loop {
        match handle.try_wait() {
            // The child exited. Consume the handle, then collect its stdout and stderr files.
            Ok(Some(_)) => {
                return handle
                    .into_output()
                    .and_then(&mut collect_output)
                    .map_err(|inner| {
                        Box::new(DependencyError::CouldNotExecute { dependency, inner })
                    });
            }
            // The child is still running; continue to the deadline check below.
            Ok(None) => {}
            // The status check failed, but this process still owns the child. Attempt to kill
            // and reap it before returning the wait error.
            Err(wait_error) => {
                let (_, cleanup_error) = terminate_and_collect(handle);
                return Err(Box::new(DependencyError::CouldNotExecute {
                    dependency,
                    inner: execution_error_with_cleanup(wait_error, cleanup_error),
                }));
            }
        }

        let now = Instant::now();

        // The deadline expired. Kill and reap Duct's directly spawned child, then read the capture
        // files so diagnostics produced before termination are preserved.
        if now >= deadline {
            let (output, mut cleanup_error) = terminate_and_collect(handle);
            let (stdout, stderr) = match output {
                Some(output) => match collect_output(output) {
                    Ok(output) => (output.stdout, output.stderr),
                    Err(error) => {
                        cleanup_error = Some(combine_cleanup_errors(cleanup_error, error));
                        (Vec::new(), Vec::new())
                    }
                },
                None => match collect_diagnostics() {
                    Ok(diagnostics) => diagnostics,
                    Err(error) => {
                        cleanup_error = Some(combine_cleanup_errors(cleanup_error, error));
                        (Vec::new(), Vec::new())
                    }
                },
            };
            let stdout = String::from_utf8_lossy(&stdout).into_owned();
            let stderr = String::from_utf8_lossy(&stderr).into_owned();
            let output = format_output_report(&stdout, &stderr);
            return Err(Box::new(DependencyError::TimedOut {
                dependency,
                rendered_command: rendered_command.into(),
                timeout,
                output: if output.is_empty() {
                    "(no output collected)".into()
                } else {
                    output
                },
                stdout,
                stderr,
                cleanup: cleanup_error
                    .map(|error| format!("\nCleanup error: {error}"))
                    .unwrap_or_default(),
            }));
        }

        thread::sleep((deadline - now).min(COMMAND_TIMEOUT_POLL_INTERVAL));
    }
}

/// Terminates and reaps Duct's direct child.
///
/// Output and cleanup errors are returned independently so timeout diagnostics are retained even
/// when kill or output collection reports an error.
fn terminate_and_collect<H: ProcessHandle>(handle: H) -> (Option<Output>, Option<IoError>) {
    if let Err(kill_error) = handle.kill() {
        return match handle.try_wait() {
            Ok(Some(_)) => match handle.into_output() {
                Ok(output) => (Some(output), Some(kill_error)),
                Err(wait_error) => (
                    None,
                    Some(IoError::other(format!(
                        "failed to kill command: {kill_error}; failed to collect command output: {wait_error}"
                    ))),
                ),
            },
            Ok(None) => {
                let cleanup_error = match handle.defer_reap() {
                    Ok(()) => kill_error,
                    Err(reap_error) => IoError::other(format!(
                        "failed to kill command: {kill_error}; failed to start deferred reaper: {reap_error}"
                    )),
                };
                (None, Some(cleanup_error))
            }
            Err(wait_error) => {
                let reap_error = handle.defer_reap().err();
                let cleanup_error = match reap_error {
                    Some(reap_error) => IoError::other(format!(
                        "failed to kill command: {kill_error}; failed to check command status: {wait_error}; failed to start deferred reaper: {reap_error}"
                    )),
                    None => IoError::other(format!(
                        "failed to kill command: {kill_error}; failed to check command status: {wait_error}"
                    )),
                };
                (
                    None,
                    Some(cleanup_error),
                )
            }
        };
    }

    match handle.into_output() {
        Ok(output) => (Some(output), None),
        Err(wait_error) => (None, Some(wait_error)),
    }
}

/// Combines cleanup failures without discarding either diagnostic.
fn combine_cleanup_errors(existing: Option<IoError>, additional: IoError) -> IoError {
    match existing {
        Some(existing) => IoError::other(format!("{existing}; {additional}")),
        None => additional,
    }
}

/// Preserves the original wait error while attaching any cleanup failure.
fn execution_error_with_cleanup(wait_error: IoError, cleanup_error: Option<IoError>) -> IoError {
    match cleanup_error {
        Some(cleanup_error) => IoError::other(format!(
            "failed while waiting for command: {wait_error}; cleanup also failed: {cleanup_error}"
        )),
        None => wait_error,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{
        cell::{Cell, RefCell},
        collections::VecDeque,
        os::unix::process::ExitStatusExt,
        path::PathBuf,
        process::ExitStatus,
        rc::Rc,
    };

    use trident_api::error::{ErrorKind as TridentErrorKind, ServicingError, TridentError};

    enum FakeWait {
        Running,
        Exited,
        Error(&'static str),
    }

    struct FakeHandle {
        waits: RefCell<VecDeque<FakeWait>>,
        output: Output,
        kill_error: Option<&'static str>,
        output_error: Option<&'static str>,
        killed: Rc<Cell<bool>>,
        deferred: Rc<Cell<bool>>,
        defer_error: Option<&'static str>,
    }

    impl FakeHandle {
        fn new(waits: impl IntoIterator<Item = FakeWait>) -> (Self, Rc<Cell<bool>>) {
            let killed = Rc::new(Cell::new(false));
            let deferred = Rc::new(Cell::new(false));
            (
                Self {
                    waits: RefCell::new(waits.into_iter().collect()),
                    output: process_output(b"", b""),
                    kill_error: None,
                    output_error: None,
                    killed: Rc::clone(&killed),
                    deferred,
                    defer_error: None,
                },
                killed,
            )
        }
    }

    impl ProcessHandle for FakeHandle {
        fn try_wait(&self) -> IoResult<Option<&Output>> {
            match self.waits.borrow_mut().pop_front() {
                Some(FakeWait::Running) => Ok(None),
                Some(FakeWait::Error(message)) => Err(IoError::other(message)),
                Some(FakeWait::Exited) | None => Ok(Some(&self.output)),
            }
        }

        fn kill(&self) -> IoResult<()> {
            self.killed.set(true);
            match self.kill_error {
                Some(message) => Err(IoError::other(message)),
                None => Ok(()),
            }
        }

        fn into_output(self) -> IoResult<Output> {
            match self.output_error {
                Some(message) => Err(IoError::other(message)),
                None => Ok(self.output),
            }
        }

        fn defer_reap(self) -> IoResult<()> {
            self.deferred.set(true);
            match self.defer_error {
                Some(message) => Err(IoError::other(message)),
                None => Ok(()),
            }
        }
    }

    fn process_output(stdout: &[u8], stderr: &[u8]) -> Output {
        Output {
            status: ExitStatus::from_raw(0),
            stdout: stdout.into(),
            stderr: stderr.into(),
        }
    }

    fn collect_output(output: Output) -> IoResult<Output> {
        Ok(output)
    }

    fn collect_diagnostics() -> IoResult<(Vec<u8>, Vec<u8>)> {
        Ok((Vec::new(), Vec::new()))
    }

    fn bash(script: &str) -> Command {
        let mut command = Dependency::Bash.cmd();
        command.args(["-c", script]);
        command
    }

    #[test]
    fn test_timeout_command_succeeds_before_limit() {
        let output = Dependency::Echo
            .cmd()
            .arg("completed")
            .timeout(Duration::from_secs(2))
            .output_and_check()
            .unwrap();
        assert_eq!(output, "completed\n");
    }

    #[test]
    fn test_timeout_preserves_nonzero_exit_classification() {
        let output = bash("printf ordinary; printf diagnostic >&2; exit 7")
            .timeout(Duration::from_secs(2))
            .output()
            .unwrap();
        assert_eq!(output.code(), Some(7));
        assert_eq!(output.output(), "ordinary");
        assert_eq!(output.error_output(), "diagnostic");
        assert!(matches!(
            *output.check().unwrap_err(),
            DependencyError::ExecutionFailed { code: Some(7), .. }
        ));
    }

    #[test]
    fn test_timeout_preserves_stdin_and_environment() {
        let output = bash("read -r value; printf '%s:%s' \"$TIMEOUT_TEST\" \"$value\"")
            .env("TIMEOUT_TEST", "environment")
            .stdin(b"stdin\n".to_vec())
            .timeout(Duration::from_secs(2))
            .output_and_check()
            .unwrap();
        assert_eq!(output, "environment:stdin");
    }

    #[test]
    fn test_timeout_preserves_last_environment_value() {
        let output = bash("printf '%s' \"$TIMEOUT_TEST\"")
            .env("TIMEOUT_TEST", "first")
            .env("TIMEOUT_TEST", "second")
            .timeout(Duration::from_secs(2))
            .output_and_check()
            .unwrap();
        assert_eq!(output, "second");
    }

    #[test]
    fn test_timeout_uses_null_stdin_when_input_is_unset() {
        let output = bash("if read -r value; then exit 9; fi; printf eof")
            .timeout(Duration::from_secs(2))
            .output_and_check()
            .unwrap();
        assert_eq!(output, "eof");
    }

    #[test]
    fn test_timeout_captures_large_stdout_and_stderr_without_deadlock() {
        let output =
            bash("for ((i=0; i<10000; i++)); do printf 1234567890; printf abcdefghij >&2; done")
                .timeout(Duration::from_secs(5))
                .output()
                .unwrap();
        assert!(output.success());
        assert_eq!(output.inner.stdout.len(), 100_000);
        assert_eq!(output.inner.stderr.len(), 100_000);
    }

    #[test]
    fn test_timeout_output_files_reject_truncation_without_corruption() {
        let output = bash(
            "printf replacement > /dev/stdout; printf first; \
             printf replacement > /dev/stderr; printf error-third >&2",
        )
        .timeout(Duration::from_secs(2))
        .output()
        .unwrap();
        assert!(output.success());
        assert_eq!(output.output(), "first");
        assert!(!output.inner.stdout.contains(&0));
        assert!(output.error_output().contains("error-third"));
        assert!(!output.inner.stderr.contains(&0));
    }

    #[test]
    fn test_parallel_timeouts_use_isolated_memfds() {
        let outputs = thread::scope(|scope| {
            (0..16)
                .map(|index| {
                    scope.spawn(move || {
                        bash("printf '%s' \"$1\"; printf '%s' \"$1\" >&2")
                            .args(["_", &index.to_string()])
                            .timeout(Duration::from_secs(2))
                            .output()
                            .unwrap()
                    })
                })
                .collect::<Vec<_>>()
                .into_iter()
                .map(|handle| handle.join().unwrap())
                .collect::<Vec<_>>()
        });

        for (index, output) in outputs.into_iter().enumerate() {
            assert_eq!(output.output(), index.to_string());
            assert_eq!(output.error_output(), index.to_string());
        }
    }

    #[test]
    fn test_descendant_holding_stdio_does_not_delay_completed_parent() {
        let start = Instant::now();
        let output = bash("sleep 3 & printf '%s' \"$!\"")
            .timeout(Duration::from_secs(1))
            .output_and_check()
            .unwrap();
        assert!(
            start.elapsed() < Duration::from_secs(2),
            "output waited for the descendant to close inherited stdio"
        );

        bash("kill -KILL \"$1\" 2>/dev/null || true")
            .args(["_", output.trim()])
            .run_and_check()
            .unwrap();
    }

    #[test]
    fn test_timeout_kills_reaps_and_reports_available_output() {
        let error =
            bash("printf '%s\n' \"$$\"; printf 'timeout diagnostic' >&2; while :; do :; done")
                .timeout(Duration::from_secs(1))
                .output()
                .unwrap_err();

        let DependencyError::TimedOut {
            dependency,
            rendered_command,
            timeout,
            stdout,
            stderr,
            output,
            cleanup,
        } = *error
        else {
            panic!("expected timeout error");
        };
        assert!(matches!(dependency, Dependency::Bash));
        assert!(rendered_command.contains("while :"));
        assert_eq!(timeout, Duration::from_secs(1));
        assert_eq!(stderr, "timeout diagnostic");
        assert!(output.contains("stdout:\n"));
        assert!(output.contains("stderr:\ntimeout diagnostic"));
        assert!(cleanup.is_empty(), "{cleanup}");

        let pid = stdout.trim().parse::<u32>().unwrap();
        assert!(
            !PathBuf::from(format!("/proc/{pid}")).exists(),
            "timed-out child {pid} was not reaped"
        );
    }

    #[test]
    fn test_invalid_timeout_does_not_spawn_command() {
        let temp = tempfile::tempdir().unwrap();
        let marker = temp.path().join("spawned");
        let error = bash("printf spawned > \"$1\"")
            .args(["_", marker.to_str().unwrap()])
            .timeout(Duration::MAX)
            .output()
            .unwrap_err();
        assert!(matches!(
            *error,
            DependencyError::CouldNotExecute { ref inner, .. }
                if inner.kind() == ErrorKind::InvalidInput
        ));
        assert!(!marker.exists());
    }

    #[test]
    fn test_timeout_start_failure_is_execution_error() {
        let error = run_with_timeout::<FakeHandle>(
            Dependency::Bash,
            Duration::from_secs(1),
            "bash",
            || Err(IoError::other("start failed")),
            collect_output,
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(matches!(
            *error,
            DependencyError::CouldNotExecute { ref inner, .. }
                if inner.to_string() == "start failed"
        ));
    }

    #[test]
    fn test_timeout_maps_to_structured_command_failure() {
        let error = TridentError::from(DependencyError::TimedOut {
            dependency: Dependency::Bash,
            rendered_command: "bash".into(),
            timeout: Duration::from_secs(2),
            stdout: String::new(),
            stderr: String::new(),
            output: "(no output collected)".into(),
            cleanup: String::new(),
        });
        assert!(matches!(
            error.kind(),
            TridentErrorKind::Servicing(ServicingError::CommandFailed {
                binary: "bash",
                explanation,
            }) if explanation == "timed out after 2s"
        ));
        let report = format!("{error:?}");
        assert!(report.contains("Cmdline: bash"), "{report}");
        assert!(report.contains("(no output collected)"), "{report}");
    }

    #[test]
    fn test_timeout_wait_failure_kills_child() {
        let (handle, killed) = FakeHandle::new([FakeWait::Error("wait failed")]);
        let error = run_with_timeout(
            Dependency::Bash,
            Duration::from_secs(1),
            "bash",
            || Ok(handle),
            collect_output,
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(killed.get());
        assert!(matches!(
            *error,
            DependencyError::CouldNotExecute { ref inner, .. }
                if inner.to_string() == "wait failed"
        ));
    }

    #[test]
    fn test_timeout_wait_failure_reports_cleanup_failures() {
        let (mut handle, killed) = FakeHandle::new([FakeWait::Error("wait failed")]);
        handle.kill_error = Some("kill failed");
        handle.output_error = Some("collect failed");

        let error = run_with_timeout(
            Dependency::Bash,
            Duration::from_secs(1),
            "bash",
            || Ok(handle),
            collect_output,
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(killed.get());
        let message = error.to_string();
        assert!(message.contains("wait failed"), "{message}");
        assert!(message.contains("kill failed"), "{message}");
        assert!(message.contains("collect failed"), "{message}");
    }

    #[test]
    fn test_timeout_retains_output_when_kill_fails() {
        let (mut handle, killed) = FakeHandle::new([FakeWait::Running]);
        handle.kill_error = Some("kill failed");
        handle.output = process_output(b"partial stdout", b"partial stderr");

        let error = run_with_timeout(
            Dependency::Bash,
            Duration::ZERO,
            "bash",
            || Ok(handle),
            collect_output,
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(killed.get());
        let DependencyError::TimedOut {
            stdout,
            stderr,
            cleanup,
            ..
        } = *error
        else {
            panic!("expected timeout error");
        };
        assert_eq!(stdout, "partial stdout");
        assert_eq!(stderr, "partial stderr");
        assert!(cleanup.contains("kill failed"), "{cleanup}");
    }

    #[test]
    fn test_kill_failure_defers_reaping_and_returns_diagnostics() {
        let (mut handle, killed) = FakeHandle::new([FakeWait::Running, FakeWait::Running]);
        handle.kill_error = Some("kill failed");
        let deferred = Rc::clone(&handle.deferred);

        let error = run_with_timeout(
            Dependency::Bash,
            Duration::ZERO,
            "bash",
            || Ok(handle),
            collect_output,
            || Ok((b"partial stdout".to_vec(), b"partial stderr".to_vec())),
        )
        .unwrap_err();
        assert!(killed.get());
        assert!(deferred.get());
        let DependencyError::TimedOut {
            stdout,
            stderr,
            cleanup,
            ..
        } = *error
        else {
            panic!("expected timeout error");
        };
        assert_eq!(stdout, "partial stdout");
        assert_eq!(stderr, "partial stderr");
        assert!(cleanup.contains("kill failed"), "{cleanup}");
    }

    #[test]
    fn test_kill_failure_reports_deferred_reaper_failure() {
        let (mut handle, killed) = FakeHandle::new([FakeWait::Running, FakeWait::Running]);
        handle.kill_error = Some("kill failed");
        handle.defer_error = Some("reaper failed");
        let deferred = Rc::clone(&handle.deferred);

        let error = run_with_timeout(
            Dependency::Bash,
            Duration::ZERO,
            "bash",
            || Ok(handle),
            collect_output,
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(killed.get());
        assert!(deferred.get());
        let DependencyError::TimedOut { cleanup, .. } = *error else {
            panic!("expected timeout error");
        };
        assert!(cleanup.contains("kill failed"), "{cleanup}");
        assert!(cleanup.contains("reaper failed"), "{cleanup}");
    }

    #[test]
    fn test_timeout_reports_output_collection_failure() {
        let (handle, killed) = FakeHandle::new([FakeWait::Running]);

        let error = run_with_timeout(
            Dependency::Bash,
            Duration::ZERO,
            "bash",
            || Ok(handle),
            |_output| Err(IoError::other("collect failed")),
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(killed.get());
        let DependencyError::TimedOut {
            stdout,
            stderr,
            cleanup,
            ..
        } = *error
        else {
            panic!("expected timeout error");
        };
        assert!(stdout.is_empty());
        assert!(stderr.is_empty());
        assert!(cleanup.contains("collect failed"), "{cleanup}");
    }

    #[test]
    fn test_timeout_reports_handle_output_failure() {
        let (mut handle, killed) = FakeHandle::new([FakeWait::Running]);
        handle.output_error = Some("handle output failed");

        let error = run_with_timeout(
            Dependency::Bash,
            Duration::ZERO,
            "bash",
            || Ok(handle),
            collect_output,
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(killed.get());
        let DependencyError::TimedOut {
            stdout,
            stderr,
            cleanup,
            ..
        } = *error
        else {
            panic!("expected timeout error");
        };
        assert!(stdout.is_empty());
        assert!(stderr.is_empty());
        assert!(cleanup.contains("handle output failed"), "{cleanup}");
    }

    #[test]
    fn test_completed_command_reports_output_collection_failure() {
        let (mut handle, _) = FakeHandle::new([FakeWait::Exited]);
        handle.output_error = Some("collect failed");

        let error = run_with_timeout(
            Dependency::Bash,
            Duration::from_secs(1),
            "bash",
            || Ok(handle),
            collect_output,
            collect_diagnostics,
        )
        .unwrap_err();
        assert!(matches!(
            *error,
            DependencyError::CouldNotExecute { ref inner, .. }
                if inner.to_string() == "collect failed"
        ));
    }

    #[test]
    fn test_cleanup_helpers_preserve_each_error() {
        let (mut handle, _) = FakeHandle::new([]);
        handle.output_error = Some("collect failed");
        let (output, error) = terminate_and_collect(handle);
        assert!(output.is_none());
        assert_eq!(error.unwrap().to_string(), "collect failed");

        assert_eq!(
            combine_cleanup_errors(None, IoError::other("additional")).to_string(),
            "additional"
        );
        assert_eq!(
            combine_cleanup_errors(
                Some(IoError::other("existing")),
                IoError::other("additional")
            )
            .to_string(),
            "existing; additional"
        );
    }
}
