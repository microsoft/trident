use std::{
    borrow::Cow,
    ffi::{OsStr, OsString},
    io::{Error as IoError, ErrorKind, Result as IoResult, Write},
    os::unix::process::ExitStatusExt,
    path::PathBuf,
    process::{Command as StdCommand, Output, Stdio},
    thread,
    time::Duration,
};

use log::trace;
use strum_macros::IntoStaticStr;

use trident_api::error::{
    ExecutionEnvironmentMisconfigurationError, ServicingError, TridentError, TridentResultExt,
};

#[cfg(feature = "run-interactive")]
mod interactive;
mod timeout;

#[cfg(feature = "run-interactive")]
pub use interactive::set_foreground_group;

#[derive(Debug, thiserror::Error)]
pub enum DependencyError {
    #[error("Failed to find dependency '{dependency}': {source}")]
    NotFound {
        dependency: Dependency,
        #[source]
        source: which::Error,
    },

    #[error("Failed to execute dependency '{dependency}': {inner}")]
    CouldNotExecute {
        dependency: Dependency,
        #[source]
        inner: IoError,
    },

    #[error(
        "Dependency '{dependency}' timed out after {timeout:?}\nCmdline: {rendered_command}\n{output}{cleanup}"
    )]
    /// The configured deadline expired before the process exited.
    TimedOut {
        /// Executable selected from the central dependency registry.
        dependency: Dependency,
        /// Human-readable command line, excluding environment values and stdin contents.
        rendered_command: String,
        /// Configured execution limit.
        timeout: Duration,
        /// Standard output captured before termination.
        stdout: String,
        /// Standard error captured before termination.
        stderr: String,
        /// Combined output formatted for diagnostics.
        output: String,
        /// Cleanup failure, including its leading separator, or an empty string.
        cleanup: String,
    },

    #[error("Dependency '{dependency}' finished unsuccessfully: {explanation}\nCmdline: {rendered_command}\n{output}")]
    ExecutionFailed {
        dependency: Dependency,
        rendered_command: String,
        code: Option<i32>,
        signal: Option<i32>,
        stdout: String,
        stderr: String,
        explanation: String,
        output: String,
    },
}

impl From<DependencyError> for TridentError {
    #[track_caller]
    fn from(value: DependencyError) -> Self {
        match value {
            DependencyError::NotFound { dependency, source } => TridentError::with_source(
                ExecutionEnvironmentMisconfigurationError::MissingBinary {
                    binary: dependency.name(),
                },
                source.into(),
            ),
            DependencyError::CouldNotExecute { dependency, inner } => TridentError::with_source(
                ServicingError::CommandCouldNotExecute {
                    binary: dependency.name(),
                },
                inner.into(),
            ),
            error @ DependencyError::TimedOut { .. } => {
                let (dependency, timeout) = match &error {
                    DependencyError::TimedOut {
                        dependency,
                        timeout,
                        ..
                    } => (*dependency, *timeout),
                    _ => unreachable!(),
                };
                TridentError::with_source(
                    ServicingError::CommandFailed {
                        binary: dependency.name(),
                        explanation: format!("timed out after {timeout:?}"),
                    },
                    error.into(),
                )
            }
            DependencyError::ExecutionFailed {
                dependency,
                explanation,
                ..
            } => TridentError::new(ServicingError::CommandFailed {
                binary: dependency.name(),
                explanation,
            }),
        }
    }
}

pub trait DependencyResultExt<T> {
    /// Attach a context message to the error.
    fn message(self, context: impl Into<Cow<'static, str>>) -> Result<T, TridentError>;
}

impl<T> DependencyResultExt<T> for Result<T, Box<DependencyError>> {
    #[track_caller]
    fn message(self, context: impl Into<Cow<'static, str>>) -> Result<T, TridentError> {
        let result: Result<T, TridentError> = self.map_err(|e| (*e).into());
        result.message(context)
    }
}

/// Enum of runtime and test dependencies used in the code base.
#[derive(Debug, Clone, Copy, IntoStaticStr)]
#[strum(serialize_all = "lowercase")]
pub enum Dependency {
    Bash,
    Blkid,
    Chown,
    Chpasswd,
    Cryptsetup,
    Dd,
    Df,
    Dracut,
    E2fsck,
    Efivar,
    Efibootmgr,
    Eject,
    Fatlabel,
    Findmnt,
    #[strum(serialize = "grub2-mkconfig")]
    Grub2Mkconfig,
    Id,
    Iptables,
    Journalctl,
    Losetup,
    Lsblk,
    Lsof,
    Mdadm,
    Mkdir,
    Mkfs,
    Mkinitrd,
    Mkswap,
    Mount,
    Mountpoint,
    Netplan,
    Openssl,
    Partx,
    Resize2fs,
    Setfiles,
    Sfdisk,
    Swapoff,
    Swapon,
    Systemctl,
    Timeout,
    Useradd,
    Usermod,
    #[strum(serialize = "systemd-confext")]
    SystemdConfext,
    #[strum(serialize = "systemd-cryptenroll")]
    SystemdCryptenroll,
    #[strum(serialize = "systemd-firstboot")]
    SystemdFirstboot,
    #[strum(serialize = "systemd-pcrlock")]
    SystemdPcrlock,
    #[strum(serialize = "systemd-repart")]
    SystemdRepart,
    #[strum(serialize = "systemd-sysext")]
    SystemdSysext,
    Touch,
    #[strum(serialize = "tpm2_clear")]
    Tpm2Clear,
    #[strum(serialize = "tpm2_pcrread")]
    Tpm2Pcrread,
    Tune2fs,
    Udevadm,
    Umount,
    Uname,
    Veritysetup,
    Wipefs,
    // Test dependencies
    #[cfg(test)]
    DoesNotExist,
    #[cfg(test)]
    Cat,
    #[cfg(test)]
    Echo,
    #[cfg(test)]
    False,
}

impl std::fmt::Display for Dependency {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.into())
    }
}

impl Dependency {
    /// Gets the path for a dependency not in $PATH
    fn path_override(&self) -> Option<PathBuf> {
        Some(PathBuf::from(match self {
            Self::Netplan => "/usr/sbin/netplan",
            Self::SystemdPcrlock => "/usr/lib/systemd/systemd-pcrlock",
            _ => return None,
        }))
    }

    /// Gets the name of the dependency
    ///
    /// For example, Dependency::Mdadm => "mdadm"
    pub fn name(&self) -> &'static str {
        self.into()
    }

    /// Checks if the dependency is present in the system
    pub fn exists(&self) -> bool {
        self.path().is_ok()
    }

    /// Gets the path of the dependency
    pub fn path(&self) -> Result<PathBuf, Box<DependencyError>> {
        which::which(match self.path_override() {
            Some(path) => path,
            None => self.name().into(),
        })
        .map_err(|source| {
            Box::new(DependencyError::NotFound {
                dependency: *self,
                source,
            })
        })
    }

    /// Converts the dependency to a new Command instance
    /// (Note this does not create a std::process::Command instance)
    pub fn cmd(&self) -> Command {
        Command {
            dependency: *self,
            args: vec![],
            envs: vec![],
            stdin_data: None,
            timeout: None,
        }
    }
}

/// Configures and executes one dependency from the central registry.
pub struct Command {
    dependency: Dependency,
    args: Vec<OsString>,
    envs: Vec<(OsString, OsString)>,
    stdin_data: Option<Vec<u8>>,
    /// Optional execution deadline; `None` preserves the existing process runner.
    timeout: Option<Duration>,
}

impl Command {
    pub fn arg<S: AsRef<OsStr>>(&mut self, arg: S) -> &mut Self {
        self.args.push(arg.as_ref().to_os_string());
        self
    }

    pub fn with_arg<S: AsRef<OsStr>>(mut self, arg: S) -> Self {
        self.arg(arg);
        self
    }

    pub fn args<I, S>(&mut self, args: I) -> &mut Command
    where
        I: IntoIterator<Item = S>,
        S: AsRef<OsStr>,
    {
        for arg in args {
            self.arg(arg.as_ref());
        }
        self
    }

    pub fn env<K, V>(&mut self, key: K, val: V) -> &mut Command
    where
        K: AsRef<OsStr>,
        V: AsRef<OsStr>,
    {
        self.envs
            .push((key.as_ref().to_os_string(), val.as_ref().to_os_string()));
        self
    }

    /// Set data to pipe to the command's stdin.
    pub fn stdin(&mut self, data: impl Into<Vec<u8>>) -> &mut Self {
        self.stdin_data = Some(data.into());
        self
    }

    /// Owned-builder variant of [`stdin`](Self::stdin).
    pub fn with_stdin(mut self, data: impl Into<Vec<u8>>) -> Self {
        self.stdin(data);
        self
    }

    /// Limit how long the command may run.
    ///
    /// On expiry, the directly spawned process is killed and reaped, and output captured before
    /// termination is included in [`DependencyError::TimedOut`]. This does not provide
    /// process-group or descendant termination guarantees, or hard real-time cancellation for
    /// uninterruptible kernel I/O. Timed commands route standard streams through anonymous files
    /// so descendants retaining inherited descriptors do not block result collection. These
    /// streams are seekable rather than pipes; truncating `/dev/stdout` or `/dev/stderr` is rejected
    /// to prevent captured output corruption. A descendant that outlives the direct child can
    /// continue growing the anonymous output files until it exits.
    pub fn timeout(&mut self, timeout: Duration) -> &mut Self {
        self.timeout = Some(timeout);
        self
    }

    pub fn envs<I, K, V>(&mut self, vars: I) -> &mut Command
    where
        I: IntoIterator<Item = (K, V)>,
        K: AsRef<OsStr>,
        V: AsRef<OsStr>,
    {
        for (ref key, ref val) in vars {
            self.envs
                .push((key.as_ref().to_os_string(), val.as_ref().to_os_string()));
        }
        self
    }

    pub fn run_and_check(&self) -> Result<(), Box<DependencyError>> {
        self.output()?.check()
    }

    pub fn output_and_check(&self) -> Result<String, Box<DependencyError>> {
        self.output()?.check_output()
    }

    pub fn raw_output_and_check(&self) -> Result<Output, Box<DependencyError>> {
        self.output()?.check_raw_output()
    }

    fn render_command(&self) -> String {
        let base = if self.args.is_empty() {
            self.dependency.to_string()
        } else {
            format!(
                "{} {}",
                self.dependency,
                self.args
                    .iter()
                    .map(|arg| arg.to_string_lossy())
                    .map(|arg| if arg.contains(' ') {
                        format!("'{arg}'")
                    } else {
                        arg.into()
                    })
                    .collect::<Vec<_>>()
                    .join(" "),
            )
        };
        if self.stdin_data.is_some() {
            format!("{base} (with stdin)")
        } else {
            base
        }
    }

    pub fn output(&self) -> Result<CommandOutput, Box<DependencyError>> {
        let rendered_command = self.render_command();
        trace!("Executing '{rendered_command}'");

        // Keep the established std::process implementation completely unchanged for callers that
        // do not opt into a timeout.
        let output = if let Some(timeout) = self.timeout {
            self.output_with_timeout(timeout, &rendered_command)?
        } else {
            self.output_without_timeout()?
        };

        let output = CommandOutput {
            rendered_command: rendered_command.clone(),
            dependency: self.dependency,
            inner: output,
        };
        trace!(
            "Executed '{rendered_command}': {}. Report:\n{}",
            output.explain_exit(),
            output.output_report(),
        );
        Ok(output)
    }

    /// Runs through the original `std::process::Command` path without a deadline.
    fn output_without_timeout(&self) -> Result<Output, Box<DependencyError>> {
        let mut cmd = StdCommand::new(self.dependency.path()?);
        cmd.args(&self.args);
        cmd.envs(self.envs.clone());

        if let Some(ref stdin_data) = self.stdin_data {
            cmd.stdin(Stdio::piped());
            cmd.stdout(Stdio::piped());
            cmd.stderr(Stdio::piped());

            let mut child = cmd
                .spawn()
                .map_err(|inner| DependencyError::CouldNotExecute {
                    dependency: self.dependency,
                    inner,
                })?;

            // Write stdin on a scoped thread to avoid deadlock if the child
            // fills its stdout/stderr pipe before consuming all input.
            // Using thread::scope lets us borrow stdin_data (no clone) and
            // ensures panics are surfaced rather than silently swallowed.
            let child_stdin = child.stdin.take();
            let dep = self.dependency;

            Ok(thread::scope(|s| {
                let writer = s.spawn(|| -> IoResult<()> {
                    if let Some(mut handle) = child_stdin {
                        handle.write_all(stdin_data)?;
                        // handle is dropped here, closing stdin so the child sees EOF
                    }
                    Ok(())
                });

                let output =
                    child
                        .wait_with_output()
                        .map_err(|inner| DependencyError::CouldNotExecute {
                            dependency: dep,
                            inner,
                        })?;

                // Collect stdin write result. A panic in the writer thread will
                // be re-raised here. BrokenPipe is not fatal — the child may
                // have exited early, and its exit status / stderr carries the
                // real diagnostic.
                match writer.join().expect("stdin writer thread panicked") {
                    Ok(()) => {}
                    Err(write_err) => {
                        if write_err.kind() != ErrorKind::BrokenPipe && output.status.success() {
                            return Err(Box::new(DependencyError::CouldNotExecute {
                                dependency: dep,
                                inner: write_err,
                            }));
                        }
                    }
                }

                Ok(output)
            })?)
        } else {
            Ok(cmd
                .output()
                .map_err(|inner| DependencyError::CouldNotExecute {
                    dependency: self.dependency,
                    inner,
                })?)
        }
    }
}

/// Formats captured streams consistently for execution and timeout errors.
pub(super) fn format_output_report(stdout: &str, stderr: &str) -> String {
    let mut report = String::with_capacity(stdout.len() + stderr.len() + 20);
    if !stdout.is_empty() {
        report += &format!("stdout:\n{stdout}\n");
    }

    if !stderr.is_empty() {
        if !report.is_empty() {
            report += "\n";
        }

        report += &format!("stderr:\n{stderr}\n");
    }

    report
}

#[derive(Debug)]
pub struct CommandOutput {
    rendered_command: String,
    dependency: Dependency,
    inner: Output,
}

impl CommandOutput {
    /// Checks if the process exited successfully
    pub fn success(&self) -> bool {
        self.inner.status.success()
    }

    /// Gets the exit code of the process, if it exited normally
    pub fn code(&self) -> Option<i32> {
        self.inner.status.code()
    }

    /// Gets the signal that terminated the process, if it was terminated by a signal
    fn signal(&self) -> Option<i32> {
        self.inner.status.signal()
    }

    /// Gets stderr
    pub fn error_output(&self) -> String {
        String::from_utf8_lossy(&self.inner.stderr).into()
    }

    /// Gets stdout
    pub fn output(&self) -> String {
        String::from_utf8_lossy(&self.inner.stdout).into()
    }

    /// Gets all available output, useful for reporting or debugging
    pub fn output_report(&self) -> String {
        let stdout = self.output();
        let stderr = self.error_output();
        format_output_report(&stdout, &stderr)
    }

    /// Checks if the process exited successfully, otherwise produces an error
    pub fn check(&self) -> Result<(), Box<DependencyError>> {
        if self.success() {
            return Ok(());
        }

        Err(Box::new(DependencyError::ExecutionFailed {
            dependency: self.dependency,
            rendered_command: self.rendered_command.clone(),
            code: self.code(),
            signal: self.signal(),
            stdout: self.output(),
            stderr: self.error_output(),
            explanation: self.explain_exit(),
            output: match self.output_report() {
                s if !s.is_empty() => s,
                _ => "(no output collected)".into(),
            },
        }))
    }

    /// Checks if the process exited successfully and returns the output,
    /// otherwise produces an error with the output
    pub fn check_output(&self) -> Result<String, Box<DependencyError>> {
        self.check()?;
        Ok(self.output())
    }

    pub fn check_raw_output(self) -> Result<Output, Box<DependencyError>> {
        self.check()?;
        Ok(self.inner)
    }

    /// Produces a string explaining the exit status of the process
    fn explain_exit(&self) -> String {
        if let Some(code) = self.code() {
            format!("exited with status: {code}")
        } else if let Some(signal) = self.signal() {
            format!("terminated by signal: {signal}")
        } else {
            "exited with unknown status".into()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_command() {
        let run_and_check_res = Dependency::Echo.cmd().arg("Hello, world").run_and_check();
        run_and_check_res.unwrap();
        let output_and_check_res = Dependency::Echo
            .cmd()
            .arg("Hello, world")
            .output_and_check();
        assert_eq!(output_and_check_res.unwrap(), "Hello, world\n");

        let raw_output_and_check_res = Dependency::Echo
            .cmd()
            .arg("Hello, world")
            .raw_output_and_check();
        assert_eq!(raw_output_and_check_res.unwrap().stdout, b"Hello, world\n");

        let render_command_res = Dependency::Echo.cmd().arg("Hello, world").render_command();
        assert_eq!(render_command_res, "echo 'Hello, world'");

        let output_res = Dependency::Echo.cmd().arg("Hello, world").output();
        assert_eq!(output_res.unwrap().output(), "Hello, world\n");
    }

    #[test]
    fn test_arg_and_args() {
        let arg = Dependency::Echo.cmd().arg("Hello, world").output();
        let args = Dependency::Echo.cmd().args(["Hello,", "world"]).output();

        let arg_output = arg.unwrap().output();
        let args_output = args.unwrap().output();
        assert_eq!(arg_output, args_output);
        assert_eq!(arg_output, "Hello, world\n");
    }

    #[test]
    fn test_nonexistent_dep() {
        let output = Dependency::DoesNotExist.cmd().output().unwrap_err();
        assert!(matches!(*output, DependencyError::NotFound { .. }));
        assert_eq!(
            output.to_string(),
            "Failed to find dependency 'doesnotexist': cannot find binary path"
        );
    }

    #[test]
    fn test_commandoutput() {
        // This command should succeed
        let output = Dependency::Echo.cmd().arg("Hello, world").output().unwrap();
        assert!(output.success());
        assert_eq!(output.code(), Some(0));
        assert_eq!(output.signal(), None);
        assert_eq!(output.error_output(), "");
        assert_eq!(output.output(), "Hello, world\n");
        assert_eq!(output.output_report(), "stdout:\nHello, world\n\n");
        assert!(matches!(output.check(), Ok(())));
        assert!(matches!(output.check_output(), Ok(s) if s == "Hello, world\n"));
        assert_eq!(output.explain_exit(), "exited with status: 0");

        // This command should fail
        let output = Dependency::False.cmd().output().unwrap();
        assert!(!output.success());
        assert_eq!(output.code(), Some(1));
        assert_eq!(output.signal(), None);
        assert_eq!(output.error_output(), "");
        assert_eq!(output.output(), "");
        assert_eq!(output.output_report(), "");
        assert!(matches!(
            *output.check().unwrap_err(),
            DependencyError::ExecutionFailed { .. }
        ));
        assert!(matches!(
            *output.check_output().unwrap_err(),
            DependencyError::ExecutionFailed { .. }
        ));
        assert_eq!(output.explain_exit(), "exited with status: 1");
    }

    #[test]
    fn test_stdin_piped_to_cat() {
        let output = Dependency::Cat
            .cmd()
            .with_stdin(b"hello from stdin".to_vec())
            .output_and_check()
            .unwrap();
        assert_eq!(output, "hello from stdin");
    }

    #[test]
    fn test_stdin_empty() {
        let output = Dependency::Cat
            .cmd()
            .with_stdin(Vec::new())
            .output_and_check()
            .unwrap();
        assert_eq!(output, "");
    }

    #[test]
    fn test_stdin_with_failing_command() {
        let result = Dependency::False
            .cmd()
            .with_stdin(b"ignored".to_vec())
            .output()
            .unwrap();
        assert!(!result.success());
        assert!(matches!(
            *result.check().unwrap_err(),
            DependencyError::ExecutionFailed { .. }
        ));
    }

    #[test]
    fn test_render_command_with_stdin() {
        let cmd = Dependency::Cat.cmd().with_stdin(b"secret".to_vec());
        assert_eq!(cmd.render_command(), "cat (with stdin)");
    }

    #[test]
    fn test_render_command_with_args_and_stdin() {
        let cmd = Dependency::Echo
            .cmd()
            .with_arg("-n")
            .with_stdin(b"data".to_vec());
        assert_eq!(cmd.render_command(), "echo -n (with stdin)");
    }

    #[test]
    fn test_stdin_replaces_previous() {
        let output = Dependency::Cat
            .cmd()
            .with_stdin(b"first".to_vec())
            .with_stdin(b"second".to_vec())
            .output_and_check()
            .unwrap();
        assert_eq!(output, "second");
    }
}
