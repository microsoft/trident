import io
from contextlib import redirect_stderr
"""Mocked telemetry, network-free isolated startup, and Linux-only owned-process tests."""

import copy
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, create_autospec, patch

import idle_control as control
import guest_allocations
import host_metadata


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def sample(self, reports, unit):
        return {
            "boot_id": "boot-a",
            "monotonic_seconds": self.now,
            "wall_time_unix": self.now + 10000,
            "pid": 42,
            "uptime": {"text": f"{self.now} 0"},
            "runner_processes": {
                "listener": {
                    "pid": 10,
                    "name": "Runner.Listener",
                    "parent_pid": 1,
                    "starttime_ticks": 100,
                    "cgroup": ["0::/runner.service"],
                },
                "worker": {
                    "pid": 20,
                    "name": "Runner.Worker",
                    "parent_pid": 10,
                    "starttime_ticks": 200,
                    "cgroup": ["0::/runner.service"],
                },
            },
            "runner_service": {
                "properties": {
                    "NRestarts": "0",
                    "MainPID": "10",
                    "ExecMainStartTimestampMonotonic": "100",
                }
            },
        }


class OwnedCommand:
    current = None

    def __init__(
        self, clock, finish_after=30, exit_value=0, ignore_term=False,
        descendant=False,
    ):
        OwnedCommand.current = self
        self.clock = clock
        self.finish_at = clock.now + finish_after
        self.exit_value = exit_value
        self.ignore_term = ignore_term
        self.pid = 80
        self.returncode = None
        self.exit_status = None
        self.descendant_alive = descendant
        self.leader_reaped = False
        self.waits = []
        self.signals = []

    def waitid(self, idtype, pid, flags):
        if pid != self.pid or not flags & control.os.WNOWAIT:
            raise AssertionError("wait must reserve owned leader identity")
        if self.leader_reaped:
            raise ChildProcessError
        if self.exit_status is None and self.clock.now >= self.finish_at:
            self.exit_status = self.exit_value
        return SimpleNamespace(si_pid=self.pid) if self.exit_status is not None else None

    def wait(self, timeout):
        self.waits.append(timeout)
        self.waitid(control.os.P_PID, self.pid, control.os.WNOWAIT)
        if self.exit_status is None:
            raise subprocess.TimeoutExpired("not-exported", timeout)
        self.returncode = self.exit_status
        self.leader_reaped = True
        return self.returncode

    def kill_group(self, pid, number):
        if pid != self.pid:
            raise AssertionError("unowned process group")
        if number == 0:
            if self.leader_reaped and not self.descendant_alive:
                raise ProcessLookupError
            return
        if self.leader_reaped:
            raise AssertionError("must never signal a released/reused group identity")
        self.signals.append(number)
        if not (self.ignore_term and number == control.signal.SIGTERM):
            if self.exit_status is None:
                self.exit_status = -number
        if number == 9:
            self.descendant_alive = False

    def has_live_members(self):
        self.waitid(control.os.P_PID, self.pid, control.os.WNOWAIT)
        return self.exit_status is None or self.descendant_alive


class ControlTests(unittest.TestCase):
    def setUp(self):
        OwnedCommand.current = None
        self.clock = Clock()
        self.files = {}
        self.messages = []
        self.patches = [
            patch.object(Path, "mkdir"),
            patch.object(Path, "resolve", lambda path: path),
            patch.object(Path, "exists", lambda path: str(path) in self.files),
            patch.object(Path, "read_text", lambda path, **kw: self.files[str(path)]),
            patch.object(control, "atomic_json", self.write),
            patch.object(control.os, "P_PID", 1, create=True),
            patch.object(control.os, "WEXITED", 4, create=True),
            patch.object(control.os, "WNOHANG", 1, create=True),
            patch.object(control.os, "WNOWAIT", 0x1000000, create=True),
            patch.object(control.signal, "SIGKILL", 9, create=True),
            patch.object(
                control.os, "waitid",
                side_effect=lambda *args: OwnedCommand.current.waitid(*args),
                create=True,
            ),
            patch.object(
                control.os, "killpg",
                side_effect=lambda *args: OwnedCommand.current.kill_group(*args),
                create=True,
            ),
            patch.object(
                control, "command_group_has_live_members",
                side_effect=lambda child: child.has_live_members(),
            ),
        ]
        for mocked in self.patches:
            mocked.start()
            self.addCleanup(mocked.stop)

    def write(self, path, value):
        self.files[str(path)] = json.dumps(copy.deepcopy(value), allow_nan=False)

    def create(self, collector=None, sleep=None):
        return control.Control(
            Path("mock-reports"),
            "actions.runner.test.service",
            collector=collector or self.clock.sample,
            clock=self.clock.monotonic,
            sleep=sleep or self.clock.sleep,
            emit=lambda message, **kw: self.messages.append(json.loads(message)),
        )

    def test_eleven_segments_persist_55_minutes_and_original_identity(self):
        self.create().snapshot()
        for index in range(11):
            instance = self.create()
            instance.segment(index, 300)
        state = self.create().state
        self.assertTrue(state["control_complete"])
        self.assertEqual(state["measured_idle_seconds"], 3300)
        self.assertEqual(state["original"]["monotonic_seconds"], 1000)
        self.assertEqual(len(state["completed_segments"]), 11)
        self.assertEqual(len(self.clock.sleeps), 55)
        self.assertTrue(all(0 < duration <= 60 for duration in self.clock.sleeps))
        self.assertEqual(len([name for name in self.files if "sample-" in name]), 67)

    def test_single_step_is_one_55_minute_invocation_with_bounded_telemetry(self):
        self.create().snapshot()
        self.clock.now += 500
        instance = self.create()
        instance.single_step()
        completed = copy.deepcopy(instance.state)
        self.create().snapshot()
        self.assertTrue(completed["control_complete"])
        self.assertEqual(completed["mode"], "single-step")
        self.assertEqual(completed["measured_idle_seconds"], 3300)
        self.assertIsNone(completed["in_progress"])
        self.assertEqual(len(completed["completed_segments"]), 1)
        samples = [item for item in self.messages if item.get("action") == "single-step"]
        self.assertEqual(len(samples), 56)
        self.assertEqual({item["invocation"] for item in samples}, {instance.invocation})
        self.assertEqual(
            samples[-1]["monotonic_seconds"] - samples[0]["monotonic_seconds"], 3300
        )
        self.assertTrue(all(duration == 60 for duration in self.clock.sleeps))
        self.assertEqual(self.messages[-2]["event"], "single_step_complete")
        self.assertTrue(self.messages[-2]["control_complete"])

    def test_single_step_sampling_includes_foreground_collector_time(self):
        def collector(reports, unit):
            sample = self.clock.sample(reports, unit)
            self.clock.now += 5
            return sample

        self.create(collector).single_step()
        samples = [item for item in self.messages if item.get("action") == "single-step"]
        gaps = [
            right["monotonic_seconds"] - left["monotonic_seconds"]
            for left, right in zip(samples, samples[1:])
        ]
        self.assertTrue(all(0 < gap <= 60 for gap in gaps))
        self.assertTrue(all(0 < duration <= 55 for duration in self.clock.sleeps))
        self.assertGreaterEqual(self.create().state["measured_idle_seconds"], 3300)

    def test_single_step_invalid_duration_duplicate_and_modes_do_not_sleep(self):
        instance = self.create()
        for seconds in (300, 3299, 3601, float("nan"), float("inf")):
            with self.assertRaises(control.ControlError):
                instance.single_step(seconds)
        self.assertEqual(self.clock.sleeps, [])
        instance.single_step()
        count = len(self.clock.sleeps)
        with self.assertRaisesRegex(control.ControlError, "once"):
            self.create().single_step()
        with self.assertRaisesRegex(control.ControlError, "mode changed"):
            self.create().segment(1, 300)
        self.assertEqual(len(self.clock.sleeps), count)

    def test_segmented_checkpoint_cannot_become_single_step(self):
        self.create().segment(0, 300)
        count = len(self.clock.sleeps)
        with self.assertRaisesRegex(control.ControlError, "mode changed"):
            self.create().single_step()
        self.assertEqual(len(self.clock.sleeps), count)

    def test_single_step_interruption_never_marks_complete_or_resumes(self):
        for kind in ("frozen", "reboot"):
            with self.subTest(kind=kind):
                self.files.clear()
                count = 0

                def collector(reports, unit):
                    nonlocal count
                    count += 1
                    sample = self.clock.sample(reports, unit)
                    if kind == "reboot" and count == 2:
                        sample["boot_id"] = "boot-b"
                    return sample

                instance = self.create(
                    collector, (lambda seconds: None) if kind == "frozen" else None
                )
                with self.assertRaises(control.ControlError):
                    instance.single_step()
                state = self.create().state
                self.assertFalse(state.get("control_complete", False))
                self.assertEqual(state["measured_idle_seconds"], 0)
                self.assertEqual(state["completed_segments"], [])
                self.assertIsNotNone(state["in_progress"])
                with self.assertRaisesRegex(control.ControlError, "interrupted"):
                    self.create().single_step()

    def test_single_step_requires_its_own_span_and_has_finite_sample_bound(self):
        def slow_sample_clock(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["monotonic_seconds"] = 1000 + (self.clock.now - 1000) / 2
            return sample

        self.create(slow_sample_clock).snapshot()
        self.clock.now += 10000
        with self.assertRaisesRegex(control.ControlError, "span below 3300"):
            self.create(slow_sample_clock).single_step()
        self.assertFalse(self.create().state.get("control_complete", False))
        self.files.clear()
        calls = []

        def slow_sleep(seconds):
            calls.append(seconds)
            self.clock.now += 1

        with self.assertRaisesRegex(control.ControlError, "bounded samples"):
            self.create(sleep=slow_sleep).single_step()
        self.assertEqual(len(calls), 57)
        self.assertFalse(self.create().state.get("control_complete", False))

    def test_boot_change_persists_failure_without_overwriting_original(self):
        self.create().snapshot()
        original = self.create().state["original"]

        def changed(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["boot_id"] = "boot-b"
            return sample

        with self.assertRaisesRegex(control.ControlError, "boot ID changed"):
            self.create(changed).segment(0, 300)
        self.assertEqual(self.create().state["original"], original)
        self.assertEqual(self.clock.sleeps, [])
        self.assertIn("continuity_error", self.messages[-1])

    def test_backwards_monotonic_rejected_but_wall_adjustment_recorded(self):
        self.create().snapshot()
        self.clock.now -= 1
        with self.assertRaisesRegex(control.ControlError, "backwards"):
            self.create().snapshot()
        self.clock.now += 2

        def wall_adjusted(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["wall_time_unix"] -= 100
            return sample

        sample = self.create(wall_adjusted).snapshot()
        self.assertEqual(sample["wall_delta_seconds"], -99)
        self.assertEqual(sample["since_original_seconds"], 1)

    def test_frozen_clock_terminates_and_interrupted_segment_cannot_resume(self):
        instance = self.create(sleep=lambda seconds: None)
        with self.assertRaisesRegex(control.ControlError, "failed to advance"):
            instance.segment(0, 300)
        with self.assertRaisesRegex(control.ControlError, "interrupted"):
            self.create().segment(0, 300)
        self.assertEqual(self.create().state["completed_segments"], [])

    def test_slow_clock_has_finite_iteration_bound(self):
        calls = []

        def slow_sleep(seconds):
            calls.append(seconds)
            self.clock.now += 1

        with self.assertRaisesRegex(control.ControlError, "bounded samples"):
            self.create(sleep=slow_sleep).segment(0, 300)
        self.assertEqual(len(calls), 7)

    def test_out_of_order_duplicate_and_invalid_duration_do_not_sleep(self):
        instance = self.create()
        for index, seconds in ((1, 300), (0, 299), (0, float("nan")), (11, 300)):
            with self.assertRaises(control.ControlError):
                instance.segment(index, seconds)
        self.assertEqual(self.clock.sleeps, [])
        instance.segment(0, 300)
        with self.assertRaisesRegex(control.ControlError, "once in order"):
            self.create().segment(0, 300)

    def test_boot_change_during_segment_does_not_mark_completion(self):
        count = 0

        def reboot(reports, unit):
            nonlocal count
            count += 1
            sample = self.clock.sample(reports, unit)
            if count == 3:
                sample["boot_id"] = "boot-b"
            return sample

        with self.assertRaises(control.ControlError):
            self.create(reboot).segment(0, 300)
        state = self.create().state
        self.assertEqual(state["completed_segments"], [])
        self.assertEqual(state["measured_idle_seconds"], 0)
        self.assertIsNotNone(state["in_progress"])

    def test_unavailable_identity_rejected(self):
        for sample in (
            {"boot_id": "", "monotonic_seconds": 1, "wall_time_unix": 1},
            {"boot_id": "a", "monotonic_seconds": float("nan"), "wall_time_unix": 1},
        ):
            with self.assertRaises(control.ControlError):
                control.verify_identity(None, sample)

    def test_listener_restart_and_service_restart_rejected(self):
        self.create().snapshot()
        for field in ("pid", "starttime_ticks", "cgroup", "NRestarts"):
            sample = self.clock.sample(None, None)
            if field == "NRestarts":
                sample["runner_service"]["properties"][field] = "1"
            else:
                sample["runner_processes"]["listener"][field] = "changed"
            with self.assertRaisesRegex(control.ControlError, "changed"):
                control.verify_identity(self.create().state, sample)

    def test_worker_change_is_recorded_without_failing_listener_continuity(self):
        self.create().snapshot()

        def new_worker(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["runner_processes"]["worker"]["pid"] = 21
            sample["runner_processes"]["worker"]["starttime_ticks"] = 201
            return sample

        sample = self.create(new_worker).snapshot()
        self.assertTrue(sample["worker_identity_changed"])
        self.assertEqual(self.create().state["original"]["worker"]["pid"], 20)

    def test_final_span_assertion_uses_persisted_sample_clock(self):
        def slow_sample_clock(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["monotonic_seconds"] = 1000 + (self.clock.now - 1000) / 2
            return sample

        for index in range(10):
            self.create(slow_sample_clock).segment(index, 300)
        with self.assertRaisesRegex(control.ControlError, "below 3300"):
            self.create(slow_sample_clock).segment(10, 300)
        self.assertEqual(len(self.create().state["completed_segments"]), 10)

    def test_initial_uptime_is_required(self):
        sample = self.clock.sample(None, None)
        sample["uptime"] = {"error": "OSError"}
        with self.assertRaisesRegex(control.ControlError, "uptime unavailable"):
            control.verify_identity(None, sample)

    def test_optional_unit_discovery_persists_across_invocations(self):
        with patch.object(
            control,
            "runner_processes",
            return_value=self.clock.sample(None, None)["runner_processes"],
        ):
            instance = control.Control(
                Path("mock-reports"),
                collector=self.clock.sample,
                emit=lambda message, **kw: None,
            )
            instance.snapshot()
            resumed = control.Control(Path("mock-reports"), collector=self.clock.sample)
        self.assertEqual(instance.unit, "runner.service")
        self.assertEqual(resumed.state["runner_unit"], "runner.service")

    def test_successful_renewal_survives_log_rotation_in_state(self):
        renewal = {
            "timestamp": "2026-12-05T01:00:00Z",
            "valid_till": "2026-12-05T01:10:00Z",
        }

        def first(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["error_event_capture"] = {"last_successful_renewal": renewal}
            return sample

        self.create(first).snapshot()
        self.create().snapshot()
        self.assertEqual(self.create().state["last_successful_renewal"], renewal)

    def test_command_exit_codes_signals_and_argv_are_propagated_not_exported(self):
        for returncode, expected in ((0, 0), (7, 7), (-15, 143)):
            with self.subTest(returncode=returncode):
                self.files.clear()
                child = OwnedCommand(self.clock, finish_after=0, exit_value=returncode)
                arguments = ["bash", "script", "private-token;not-shell-evaluated"]
                instance = self.create()
                with (
                    patch.object(control.subprocess, "Popen", return_value=child) as spawn,
                    patch.object(control.signal, "signal", return_value="old") as handler,
                    patch.object(control.os, "killpg", side_effect=child.kill_group, create=True),
                ):
                    self.assertEqual(instance.observe_command(arguments, 60), expected)
                spawn.assert_called_once_with(arguments, shell=False, start_new_session=True)
                self.assertEqual(handler.call_args.args, (control.signal.SIGTERM, "old"))
                self.assertEqual(child.waits, [5])
                self.assertEqual(instance.state["command_observation"]["returncode"], returncode)
                self.assertNotIn("private-token", json.dumps(self.files))
                self.assertEqual(instance.state["measured_idle_seconds"], 0)

    def test_observer_preserves_original_after_disappearance_and_manual_restart(self):
        samples = 0

        def collector(reports, unit):
            nonlocal samples
            samples += 1
            sample = self.clock.sample(reports, unit)
            if samples == 3:
                sample["runner_processes"]["listener"] = None
                sample["runner_processes"]["error"] = "listener unavailable"
            elif samples > 3:
                sample["runner_processes"]["listener"]["pid"] = 11
                sample["runner_processes"]["worker"]["pid"] = 21
                sample["runner_service"]["properties"]["MainPID"] = "11"
                sample["runner_service"]["properties"]["ExecMainStartTimestampMonotonic"] = "200"
            return sample

        instance = self.create(collector)
        instance.snapshot()
        original = copy.deepcopy(instance.state["original"])
        child = OwnedCommand(self.clock)
        with (
            patch.object(control.subprocess, "Popen", return_value=child),
            patch.object(control.signal, "signal"),
            patch.object(control.os, "killpg", side_effect=child.kill_group, create=True),
        ):
            self.assertEqual(instance.observe_command(["bash", "setup.sh"], 60), 0)
        errors = [sample for sample in self.messages if "continuity_error" in sample]
        self.assertEqual(errors[0]["original_identity_comparison"]["listener"], "unavailable")
        last = instance.state["last_observation"]
        self.assertEqual(last["original_identity_comparison"]["listener"], "changed")
        self.assertEqual(last["original_identity_comparison"]["worker"], "changed")
        self.assertEqual(last["original_identity_comparison"]["MainPID"], "changed")
        self.assertEqual(last["original_identity_comparison"]["ExecMainStartTimestampMonotonic"], "changed")
        self.assertEqual(last["original_identity_comparison"]["NRestarts"], "unchanged")
        self.assertEqual(instance.state["original"], original)
        self.assertEqual(self.create().state["original"], original)
        before = len(self.files)
        with self.assertRaisesRegex(control.ControlError, "listener identity changed"):
            self.create(collector).snapshot()
        self.assertGreater(len(self.files), before)
        self.assertEqual(instance.state["command_observation"]["status"], "completed")

    def test_two_observers_preserve_history_and_do_not_consume_idle_segments(self):
        self.create().snapshot()
        original = self.create().state["original"]
        for _ in range(2):
            child = OwnedCommand(self.clock, finish_after=0)
            with (
                patch.object(control.subprocess, "Popen", return_value=child),
                patch.object(control.signal, "signal"),
            ):
                self.assertEqual(self.create().observe_command(["bash", "setup.sh"]), 0)
        state = self.create().state
        self.assertEqual(state["original"], original)
        self.assertEqual(state["completed_segments"], [])
        self.assertIsNone(state["in_progress"])
        self.assertNotIn("mode", state)
        self.assertEqual(len([name for name in self.files if "command-" in name]), 2)
        self.create().single_step()
        self.assertTrue(self.create().state["control_complete"])

    def test_observed_sleep_3300_continues_after_setup_changed_original_listener(self):
        self.create().snapshot()
        original = self.create().state["original"]

        def replacement(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["runner_processes"]["listener"]["pid"] = 99
            sample["runner_service"]["properties"]["MainPID"] = "99"
            return sample

        child = OwnedCommand(self.clock, finish_after=3300)
        instance = self.create(replacement)
        with (
            patch.object(control.subprocess, "Popen", return_value=child),
            patch.object(control.signal, "signal"),
        ):
            self.assertEqual(instance.observe_command(["sleep", "3300"], 3600), 0)
        state = self.create().state
        self.assertEqual(state["original"], original)
        self.assertGreaterEqual(state["command_observation"]["elapsed_seconds"], 3300)
        self.assertEqual(state["command_observation"]["status"], "completed")
        self.assertEqual(state["last_observation"]["original_identity_comparison"]["listener"], "changed")
        self.assertEqual(state["completed_segments"], [])
        self.assertEqual(state["measured_idle_seconds"], 0)
        self.assertFalse(state.get("control_complete", False))

    def test_command_sampling_uses_15_second_period_including_collection(self):
        def collector(reports, unit):
            sample = self.clock.sample(reports, unit)
            self.clock.now += 3
            return sample

        child = OwnedCommand(self.clock, finish_after=48)
        with (
            patch.object(control.subprocess, "Popen", return_value=child),
            patch.object(control.signal, "signal"),
        ):
            self.assertEqual(self.create(collector).observe_command(["sleep", "48"], 60), 0)
        samples = [sample for sample in self.messages if sample.get("action") == "command-observe"]
        self.assertGreaterEqual(len(samples), 3)
        self.assertTrue(all(0 < seconds <= 15 for seconds in self.clock.sleeps))
        self.assertTrue(all(
            right["monotonic_seconds"] - left["monotonic_seconds"] == 15
            for left, right in zip(samples, samples[1:])
        ))

    def test_sigterm_terminates_owned_group_reaps_and_restores_handler(self):
        child = OwnedCommand(self.clock, finish_after=100)
        installed = []

        def register(number, handler):
            installed.append(handler)
            return "previous"

        def interrupted_sleep(seconds):
            if not child.signals:
                installed[0](control.signal.SIGTERM, None)
            self.clock.sleep(seconds)

        instance = self.create(sleep=interrupted_sleep)
        instance.command_cleanup_grace = 600
        with (
            patch.object(control.subprocess, "Popen", return_value=child),
            patch.object(control.signal, "signal", side_effect=register),
            patch.object(control.os, "killpg", side_effect=child.kill_group, create=True),
        ):
            self.assertEqual(instance.observe_command(["bash", "setup.sh"], 60), 143)
        self.assertEqual(child.signals, [control.signal.SIGTERM])
        self.assertEqual(child.waits, [5])
        self.assertEqual(installed[-1], "previous")
        self.assertEqual(instance.state["command_observation"]["status"], "interrupted")
        self.assertEqual(instance.state["command_observation"]["returncode"], -15)
        self.assertEqual(instance.state["command_observation"]["cleanup_grace_seconds"], 600)

    def test_timeout_escalates_only_owned_group_and_frozen_clock_also_reaps(self):
        kill_signal = 9
        for frozen in (False, True):
            with self.subTest(frozen=frozen):
                self.files.clear()
                child = OwnedCommand(self.clock, finish_after=100, ignore_term=True)
                instance = self.create(sleep=(lambda seconds: None) if frozen else None)
                with (
                    patch.object(control.subprocess, "Popen", return_value=child),
                    patch.object(control.signal, "signal"),
                    patch.object(control.signal, "SIGKILL", kill_signal, create=True),
                    patch.object(control.os, "killpg", side_effect=child.kill_group, create=True),
                ):
                    if frozen:
                        with self.assertRaisesRegex(control.ControlError, "failed to advance"):
                            instance.observe_command(["bash", "setup.sh"], 31)
                    else:
                        self.assertEqual(instance.observe_command(["bash", "setup.sh"], 31), 124)
                self.assertEqual(child.signals, [control.signal.SIGTERM, kill_signal])
                self.assertEqual(child.waits, [5])
                self.assertEqual(
                    instance.state["command_observation"]["status"],
                    "monitor_failed" if frozen else "timed_out",
                )
                self.assertEqual(instance.state["command_observation"]["returncode"], -9)
                self.assertEqual(len([name for name in self.files if "command-" in name]), 1)

    def test_original_service_main_pid_and_start_are_strict_even_without_restarts(self):
        self.create().snapshot()
        original = self.create().state["original"]
        self.assertEqual(original["service_properties"]["MainPID"], "10")
        self.assertEqual(original["service_properties"]["ExecMainStartTimestampMonotonic"], "100")
        for name in ("MainPID", "ExecMainStartTimestampMonotonic"):
            sample = self.clock.sample(None, None)
            sample["runner_service"]["properties"][name] = "changed"
            with self.assertRaisesRegex(control.ControlError, name):
                control.verify_identity(self.create().state, sample)

    def test_observation_limits_and_spawn_failure_never_export_command(self):
        instance = self.create()
        with patch.object(control.subprocess, "Popen") as spawn:
            for arguments, seconds in (([], 60), (["bash"], 0), (["bash"], 3601)):
                with self.assertRaises(control.ControlError):
                    instance.observe_command(arguments, seconds)
        spawn.assert_not_called()
        with (
            patch.object(control.subprocess, "Popen", side_effect=FileNotFoundError("private")),
            patch.object(control.signal, "signal", return_value="old") as handler,
        ):
            with self.assertRaises(FileNotFoundError):
                instance.observe_command(["private-command"])
        self.assertEqual(handler.call_args.args, (control.signal.SIGTERM, "old"))
        self.assertNotIn("private", json.dumps(self.files))

    def test_bounded_reap_failure_never_exports_timeout_command_arguments(self):
        child = OwnedCommand(self.clock)
        with (
            patch.object(control.os, "killpg", side_effect=child.kill_group, create=True),
            patch.object(control.signal, "SIGKILL", 9, create=True),
            patch.object(child, "wait", side_effect=subprocess.TimeoutExpired(["private-token"], 5)) as wait,
        ):
            with self.assertRaises(control.ControlError) as raised:
                control.stop_owned_command(child, self.clock.sleep, self.clock.monotonic)
        self.assertNotIn("private", str(raised.exception))
        self.assertEqual(wait.call_count, 1)

    def test_constructor_resumes_original_unit_after_listener_disappears(self):
        self.create().snapshot()
        original = self.create().state["original"]

        def unavailable(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["runner_processes"]["listener"] = None
            sample["runner_processes"]["error"] = "listener unavailable"
            return sample

        child = OwnedCommand(self.clock, finish_after=0)
        with (
            patch.object(control, "runner_processes", side_effect=AssertionError("do not rediscover")) as ancestry,
            patch.object(control.subprocess, "Popen", return_value=child),
            patch.object(control.signal, "signal"),
        ):
            resumed = control.Control(
                Path("mock-reports"),
                collector=unavailable,
                clock=self.clock.monotonic,
                sleep=self.clock.sleep,
                emit=lambda message, **kw: self.messages.append(json.loads(message)),
            )
            self.assertEqual(resumed.observe_command(["bash", "setup-functional.sh"]), 0)
        ancestry.assert_not_called()
        self.assertEqual(resumed.unit, "actions.runner.test.service")
        self.assertEqual(resumed.state["original"], original)
        self.assertIn("continuity_error", resumed.state["last_observation"])

    def test_python310_constructor_contract_has_no_process_group_keyword(self):
        child = OwnedCommand(self.clock, finish_after=0)

        def python310_popen(arguments, *, shell=False, start_new_session=False):
            self.assertEqual(arguments, ["bash", "setup.sh"])
            self.assertFalse(shell)
            self.assertTrue(start_new_session)
            return child

        with (
            patch.object(control.subprocess, "Popen", side_effect=python310_popen),
            patch.object(control.signal, "signal"),
        ):
            self.assertEqual(self.create().observe_command(["bash", "setup.sh"]), 0)

    def test_descendant_ignoring_term_is_killed_before_leader_pid_is_released(self):
        child = OwnedCommand(self.clock, descendant=True)
        with patch.object(control.os, "killpg", side_effect=child.kill_group, create=True):
            self.assertEqual(
                control.stop_owned_command(child, self.clock.sleep, self.clock.monotonic), -15
            )
        self.assertEqual(child.signals, [control.signal.SIGTERM, control.signal.SIGKILL])
        self.assertEqual(child.waits, [5])
        self.assertTrue(child.leader_reaped)
        self.assertFalse(child.descendant_alive)
        self.assertEqual(self.clock.sleeps, [1] * 5)

    def test_normal_leader_completion_cleans_descendants_and_preserves_actual_status(self):
        for exit_value in (0, 7):
            with self.subTest(exit_value=exit_value):
                self.files.clear()
                child = OwnedCommand(
                    self.clock, finish_after=0, exit_value=exit_value, descendant=True
                )
                instance = self.create()
                with (
                    patch.object(control.subprocess, "Popen", return_value=child),
                    patch.object(control.signal, "signal"),
                ):
                    self.assertEqual(
                        instance.observe_command(["bash", "setup.sh"]), exit_value
                    )
                self.assertEqual(
                    child.signals, [control.signal.SIGTERM, control.signal.SIGKILL]
                )
                self.assertTrue(child.leader_reaped)
                self.assertFalse(child.descendant_alive)
                self.assertEqual(child.returncode, exit_value)
                self.assertEqual(instance.state["command_observation"]["status"], "completed")
                self.assertEqual(instance.state["command_observation"]["returncode"], exit_value)
                self.assertEqual(
                    instance.state["command_observation"]["group_cleanup"], "verified_gone"
                )

    def test_normal_success_with_failed_group_cleanup_is_not_reported_as_success(self):
        child = OwnedCommand(self.clock, finish_after=0, descendant=True)
        instance = self.create()

        def group_signal(pid, number):
            if number == 0 and child.leader_reaped:
                return
            child.kill_group(pid, number)

        with (
            patch.object(control.subprocess, "Popen", return_value=child),
            patch.object(control.signal, "signal"),
            patch.object(control.os, "killpg", side_effect=group_signal),
        ):
            stderr = io.StringIO()
            with self.assertRaisesRegex(control.ControlError, "group remains"), redirect_stderr(stderr):
                instance.observe_command(["bash", "setup.sh"])
        self.assertIn("OBSERVER_MONITOR_ERROR ControlError: ", stderr.getvalue())
        self.assertIn("group remains", stderr.getvalue())
        observation = instance.state["command_observation"]
        self.assertEqual(observation["returncode"], 0)
        self.assertEqual(observation["status"], "monitor_failed")
        self.assertEqual(
            observation["group_cleanup"], "unavailable_after_bounded_cleanup"
        )
        self.assertNotIn("exit_code", observation)
        self.assertEqual(observation["monitor_error_class"], "ControlError")
        self.assertNotIn("monitor_error", observation)
        self.assertFalse(any(item.get("event") == "command_complete" for item in self.messages))

    def test_pending_guest_state_does_not_mask_root_pressure_or_original_identity(self):
        def collector(reports, unit):
            sample = self.clock.sample(reports, unit)
            sample["root_filesystem"] = {"status": "ok", "available_bytes": 42}
            return sample

        instance = self.create(collector)
        instance.guest_state = Path("mock-summary.json")
        with patch.object(
            control, "sample_guest_state",
            return_value={"namespace": None, "status": "pending_state"},
        ) as guest:
            sample = instance.snapshot()
        guest.assert_called_once_with(Path("mock-summary.json"))
        self.assertEqual(sample["root_filesystem"]["available_bytes"], 42)
        self.assertEqual(sample["guest_allocations"]["status"], "pending_state")
        self.assertEqual(instance.state["original"]["listener"]["pid"], 10)

    def test_scheduled_events_default_does_not_call_metadata_and_opt_in_samples_it(self):
        expected = {"status": "unavailable", "error": "transport"}
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                instance = self.create()
                self.assertFalse(instance.scheduled_events)
                instance.scheduled_events = enabled
                with (
                    patch.object(
                        host_metadata, "scheduled_events", return_value=expected
                    ) as events,
                    patch.object(host_metadata, "read_metadata") as imds,
                ):
                    first = instance.snapshot()
                    second = instance.snapshot()
                imds.assert_not_called()
                if enabled:
                    self.assertEqual(events.call_count, 2)
                    self.assertEqual(first["scheduled_events"], expected)
                    self.assertEqual(second["scheduled_events"], expected)
                else:
                    events.assert_not_called()
                    self.assertNotIn("scheduled_events", first)
                    self.assertNotIn("scheduled_events", second)

    def test_cleanup_grace_validation_and_normal_exit_without_descendants_do_not_wait(self):
        for grace in (0, 601, float("nan"), float("inf"), True):
            with self.subTest(grace=grace):
                with self.assertRaisesRegex(control.ControlError, "between 1 and 600"):
                    control.Control(
                        Path("mock-reports"), "runner.service", command_cleanup_grace=grace
                    )
        child = OwnedCommand(self.clock, finish_after=0)
        instance = self.create()
        self.assertEqual(instance.command_cleanup_grace, 5)
        instance.command_cleanup_grace = 600
        with (
            patch.object(control.subprocess, "Popen", return_value=child),
            patch.object(control.signal, "signal"),
        ):
            self.assertEqual(instance.observe_command(["bash", "source.sh"]), 0)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(child.signals, [])
        self.assertEqual(instance.state["command_observation"]["cleanup_grace_seconds"], 600)
        self.assertEqual(
            instance.state["command_observation"]["cleanup_scope"],
            "observed_command_process_group",
        )

    def test_selected_cleanup_grace_is_forwarded_on_completion_timeout_and_monitor_error(self):
        for outcome in ("completed", "timed_out", "monitor_failed", "cleanup_failed"):
            with self.subTest(outcome=outcome):
                self.files.clear()
                child = OwnedCommand(
                    self.clock, finish_after=0 if outcome in ("completed", "cleanup_failed") else 100
                )
                instance = self.create(
                    sleep=(lambda seconds: None) if outcome == "monitor_failed" else None
                )
                instance.command_cleanup_grace = 600
                with (
                    patch.object(control.subprocess, "Popen", return_value=child),
                    patch.object(control.signal, "signal"),
                    patch.object(
                        control, "stop_owned_command",
                        return_value=0 if outcome == "completed" else -15,
                        side_effect=(
                            control.ControlError("cleanup failed")
                            if outcome == "cleanup_failed" else None
                        ),
                    ) as cleanup,
                ):
                    if outcome in ("monitor_failed", "cleanup_failed"):
                        with self.assertRaises(control.ControlError):
                            instance.observe_command(["bash", "source.sh"], 15)
                    else:
                        self.assertEqual(
                            instance.observe_command(["bash", "source.sh"], 15),
                            0 if outcome == "completed" else 124,
                        )
                cleanup.assert_called_once_with(
                    child, instance.sleep, self.clock.monotonic, 600
                )
                self.assertEqual(
                    instance.state["command_observation"]["status"],
                    "monitor_failed" if outcome == "cleanup_failed" else outcome,
                )

    def test_membership_read_failure_still_cleans_owned_group_and_reports_failure(self):
        child = OwnedCommand(self.clock, finish_after=0)
        with patch.object(
            control, "command_group_has_live_members",
            side_effect=control.ControlError("membership unavailable"),
        ):
            with self.assertRaisesRegex(control.ControlError, "membership unavailable"):
                control.stop_owned_command(
                    child, self.clock.sleep, self.clock.monotonic, grace=1
                )
        self.assertTrue(child.leader_reaped)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(child.signals, [control.signal.SIGTERM, control.signal.SIGKILL])

    def test_reaped_leader_never_authorizes_signalling_potentially_reused_group(self):
        child = OwnedCommand(self.clock, finish_after=0, descendant=True)
        child.wait(timeout=5)
        with patch.object(control.os, "killpg", side_effect=child.kill_group, create=True):
            with self.assertRaisesRegex(control.ControlError, "reaped command group"):
                control.stop_owned_command(child, self.clock.sleep, self.clock.monotonic)
        self.assertEqual(child.signals, [])

    def test_group_remaining_after_kill_is_explicit_and_never_signalled_after_reap(self):
        child = OwnedCommand(self.clock, descendant=True)

        def group_signal(pid, number):
            if number == 0 and child.leader_reaped:
                return
            child.kill_group(pid, number)

        with patch.object(control.os, "killpg", side_effect=group_signal, create=True):
            with self.assertRaisesRegex(control.ControlError, "group remains"):
                control.stop_owned_command(child, self.clock.sleep, self.clock.monotonic)
            with self.assertRaisesRegex(control.ControlError, "reaped command group"):
                control.stop_owned_command(child, self.clock.sleep, self.clock.monotonic)
        self.assertEqual(child.signals, [control.signal.SIGTERM, control.signal.SIGKILL])
        self.assertEqual(self.clock.sleeps, [1] * 10)


class CliTests(unittest.TestCase):
    def test_exact_storm_argv_keeps_embedded_option_delimiter(self):
        argv = [
            "/mnt/storage/trident-source-tools-48479549350-1/work/candidate/bin/storm-trident",
            "run",
            "base_vm-host",
            "-o",
            "/mnt/storage/trident-source-tools-48479549350-1/storm-private/base_vm-host/artifacts",
            "-j",
            "/mnt/storage/trident-source-tools-48479549350-1/storm-private/base_vm-host/junit.xml",
            "--",
            "--pipeline-run",
            "--test-ring",
            "pr-e2e",
            "--iso",
            "/mnt/storage/trident-source-tools-48479549350-1/cohort/trident-installer.iso",
            "--test-image-dir",
            "/mnt/storage/trident-source-tools-48479549350-1/storm-inputs",
            "--namespace",
            "trident-public-48479549350-1-0",
            "--network",
            "192.168.0.0/24",
            "--logstream-file",
            "/mnt/storage/trident-source-tools-48479549350-1/storm-private/base_vm-host/logstream.jsonl",
            "--tracestream-file",
            "/mnt/storage/trident-source-tools-48479549350-1/storm-private/base_vm-host/tracestream.jsonl",
        ]
        with (
            patch.object(
                control.sys,
                "argv",
                [
                    "idle_control.py",
                    "--reports",
                    "mock",
                    "--seconds",
                    "3000",
                    "--command-cleanup-grace",
                    "300",
                    "--observe-command",
                    *argv,
                ],
            ),
            patch.object(control.sys, "platform", "linux"),
            patch.object(control, "Control") as constructor,
        ):
            constructor.return_value.observe_command.return_value = 0
            self.assertEqual(control.main(), 0)
        constructor.return_value.observe_command.assert_called_once_with(argv, 3000)

    def test_cleanup_grace_cli_is_forwarded_before_command_remainder(self):
        with (
            patch.object(
                control.sys, "argv",
                ["idle_control.py", "--reports", "mock", "--command-cleanup-grace", "600",
                 "--observe-command", "bash", "source.sh"],
            ),
            patch.object(control.sys, "platform", "linux"),
            patch.object(control, "Control") as constructor,
        ):
            constructor.return_value.observe_command.return_value = 0
            self.assertEqual(control.main(), 0)
        constructor.assert_called_once_with(
            Path("mock"), None, guest_state=None, scheduled_events=False,
            command_cleanup_grace=600,
        )

    def test_optional_guest_state_is_forwarded_without_consuming_command_remainder(self):
        with (
            patch.object(
                control.sys, "argv",
                ["idle_control.py", "--reports", "mock", "--guest-state", "summary.json",
                 "--observe-command", "bash", "source.sh"],
            ),
            patch.object(control.sys, "platform", "linux"),
            patch.object(control, "Control") as constructor,
        ):
            constructor.return_value.observe_command.return_value = 0
            self.assertEqual(control.main(), 0)
        constructor.assert_called_once_with(
            Path("mock"), None, guest_state=Path("summary.json"), scheduled_events=False,
            command_cleanup_grace=5,
        )
        constructor.return_value.observe_command.assert_called_once_with(
            ["bash", "source.sh"], 3600,
        )

    def test_scheduled_events_cli_enables_sampling_without_changing_command_remainder(self):
        with (
            patch.object(
                control.sys, "argv",
                ["idle_control.py", "--reports", "mock", "--scheduled-events",
                 "--observe-command", "bash", "source.sh"],
            ),
            patch.object(control.sys, "platform", "linux"),
            patch.object(control, "Control") as constructor,
        ):
            constructor.return_value.observe_command.return_value = 0
            self.assertEqual(control.main(), 0)
        constructor.assert_called_once_with(
            Path("mock"), None, guest_state=None, scheduled_events=True,
            command_cleanup_grace=5,
        )
        constructor.return_value.observe_command.assert_called_once_with(
            ["bash", "source.sh"], 3600,
        )

    def test_observe_remainder_keeps_child_flags_and_propagates_return_status(self):
        with (
            patch.object(
                control.sys, "argv",
                ["idle_control.py", "--reports", "mock", "--seconds", "60",
                 "--observe-command", "bash", "script.sh", "--seconds", "private"],
            ),
            patch.object(control.sys, "platform", "linux"),
            patch.object(control, "Control") as constructor,
        ):
            constructor.return_value.observe_command.return_value = 7
            self.assertEqual(control.main(), 7)
        constructor.return_value.observe_command.assert_called_once_with(
            ["bash", "script.sh", "--seconds", "private"], 60,
        )

    def test_cli_routes_single_step_and_preserves_segment_default(self):
        for arguments, expected in (
            (["--single-step"], ("single_step", 3300)),
            (["--single-step", "--seconds", "3400"], ("single_step", 3400)),
            (["--segment", "0"], ("segment", 300)),
        ):
            with (
                self.subTest(arguments=arguments),
                patch.object(
                    control.sys,
                    "argv",
                    ["idle_control.py", "--reports", "mock"] + arguments,
                ),
                patch.object(control.sys, "platform", "linux"),
                patch.object(control, "Control") as constructor,
            ):
                self.assertEqual(control.main(), 0)
                instance = constructor.return_value
                if expected[0] == "single_step":
                    instance.single_step.assert_called_once_with(expected[1])
                    instance.segment.assert_not_called()
                else:
                    instance.segment.assert_called_once_with(0, expected[1])
                    instance.single_step.assert_not_called()

    def test_cli_rejects_mixed_actions_and_actual_non_linux_runtime(self):
        for platform, arguments in (
            ("linux", ["--single-step", "--snapshot"]),
            ("linux", ["--single-step", "--segment", "0"]),
            ("win32", ["--single-step"]),
        ):
            with (
                self.subTest(platform=platform, arguments=arguments),
                patch.object(
                    control.sys,
                    "argv",
                    ["idle_control.py", "--reports", "mock"] + arguments,
                ),
                patch.object(control.sys, "platform", platform),
                patch.object(control.sys, "stderr"),
                patch.object(control, "Control") as constructor,
            ):
                with self.assertRaises(SystemExit) as raised:
                    control.main()
                self.assertEqual(raised.exception.code, 2)
                constructor.assert_not_called()


class IsolatedStartupTests(unittest.TestCase):
    def test_real_isolated_help_starts_without_sibling_imports(self):
        result = subprocess.run(
            [sys.executable, "-I", str(Path(control.__file__).resolve()), "--help"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--command-cleanup-grace", result.stdout)

    def test_real_isolated_connectivity_dispatch_uses_only_mocked_socket(self):
        bootstrap = """
import runpy
import sys
from unittest.mock import MagicMock, patch

class NoSiblingImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ("guest_allocations", "host_metadata"):
            raise AssertionError("connectivity probe imported an optional helper")
        return None

script = sys.argv[1]
sys.meta_path.insert(0, NoSiblingImports())
sys.argv = [script, "--connectivity-only"]
with patch("socket.create_connection", return_value=MagicMock()) as connect:
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as error:
        if error.code != 0:
            raise
    connect.assert_called_once_with(("github.com", 443), timeout=3)
"""
        result = subprocess.run(
            [sys.executable, "-I", "-c", bootstrap, str(Path(control.__file__).resolve())],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["success"])


class GuestStateTests(unittest.TestCase):
    def test_missing_and_invalid_state_never_sample_guest_or_export_input(self):
        for content, status in (
            (FileNotFoundError("private-state-path"), "pending_state"),
            (b"x" * (control.GUEST_STATE_BYTE_LIMIT + 1), "state_truncated"),
            (b'{"namespace": "private-token"', "state_invalid_json"),
            (b'["private-token"]', "state_invalid_namespace"),
            (b'{"namespace": "../private-token"}', "state_invalid_namespace"),
            (b'{"other": "private-token"}', "state_invalid_namespace"),
        ):
            with (
                self.subTest(status=status),
                patch.object(control, "read_guest_state") as read,
                patch.object(guest_allocations, "sample") as helper,
            ):
                if isinstance(content, Exception):
                    read.side_effect = content
                else:
                    read.return_value = content
                observed = control.sample_guest_state(Path("mock-summary.json"))
            self.assertEqual(observed, {"namespace": None, "status": status})
            helper.assert_not_called()
            self.assertNotIn("private", json.dumps(observed))

    def test_valid_namespace_only_is_passed_to_reviewed_helper(self):
        namespace = "trident-b2-" + "a" * 32
        summary = {"namespace": namespace, "token": "private", "path": "/unrelated"}
        expected = {
            "namespace": namespace, "status": "ok",
            "root_filesystem": {"status": "ok"},
            "paths": {"libvirt": {"status": "absent", "allocated_bytes": None}},
        }
        with (
            patch.object(control, "read_guest_state", return_value=json.dumps(summary).encode()),
            patch.object(guest_allocations, "sample", return_value=expected) as helper,
        ):
            observed = control.sample_guest_state(Path("mock-summary.json"))
        helper.assert_called_once_with(namespace)
        self.assertEqual(observed, expected)
        self.assertNotIn("private", json.dumps(observed))
        self.assertNotIn("unrelated", json.dumps(observed))

    def test_valid_owned_storage_directory_is_forwarded_without_unrelated_state(self):
        namespace = "trident-b2-" + "a" * 32
        storage = "/mnt/storage/trident-functional-123-2/guest-storage"
        summary = {"namespace": namespace, "storageDirectory": storage, "token": "private"}
        expected = {
            "namespace": namespace, "status": "ok", "root_filesystem": {"status": "ok"},
            "paths": {
                "libvirt": {"status": "ok", "path": f"{storage}/{namespace}", "allocated_bytes": 512},
                "nvram": {"status": "absent", "path": f"{storage}/{namespace}-nvram", "allocated_bytes": None},
            },
        }

        def revised_helper(namespace, storage_directory=None):
            pass

        helper = create_autospec(revised_helper, return_value=expected)
        with (
            patch.object(control, "read_guest_state", return_value=json.dumps(summary).encode()),
            patch.object(guest_allocations, "sample", helper),
        ):
            observed = control.sample_guest_state(Path("mock-summary.json"))
        helper.assert_called_once_with(namespace, storage_directory=storage)
        self.assertEqual(observed, expected)
        self.assertNotIn("private", json.dumps(observed))

    def test_missing_or_null_storage_directory_preserves_legacy_helper_call(self):
        namespace = "trident-b2-" + "a" * 32
        for summary in (
            {"namespace": namespace},
            {"namespace": namespace, "storageDirectory": None},
        ):
            with (
                self.subTest(summary=summary),
                patch.object(control, "read_guest_state", return_value=json.dumps(summary).encode()),
                patch.object(
                    guest_allocations, "sample",
                    return_value={"namespace": namespace, "status": "ok"},
                ) as helper,
            ):
                observed = control.sample_guest_state(Path("mock-summary.json"))
            helper.assert_called_once_with(namespace)
            self.assertEqual(observed["status"], "ok")

    def test_invalid_storage_directory_never_samples_or_falls_back_to_root(self):
        namespace = "trident-b2-" + "a" * 32
        for storage in (
            True, 0, [], {}, "",
            "/var/lib/libvirt",
            "/mnt/storage/trident-functional-1-2/guest-storage/",
            "/mnt/storage/trident-functional-1-2/guest-storage/../private-token",
            "/mnt/storage/trident-functional-1-2/guest-storage-private-token",
            "/mnt/storage/trident-functional-١-2/guest-storage",
        ):
            with (
                self.subTest(storage=storage),
                patch.object(
                    control, "read_guest_state",
                    return_value=json.dumps({"namespace": namespace, "storageDirectory": storage}).encode(),
                ),
                patch.object(guest_allocations, "sample") as helper,
                patch.object(guest_allocations.os, "statvfs", create=True) as filesystem,
                patch.object(guest_allocations.os, "open") as opened,
                patch.object(guest_allocations.os, "scandir") as scanned,
            ):
                observed = control.sample_guest_state(Path("mock-summary.json"))
            self.assertEqual(
                observed,
                {"namespace": namespace, "status": "state_invalid_storage_directory"},
            )
            helper.assert_not_called()
            filesystem.assert_not_called()
            opened.assert_not_called()
            scanned.assert_not_called()
            self.assertNotIn("private", json.dumps(observed))

    def test_selected_storage_with_legacy_dependency_fails_explicitly_without_fallback(self):
        namespace = "trident-b2-" + "a" * 32

        def legacy_helper(namespace):
            raise AssertionError("must not fall back to the legacy allocation path")

        with (
            patch.object(
                control, "read_guest_state",
                return_value=json.dumps({
                    "namespace": namespace,
                    "storageDirectory": "/mnt/storage/trident-functional-1-2/guest-storage",
                }).encode(),
            ),
            patch.object(guest_allocations, "sample", legacy_helper),
        ):
            observed = control.sample_guest_state(Path("mock-summary.json"))
        self.assertEqual(
            observed,
            {"namespace": namespace, "status": "helper_error", "error_class": "TypeError"},
        )

    def test_helper_errors_remain_explicit_without_raw_error_messages(self):
        namespace = "trident-b2-" + "a" * 32
        with (
            patch.object(
                control, "read_guest_state",
                return_value=json.dumps({"namespace": namespace}).encode(),
            ),
            patch.object(
                guest_allocations, "sample",
                side_effect=PermissionError("private-token /unrelated/path"),
            ),
        ):
            observed = control.sample_guest_state(Path("mock-summary.json"))
        self.assertEqual(observed["status"], "helper_error")
        self.assertEqual(observed["error_class"], "PermissionError")
        self.assertNotIn("private", json.dumps(observed))
        record = {
            "namespace": namespace, "status": "error", "paths": {},
            "root_filesystem": {
                "status": "error",
                "error": {"code": "private-token", "errno": 5, "message": "/unrelated"},
            },
        }
        with (
            patch.object(
                control, "read_guest_state",
                return_value=json.dumps({"namespace": namespace}).encode(),
            ),
            patch.object(guest_allocations, "sample", return_value=record),
        ):
            observed = control.sample_guest_state(Path("mock-summary.json"))
        self.assertEqual(
            observed["root_filesystem"]["error"], {"code": "measurement_error", "errno": 5}
        )
        self.assertNotIn("private", json.dumps(observed))
        self.assertNotIn("unrelated", json.dumps(observed))

    def test_state_reader_is_regular_nofollow_and_bounded_to_128_kib(self):
        with (
            patch.object(control.os.path, "abspath", return_value="/run-owned/reports/summary.json"),
            patch.object(control.os, "O_DIRECTORY", 0x10000, create=True),
            patch.object(control.os, "O_NOFOLLOW", 0x20000, create=True),
            patch.object(control.os, "O_NONBLOCK", 0x40000, create=True),
            patch.object(control.os, "O_CLOEXEC", 0x80000, create=True),
            patch.object(control.os, "open", side_effect=[10, 11, 12, 13]) as opened,
            patch.object(
                control.os, "fstat",
                return_value=SimpleNamespace(st_mode=control.stat.S_IFREG),
            ),
            patch.object(control.os, "read", return_value=b"x" * 131073) as read,
            patch.object(control.os, "close") as close,
        ):
            observed = control.sample_guest_state(Path("mock-summary.json"))
            self.assertTrue(all(call.args[1] & control.os.O_NOFOLLOW for call in opened.call_args_list))
        self.assertEqual(observed["status"], "state_truncated")
        self.assertEqual(
            [call.args[0] for call in opened.call_args_list],
            ["/", "run-owned", "reports", "summary.json"],
        )
        self.assertEqual(opened.call_args_list[-1].kwargs, {"dir_fd": 12})
        read.assert_called_once_with(13, 131073)
        self.assertEqual([call.args[0] for call in close.call_args_list], [10, 11, 13, 12])

    def test_state_symlinks_and_nonregular_files_are_rejected_without_reading(self):
        for failure in ("ancestor", "leaf", "nonregular"):
            with (
                self.subTest(failure=failure),
                patch.object(control.os.path, "abspath", return_value="/run-owned/reports/summary.json"),
                patch.object(control.os, "O_DIRECTORY", 0x10000, create=True),
                patch.object(control.os, "O_NOFOLLOW", 0x20000, create=True),
                patch.object(control.os, "O_NONBLOCK", 0x40000, create=True),
                patch.object(control.os, "O_CLOEXEC", 0x80000, create=True),
                patch.object(control.os, "open") as opened,
                patch.object(
                    control.os, "fstat",
                    return_value=SimpleNamespace(st_mode=control.stat.S_IFIFO),
                ),
                patch.object(control.os, "read") as read,
                patch.object(control.os, "close"),
                patch.object(guest_allocations, "sample") as helper,
            ):
                symlink = OSError(control.errno.ELOOP, "private-state-path")
                opened.side_effect = (
                    [10, symlink] if failure == "ancestor"
                    else [10, 11, 12, symlink] if failure == "leaf"
                    else [10, 11, 12, 13]
                )
                observed = control.sample_guest_state(Path("mock-summary.json"))
            self.assertEqual(
                observed["status"],
                "state_not_regular" if failure == "nonregular" else "state_symlink_rejected",
            )
            read.assert_not_called()
            helper.assert_not_called()
            self.assertNotIn("private", json.dumps(observed))


class CgroupTests(unittest.TestCase):
    def test_scalar_and_event_parsing_exports_only_allowlisted_counters(self):
        self.assertEqual(
            control.parse_cgroup_metric("memory.current", b"123\n"),
            {"status": "ok", "value": 123},
        )
        for name in control.CGROUP_MAX_METRICS:
            self.assertEqual(
                control.parse_cgroup_metric(name, b"max\n"),
                {"status": "ok", "value": "max"},
            )
        observed = control.parse_cgroup_metric(
            "memory.events",
            b"low 0\nhigh 1\nmax 2\noom 3\noom_kill 4\noom_group_kill 5\n"
            b"private secret-token\nsock_throttled 6\n",
        )
        self.assertEqual(observed["status"], "ok")
        self.assertEqual(observed["counts"]["oom_group_kill"], 5)
        self.assertEqual(set(observed["counts"]), set(control.CGROUP_METRICS["memory.events"]))
        self.assertNotIn("secret", json.dumps(observed))
        self.assertEqual(
            control.parse_cgroup_metric("pids.events", b"max 7\nother 8\n")["counts"],
            {"max": 7},
        )

    def test_missing_invalid_and_truncated_values_are_not_zero_success(self):
        for name, data in (
            ("memory.current", b""),
            ("memory.current", b"max"),
            ("pids.current", b"-1"),
            ("pids.max", b"18446744073709551616"),
            ("memory.events", b"oom_kill private-secret"),
            ("pids.events", b"max 1\nmax 2\n"),
            ("memory.current", b"\xff"),
        ):
            with self.subTest(name=name, data=data):
                self.assertEqual(
                    control.parse_cgroup_metric(name, data), {"status": "invalid"}
                )
        observed = control.parse_cgroup_metric("memory.events", b"oom_kill 0\n")
        self.assertEqual(observed["status"], "partial")
        self.assertIn("oom_group_kill", observed["missing_keys"])
        self.assertNotIn("oom_group_kill", observed["counts"])
        self.assertEqual(
            control.parse_cgroup_metric("memory.current", b"1" * 4097),
            {"status": "truncated"},
        )
        with self.assertRaises(control.ControlError):
            control.parse_cgroup_metric("cgroup.procs", b"123")

    def test_only_exact_listener_group_is_read_with_partial_metrics_explicit(self):
        listener = {"cgroup": ["0::/system.slice/CloudTest.Worker.service"]}

        def metric(directory, name):
            self.assertEqual(directory, 70)
            if name == "memory.high":
                raise PermissionError("private path")
            if name == "pids.events":
                raise FileNotFoundError("private path")
            return {"status": "ok", "value": 1}

        with (
            patch.object(control, "open_cgroup_directory", return_value=70) as directory,
            patch.object(control, "read_cgroup_metric", side_effect=metric) as read,
            patch.object(control.os, "close") as close,
        ):
            observed = control.listener_cgroup_metrics(listener)
        directory.assert_called_once_with(["system.slice", "CloudTest.Worker.service"])
        self.assertEqual([call.args[1] for call in read.call_args_list], list(control.CGROUP_METRICS))
        close.assert_called_once_with(70)
        self.assertEqual(observed["observed_cgroup"], "/system.slice/CloudTest.Worker.service")
        self.assertEqual(observed["status"], "partial")
        self.assertEqual(observed["metrics"]["memory.high"]["status"], "permission_denied")
        self.assertEqual(observed["metrics"]["pids.events"]["status"], "missing")
        self.assertNotIn("private", json.dumps(observed))

    def test_unowned_ambiguous_and_traversal_paths_never_open_any_directory(self):
        records = [
            [],
            ["5:memory:/other"],
            ["0::/one", "0::/two"],
            ["0::relative"],
            ["0::/../other"],
            ["0::/one/../../other"],
            ["0::/one//other"],
            ["0::/one/./other"],
            ["0::/one\\other"],
            ["0::/one\x00other"],
            ["0::/" + "/".join(["one"] * 65)],
        ]
        with patch.object(control, "open_cgroup_directory") as directory:
            for cgroup in records:
                with self.subTest(cgroup=cgroup):
                    observed = control.listener_cgroup_metrics({"cgroup": cgroup})
                    self.assertNotEqual(observed["status"], "ok")
                    self.assertEqual(observed["metrics"], {})
            self.assertEqual(control.listener_cgroup_metrics(None)["status"], "unavailable")
        directory.assert_not_called()

    def test_descriptor_walk_rejects_symlinks_at_every_ancestor(self):
        for fail_at in ("sys", "fs", "cgroup", "system.slice", "runner.service", None):
            opened = []
            descriptors = []

            def open_directory(name, flags, **kwargs):
                opened.append(name)
                self.assertTrue(flags & control.os.O_NOFOLLOW)
                self.assertTrue(flags & control.os.O_DIRECTORY)
                if name != "/":
                    self.assertEqual(kwargs["dir_fd"], descriptors[-1])
                if name == fail_at:
                    raise OSError("private symlink path")
                descriptor = 10 + len(descriptors)
                descriptors.append(descriptor)
                return descriptor

            with (
                self.subTest(fail_at=fail_at),
                patch.object(control.os, "O_DIRECTORY", 0x10000, create=True),
                patch.object(control.os, "O_NOFOLLOW", 0x20000, create=True),
                patch.object(control.os, "O_CLOEXEC", 0x40000, create=True),
                patch.object(control.os, "open", side_effect=open_directory),
                patch.object(control.os, "close") as close,
            ):
                if fail_at:
                    with self.assertRaises(OSError):
                        control.open_cgroup_directory(["system.slice", "runner.service"])
                    self.assertEqual(opened[-1], fail_at)
                    self.assertEqual(close.call_count, len(descriptors))
                else:
                    descriptor = control.open_cgroup_directory(["system.slice", "runner.service"])
                    self.assertEqual(descriptor, descriptors[-1])
                    self.assertEqual(opened, ["/", "sys", "fs", "cgroup", "system.slice", "runner.service"])
                    self.assertEqual(close.call_count, len(descriptors) - 1)

    def test_metric_reads_are_nofollow_regular_bounded_and_closed(self):
        with (
            patch.object(control.os, "O_NOFOLLOW", 0x20000, create=True),
            patch.object(control.os, "O_NONBLOCK", 0x40000, create=True),
            patch.object(control.os, "O_CLOEXEC", 0x80000, create=True),
            patch.object(control.os, "open", return_value=80) as opened,
            patch.object(control.os, "fstat", return_value=SimpleNamespace(st_mode=control.stat.S_IFREG)),
            patch.object(control.os, "read", return_value=b"x" * 4097) as read,
            patch.object(control.os, "close") as close,
        ):
            observed = control.read_cgroup_metric(70, "memory.events")
            self.assertTrue(opened.call_args.args[1] & control.os.O_NOFOLLOW)
            self.assertTrue(opened.call_args.args[1] & control.os.O_NONBLOCK)
        self.assertEqual(observed, {"status": "truncated"})
        self.assertEqual(opened.call_args.args[0], "memory.events")
        self.assertEqual(opened.call_args.kwargs, {"dir_fd": 70})
        read.assert_called_once_with(80, 4097)
        close.assert_called_once_with(80)

    def test_group_directory_failures_do_not_read_metrics_or_dump_error_details(self):
        for error, status in (
            (FileNotFoundError("private"), "missing"),
            (PermissionError("private"), "permission_denied"),
            (OSError("private"), "inaccessible"),
        ):
            with (
                patch.object(control, "open_cgroup_directory", side_effect=error),
                patch.object(control, "read_cgroup_metric") as read,
            ):
                observed = control.listener_cgroup_metrics({"cgroup": ["0::/runner.service"]})
            self.assertEqual(observed["status"], status)
            self.assertEqual(observed["metrics"], {})
            self.assertNotIn("private", json.dumps(observed))
            read.assert_not_called()


class CommandTests(unittest.TestCase):
    def test_live_group_membership_is_filtered_to_owned_group_and_ignores_zombies(self):
        child = SimpleNamespace(pid=80)
        with (
            patch.object(control, "command_exited", return_value=True),
            patch.object(
                control, "read_command",
                return_value={"text": "80 Z\n81 S\n", "truncated": False},
            ) as read,
        ):
            self.assertFalse(control.command_group_has_live_members(child))
            read.assert_called_once_with(["ps", "-s", "80", "-o", "pgid=,stat="])
        with (
            patch.object(control, "command_exited", return_value=True),
            patch.object(
                control, "read_command",
                return_value={"text": "80 Z\n80 S\n", "truncated": False},
            ),
        ):
            self.assertTrue(control.command_group_has_live_members(child))

    def test_observation_collection_keeps_original_cgroup_and_never_uses_replacement_logs(self):
        original = Clock().sample(None, None)["runner_processes"]["listener"]
        replacement = copy.deepcopy(original)
        replacement["pid"] = 99
        for present in (True, False):
            with (
                self.subTest(present=present),
                patch.object(control, "read_text", return_value={"text": "boot-a\n"}),
                patch.object(control, "read_command", return_value={"returncode": 1}),
                patch.object(control.os, "statvfs", side_effect=OSError("private"), create=True),
                patch.object(control, "runner_processes", return_value={"listener": replacement}),
                patch.object(
                    control, "process_identity",
                    return_value=original if present else replacement,
                ) as identity,
                patch.object(control, "runner_error_counts", return_value={"status": "inaccessible"}) as logs,
                patch.object(control, "listener_cgroup_metrics", return_value={"status": "unavailable"}) as cgroup,
                patch.object(control, "runner_version", return_value={"status": "unconfirmed"}),
                patch.object(control, "bounded_connectivity_probe", return_value={"success": True}),
            ):
                sample = control.collect(Path("mock"), "original.service", original_listener=original)
            identity.assert_called_once_with(original["pid"])
            logs.assert_called_once_with(original if present else None)
            cgroup.assert_called_once_with(original)
            self.assertEqual(sample["runner_processes"]["listener"], replacement)
            self.assertEqual(
                sample["original_listener_status"],
                "identity_verified" if present else "unavailable_or_changed",
            )
            self.assertNotIn("private", json.dumps(sample))

    def test_collection_keeps_only_process_names_and_allowed_service_properties(self):
        filesystem = SimpleNamespace(
            f_blocks=100, f_bfree=10, f_frsize=4096, f_bavail=8, f_ffree=20
        )
        root_filesystem = SimpleNamespace(
            f_blocks=200, f_bfree=20, f_frsize=4096, f_bavail=15, f_ffree=40
        )
        commands = [
            {"text": "\n".join(["runner"] * 100), "truncated": False},
            {
                "text": (
                    "ActiveState=active\nSubState=running\nMainPID=12\n"
                    "NRestarts=0\nExecMainStartTimestampMonotonic=100\n"
                    "MemoryMax=infinity\nMemoryHigh=infinity\nTasksMax=100\n"
                    "KillMode=control-group\nRuntimeMaxUSec=infinity\nWatchdogUSec=0\n"
                    "Environment=private\nExecStart=private\n"
                ),
                "truncated": False,
            },
        ]
        with (
            patch.object(control, "read_text", return_value={"text": "boot-a\n"}),
            patch.object(control, "read_command", side_effect=commands) as command,
            patch.object(
                control.os, "statvfs",
                side_effect=[filesystem, root_filesystem], create=True,
            ),
            patch.object(
                control.os, "stat",
                side_effect=[SimpleNamespace(st_dev=7), SimpleNamespace(st_dev=8)],
            ),
            patch.object(control.time, "time", return_value=10000),
            patch.object(control.time, "monotonic", return_value=1000),
            patch.object(control.os, "getpid", return_value=42),
            patch.object(
                control,
                "runner_processes",
                return_value=Clock().sample(None, None)["runner_processes"],
            ),
            patch.object(
                control, "runner_error_counts", return_value={"status": "no_files"}
            ),
            patch.object(
                control, "bounded_connectivity_probe", return_value={"success": True}
            ),
            patch.object(
                control, "runner_version", return_value={"status": "unconfirmed"}
            ),
            patch.object(
                control, "listener_cgroup_metrics", return_value={"status": "unavailable"}
            ) as cgroup,
        ):
            sample = control.collect(Path("mock-reports"), "runner.service")
        self.assertEqual(len(sample["processes"]["names"]), 64)
        self.assertTrue(sample["processes"]["truncated"])
        self.assertEqual(command.call_args_list[0].args[0], ["ps", "-eo", "comm="])
        self.assertEqual(
            set(sample["runner_service"]["properties"]), set(control.SERVICE_PROPERTIES)
        )
        self.assertNotIn("private", json.dumps(sample))
        self.assertEqual(sample["filesystem"]["available_bytes"], 32768)
        self.assertEqual(sample["filesystem"]["device"], 7)
        self.assertEqual(
            sample["root_filesystem"],
            {
                "status": "ok", "device": 8, "total_bytes": 819200,
                "free_bytes": 81920, "available_bytes": 61440, "free_inodes": 40,
            },
        )
        cgroup.assert_called_once_with(sample["runner_processes"]["listener"])
        self.assertEqual(sample["listener_cgroup"]["status"], "unavailable")

    def test_collection_survives_optional_command_failures(self):
        with (
            patch.object(control, "read_text", return_value={"text": "1000 0\n"}),
            patch.object(control, "read_command", return_value={"returncode": 1}),
            patch.object(
                control.os, "statvfs", side_effect=OSError("private"), create=True
            ),
            patch.object(control.time, "time", return_value=10000),
            patch.object(control.time, "monotonic", return_value=1000),
            patch.object(
                control,
                "runner_processes",
                return_value=Clock().sample(None, None)["runner_processes"],
            ),
            patch.object(
                control, "runner_error_counts", return_value={"status": "no_files"}
            ),
            patch.object(
                control, "bounded_connectivity_probe", return_value={"success": False}
            ),
            patch.object(
                control, "runner_version", return_value={"status": "unconfirmed"}
            ),
            patch.object(
                control, "listener_cgroup_metrics", return_value={"status": "unavailable"}
            ),
        ):
            sample = control.collect(Path("mock-reports"), "runner.service")
        control.verify_identity(None, sample)
        self.assertEqual(sample["runner_service"], {"returncode": 1})
        self.assertEqual(sample["filesystem"], {"error": "OSError"})
        self.assertEqual(
            sample["root_filesystem"],
            {"status": "inaccessible", "error_class": "OSError"},
        )
        self.assertNotIn("private", json.dumps(sample))

    def test_failed_missing_and_timed_out_commands_do_not_dump_output(self):
        for result in (
            subprocess.CompletedProcess([], 1, "private output", "private stderr"),
            FileNotFoundError("private path"),
            subprocess.TimeoutExpired("private argument", 5, output="private output"),
        ):
            with patch.object(control.subprocess, "run") as run:
                if isinstance(result, Exception):
                    run.side_effect = result
                else:
                    run.return_value = result
                observed = control.read_command(["ps", "-eo", "comm="])
                self.assertNotIn("private", json.dumps(observed))
                self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_successful_output_is_bounded(self):
        result = subprocess.CompletedProcess([], 0, "x" * 70000, "ignored")
        with patch.object(control.subprocess, "run", return_value=result):
            observed = control.read_command(["ps", "-eo", "comm="])
        self.assertTrue(observed["truncated"])
        self.assertEqual(len(observed["text"]), control.TEXT_LIMIT)

    def test_proc_stat_starttime_and_parent_parsing_without_arguments(self):
        fields = ["S", "10"] + ["0"] * 17 + ["200"]
        readings = [
            {"text": "20 (Runner.Worker) " + " ".join(fields), "truncated": False},
            {"text": "0::/runner.service\n", "truncated": False},
        ]
        with patch.object(control, "read_text", side_effect=readings):
            identity = control.process_identity(20)
        self.assertEqual(identity["parent_pid"], 10)
        self.assertEqual(identity["starttime_ticks"], 200)
        self.assertEqual(identity["cgroup"], ["0::/runner.service"])

    def test_runner_ancestry_is_bounded_and_requires_listener(self):
        def ancestry(pid):
            return {
                "pid": pid,
                "parent_pid": pid + 1,
                "name": "python",
            }

        with patch.object(control, "process_identity", side_effect=ancestry) as read:
            result = control.runner_processes(1)
        self.assertEqual(read.call_count, 64)
        self.assertIn("error", result)


class AdditionalDiagnosticsTests(unittest.TestCase):
    def test_renewal_path_is_qualified_without_exporting_request_identifiers(self):
        for message, expected in (
            (
                "Successfully renew job 12345678-1234-abcd-1234-1234567890ab, "
                "job is valid till private-date", "run_service",
            ),
            ("Successfully renew job request 123456789, job is valid till private-date", "classic"),
            ("Successfully renew job secret-id, job is valid till private-date", "unknown"),
            (
                "Successfully renew job 12345678-1234-abcd-1234-1234567890abextra, "
                "job is valid till private-date", "unknown",
            ),
        ):
            with self.subTest(expected=expected):
                observed = control.error_counts(
                    ("[2026-12-05T01:00:00Z INFO JobDispatcher] " + message).encode()
                )
                self.assertEqual(observed["last_successful_renewal"]["path"], expected)
                self.assertIsNone(observed["last_successful_renewal"]["valid_till"])
                for secret in ("123456", "secret-id", "private-date", "JobDispatcher"):
                    self.assertNotIn(secret, json.dumps(observed))

    def test_version_fallback_uses_only_bounded_strict_runner_headers(self):
        data = (
            b"[2026-12-05T01:00:00Z INFO Runner] Version: 2.338.2\n"
            b"[2026-12-05T01:00:01Z INFO Runner] Runner version: '2.338.2'\n"
            b"[2026-12-05T01:00:02Z INFO Worker] Version: 9.9.9\n"
            b"[2026-99-05T01:00:03Z INFO Runner] Version: 9.9.9\n"
            b"[2026-12-05T01:00:04Z INFO Runner] Version: 9.9.9 secret-token\n"
        )
        source = control.error_counts(data)
        self.assertEqual(source["runner_version_headers"], ["2.338.2"])
        with patch.object(control, "read_text") as read:
            observed = control.runner_version({"pid": 10}, {"sources": [source]})
        read.assert_not_called()
        self.assertEqual(observed["declared_version"], "2.338.2")
        self.assertEqual(observed["metadata_source"], "bounded_listener_log_header")
        self.assertFalse(observed["exact_deployed_version_confirmed"])
        self.assertNotIn("secret", json.dumps(observed))
        self.assertNotIn("9.9.9", json.dumps(observed))
        observed = control.runner_version(
            {"pid": 10},
            {"sources": [source, {"runner_version_headers": ["2.300.1"]}]},
        )
        self.assertEqual(observed["status"], "ambiguous_log_headers")
        self.assertNotIn("declared_version", observed)

    def test_tagged_runner_default_datetimeoffset_renewal_format_is_sanitized(self):
        for value, expected in (
            ("12/05/2026 01:10:00 +00:00", "2026-12-05T01:10:00Z"),
            ("12/5/2026 1:10:00 AM +00:00", "2026-12-05T01:10:00Z"),
            ("12/5/2026 1:10:00 PM -08:00", "2026-12-05T13:10:00-08:00"),
        ):
            with self.subTest(value=value):
                observed = control.error_counts(
                    (
                        "[2026-12-05T00:59:00Z INFO Runner] Culture: en-US\n"
                        "[2026-12-05T01:00:00Z INFO JobDispatcher] "
                        f"Successfully renew job secret-id, job is valid till {value}\n"
                    ).encode()
                )
                self.assertEqual(
                    observed["last_successful_renewal"],
                    {
                        "timestamp": "2026-12-05T01:00:00Z",
                        "valid_till": expected,
                        "path": "unknown",
                    },
                )
                self.assertEqual(observed["category_counts"]["renewal_success"], 1)
                self.assertNotIn("secret", json.dumps(observed))
                self.assertNotIn("JobDispatcher", json.dumps(observed))

    def test_default_datetimeoffset_rejects_invalid_ambiguous_and_partial_forms(self):
        for value in (
            "31/12/2026 01:10:00 +00:00",
            "12/05/2026 01:10:00",
            "02/30/2026 01:10:00 +00:00",
            "12/05/2026 01:10:00 +99:00",
            "12/05/2026 25:10:00 +00:00",
            "12/05/2026 13:10:00 PM +00:00",
            "12/05/2026 01:10:00 +00:00secret",
            "private-token",
        ):
            with self.subTest(value=value):
                observed = control.error_counts(
                    (
                        "[2026-12-05T00:59:00Z INFO Runner] Culture: en-US\n"
                        "[2026-12-05T01:00:00Z INFO JobDispatcher] "
                        f"Successfully renew job secret-id, job is valid till {value}\n"
                    ).encode()
                )
                self.assertIsNone(observed["last_successful_renewal"]["valid_till"])
                self.assertEqual(observed["category_counts"]["renewal_success"], 1)
                self.assertNotIn("secret", json.dumps(observed))

    def test_numeric_expiry_without_confirmed_culture_remains_explicitly_missing(self):
        for header in ("", "[2026-12-05T00:59:00Z INFO Runner] Culture: en-GB\n"):
            observed = control.error_counts(
                (
                    header
                    + "[2026-12-05T01:00:00Z INFO JobDispatcher] "
                    "Successfully renew job secret-id, job is valid till "
                    "12/05/2026 01:10:00 +00:00\n"
                ).encode()
            )
            self.assertIsNone(observed["last_successful_renewal"]["valid_till"])
            self.assertNotIn("secret", json.dumps(observed))

    def test_successful_renewal_preserves_only_strict_iso_valid_till(self):
        data = (
            b"[2026-12-05T01:00:00Z INFO Runner] Successfully renew job "
            b"secret-job-id, job is valid till 2026-12-05T01:10:00Z "
            b"https://private.example/?token=secret\n"
            b"[2026-12-05T01:00:01Z WARN Runner] Failed to renew job secret-id\n"
            b"[2026-12-05T01:00:02Z INFO Runner] NullReferenceException secret\n"
            b"[2026-12-05T01:00:03Z INFO Runner] "
            b"Lock renewal has run out of retry secret\n"
            b"[2026-12-05T01:00:04Z INFO Runner] CancelRequest secret\n"
            b"[2026-12-05T01:00:05Z INFO Runner] Abandoned secret-job-id\n"
            b"[2026-12-05T01:00:06Z ERR Runner] WorkerDispatch failed "
            b"https://private.example secret\n"
        )
        observed = control.error_counts(data)
        self.assertEqual(
            observed["last_successful_renewal"],
            {
                "timestamp": "2026-12-05T01:00:00Z",
                "valid_till": "2026-12-05T01:10:00Z",
                "path": "unknown",
            },
        )
        for category in control.FIXED_EVENT_PATTERNS:
            self.assertEqual(observed["category_counts"][category], 1)
        self.assertEqual(
            observed["timestamp_counts"]["2026-12-05T01:00:05Z"], {"abandoned": 1}
        )
        self.assertEqual(
            observed["timestamp_counts"]["2026-12-05T01:00:06Z"],
            {"worker_dispatch_failed": 1},
        )
        for secret in ("secret", "private", "https", "job-id", "INFO", "Runner"):
            self.assertNotIn(secret, json.dumps(observed))

    def test_latest_success_drops_non_iso_or_invalid_valid_till(self):
        data = (
            b"[2026-12-05T01:00:00Z INFO] Successfully renew job, "
            b"valid till 2026-12-05T01:10:00Z\n"
            b"[2026-12-05T01:00:01Z INFO] Successfully renew job, "
            b"valid till private-secret\n"
        )
        observed = control.error_counts(data)
        self.assertEqual(
            observed["last_successful_renewal"],
            {"timestamp": "2026-12-05T01:00:01Z", "valid_till": None, "path": "unknown"},
        )
        invalid = control.error_counts(
            b"[2026-12-05T01:00:01Z INFO] Successfully renew job, "
            b"valid till 2026-99-99T01:10:00Z\n"
        )
        self.assertIsNone(invalid["last_successful_renewal"]["valid_till"])

    def test_runner_version_uses_metadata_not_directory_name(self):
        with (
            patch.object(
                control.os,
                "readlink",
                return_value="/runner/bin.2.338.2/Runner.Listener",
            ),
            patch.object(
                control,
                "read_text",
                return_value={
                    "text": json.dumps(
                        {
                            "libraries": {
                                "Runner.Listener/2.300.1": {},
                                "secret-token/9.9.9": {},
                            },
                            "url": "https://private.example",
                        }
                    ),
                    "truncated": False,
                },
            ),
        ):
            observed = control.runner_version({"pid": 10})
        self.assertEqual(observed["declared_version"], "2.300.1")
        self.assertFalse(observed["exact_deployed_version_confirmed"])
        self.assertNotIn("2.338.2", json.dumps(observed))
        self.assertNotIn("secret", json.dumps(observed))
        self.assertNotIn("private", json.dumps(observed))
        with (
            patch.object(
                control.os, "readlink", return_value="/runner/bin/Runner.Listener"
            ),
            patch.object(
                control,
                "read_text",
                return_value={"text": "private", "truncated": True},
            ),
        ):
            observed = control.runner_version({"pid": 10})
        self.assertNotIn("declared_version", observed)
        self.assertEqual(observed["status"], "inaccessible_or_bounded")

    def test_unit_discovery_uses_cgroup_and_rejects_ambiguity(self):
        self.assertEqual(
            control.discover_runner_unit(
                {"cgroup": ["0::/system.slice/actions.runner.test.service"]}
            ),
            "actions.runner.test.service",
        )
        for listener in (
            None,
            {"cgroup": ["0::/user.slice/session.scope"]},
            {"cgroup": ["0::/first.service/second.service"]},
        ):
            with self.assertRaisesRegex(control.ControlError, "supply --runner-unit"):
                control.discover_runner_unit(listener)

    def test_connectivity_success_and_errors_only_emit_fixed_metadata(self):
        connection = MagicMock()
        with (
            patch.object(
                control.socket, "create_connection", return_value=connection
            ) as connect,
            patch.object(control.time, "monotonic", side_effect=[1.0, 1.25]),
        ):
            observed = control.connectivity_probe()
        connect.assert_called_once_with(("github.com", 443), timeout=3)
        self.assertEqual(
            observed,
            {"success": True, "error_class": None, "duration_seconds": 0.25},
        )
        with (
            patch.object(
                control.socket,
                "create_connection",
                side_effect=TimeoutError("https://secret.example/token=private"),
            ),
            patch.object(control.time, "monotonic", side_effect=[2.0, 1.0]),
        ):
            observed = control.connectivity_probe()
        self.assertEqual(observed["duration_seconds"], 0)
        self.assertEqual(observed["error_class"], "TimeoutError")
        self.assertFalse(observed["success"])
        self.assertNotIn("secret", json.dumps(observed))

    def test_probe_child_deadline_bounds_dns_and_drops_extra_output(self):
        for output in (
            json.dumps(
                {
                    "success": True,
                    "error_class": None,
                    "duration_seconds": "private",
                    "url": "https://secret.example/token=private",
                }
            ),
            '{"success":false,"error_class":"private credential"}',
            "private output",
            "x" * 1025,
        ):
            with (
                patch.object(
                    control.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, output, "private"),
                ) as run,
                patch.object(control.time, "monotonic", side_effect=[1.0, 1.5]),
            ):
                observed = control.bounded_connectivity_probe()
            self.assertEqual(run.call_args.kwargs["timeout"], 4)
            self.assertEqual(observed["duration_seconds"], 0.5)
            self.assertNotIn("private", json.dumps(observed))
            self.assertEqual(
                set(observed), {"success", "error_class", "duration_seconds"}
            )
        with (
            patch.object(
                control.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("private", 4),
            ),
            patch.object(control.time, "monotonic", side_effect=[1.0, 5.0]),
        ):
            self.assertFalse(control.bounded_connectivity_probe()["success"])

    def test_error_counts_never_emit_tokens_urls_or_raw_lines(self):
        data = (
            b"[2026-12-05T01:00:00Z WARN Runner] heartbeat session lease renewal "
            b"auth failed Authorization: Bearer ghp_private "
            b"https://private.example/?token=secret\n"
            b"[2026-12-05 01:00:01.123Z ERR Runner] RenewJob failed\n"
            b"[2026-12-05T01:00:02Z INFO Runner] session lease auth heartbeat renewal\n"
            b"[2026-99-99T01:00:03Z ERROR Runner] authentication failed secret\n"
        )
        observed = control.error_counts(data)
        self.assertEqual(observed["category_counts"]["renewal"], 2)
        self.assertEqual(observed["category_counts"]["auth"], 2)
        self.assertEqual(observed["category_counts"]["heartbeat"], 1)
        self.assertEqual(len(observed["timestamp_counts"]), 2)
        for secret in (
            "ghp_",
            "private",
            "secret",
            "https",
            "Bearer",
            "Runner",
            "WARN",
        ):
            self.assertNotIn(secret, json.dumps(observed))
        self.assertEqual(
            observed["timestamp_counts"]["2026-12-05T01:00:01.123000Z"],
            {"renewal": 1},
        )

    def test_error_count_input_bound_excludes_later_errors(self):
        observed = control.error_counts(
            b"x" * control.LOG_BYTE_LIMIT + b"\nERROR heartbeat failed\n"
        )
        self.assertEqual(sum(observed["category_counts"].values()), 0)
        self.assertEqual(observed["timestamp_counts"], {})

    def entry(self, name, mtime):
        return SimpleNamespace(
            name=name,
            path="private-directory/" + name,
            is_file=lambda **kw: True,
            stat=lambda **kw: SimpleNamespace(st_mtime_ns=mtime),
        )

    def test_log_discovery_reads_only_newest_two_and_never_emits_paths(self):
        directory = MagicMock()
        directory.__enter__.return_value = iter(
            [self.entry(f"Runner_{index}.log", index) for index in range(4)]
        )
        with (
            patch.object(
                control.os, "readlink", return_value="/runner/bin/Runner.Listener"
            ),
            patch.object(control.os, "scandir", return_value=directory),
            patch.object(
                control, "read_log_tail", return_value=b"ERROR heartbeat failed\n"
            ) as read,
        ):
            observed = control.runner_error_counts({"pid": 10})
        self.assertEqual(read.call_count, 2)
        self.assertTrue(read.call_args_list[0].args[0].endswith("Runner_3.log"))
        self.assertTrue(read.call_args_list[1].args[0].endswith("Runner_2.log"))
        self.assertEqual(observed["source_count"], 2)
        self.assertNotIn("private-directory", json.dumps(observed))
        self.assertNotIn(".log", json.dumps(observed))

    def test_log_directory_limit_and_inaccessible_files_are_explicit(self):
        directory = MagicMock()
        directory.__enter__.return_value = iter(
            [
                self.entry(f"Runner_{index}.log", index)
                for index in range(control.LOG_DIRECTORY_LIMIT + 100)
            ]
        )
        with (
            patch.object(
                control.os, "readlink", return_value="/runner/bin/Runner.Listener"
            ),
            patch.object(control.os, "scandir", return_value=directory),
            patch.object(control, "read_log_tail", side_effect=OSError("private path")),
        ):
            observed = control.runner_error_counts({"pid": 10})
        self.assertTrue(observed["directory_limited"])
        self.assertEqual(observed["status"], "partial")
        self.assertEqual(observed["source_count"], 2)
        self.assertNotIn("private", json.dumps(observed))

    def test_no_logs_and_missing_executable_have_explicit_status(self):
        directory = MagicMock()
        directory.__enter__.return_value = iter([])
        with (
            patch.object(
                control.os, "readlink", return_value="/runner/bin/Runner.Listener"
            ),
            patch.object(control.os, "scandir", return_value=directory),
        ):
            self.assertEqual(
                control.runner_error_counts({"pid": 10})["status"], "no_files"
            )
        with patch.object(control.os, "readlink", side_effect=OSError("private path")):
            observed = control.runner_error_counts({"pid": 10})
        self.assertEqual(observed["status"], "inaccessible")
        self.assertNotIn("private", json.dumps(observed))

    def test_log_tail_reads_at_most_64k_and_excludes_partial_line(self):
        with (
            patch.object(control.os, "O_NOFOLLOW", 0, create=True),
            patch.object(control.os, "O_NONBLOCK", 0, create=True),
            patch.object(control.os, "open", return_value=99),
            patch.object(
                control.os,
                "fstat",
                return_value=SimpleNamespace(
                    st_mode=control.stat.S_IFREG,
                    st_size=control.LOG_BYTE_LIMIT + 10,
                ),
            ),
            patch.object(control.os, "lseek") as seek,
            patch.object(
                control.os, "read", return_value=b"partial\nERROR lease failed\n"
            ) as read,
            patch.object(control.os, "close") as close,
        ):
            data = control.read_log_tail(Path("private.log"))
        read.assert_called_once_with(99, 65536)
        seek.assert_called_once_with(99, 10, control.os.SEEK_SET)
        close.assert_called_once_with(99)
        self.assertEqual(data, b"ERROR lease failed\n")


@unittest.skipUnless(
    sys.platform.startswith("linux") and os.name == "posix",
    "requires real Linux waitid, process groups and orphan reaping",
)
class PosixCommandTests(unittest.TestCase):
    def _exercise_owned_group(
        self, normal_completion, cleanup_grace=5, slow_handler=False
    ):
        # This process-local flag is restored after reaping only the known
        # fixture orphan, avoiding dependence on a container's PID 1 behavior.
        set_subreaper, get_subreaper = 36, 37
        libc = ctypes.CDLL(None, use_errno=True)
        previous = ctypes.c_int()
        self.assertEqual(
            libc.prctl(get_subreaper, ctypes.byref(previous), 0, 0, 0), 0
        )
        self.assertEqual(libc.prctl(set_subreaper, 1, 0, 0, 0), 0)
        child = None
        descendant = None
        descendant_fd = None
        reaper = None
        stop_reaper = threading.Event()
        orphan_reaped = threading.Event()
        orphan_status = []
        program = """
import os
from pathlib import Path
import signal
import sys
import time

root = Path(sys.argv[1])
if sys.argv[2] == "grace":
    def cleanup(number, frame):
        time.sleep(7)
        (root / "cleanup-done").write_text("done", encoding="ascii")
        sys.exit(0)
    signal.signal(signal.SIGTERM, cleanup)
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (root / "ready").write_text("ready", encoding="ascii")
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        time.sleep(0.05)
    os._exit(2)
pending = root / "descendant.pending"
pending.write_text(str(pid), encoding="ascii")
pending.replace(root / "descendant")
deadline = time.monotonic() + 12
while not (root / "ready").exists() and time.monotonic() < deadline:
    time.sleep(0.01)
if sys.argv[2] == "normal":
    sys.exit(0)
while time.monotonic() < deadline:
    time.sleep(0.05)
sys.exit(2)
"""
        try:
            # Explicit dir prevents tempfile from selecting /tmp or another
            # machine-global location; only fixture-owned rendezvous files exist.
            with tempfile.TemporaryDirectory(prefix="runner-posix-", dir=".") as scratch:
                root = Path(scratch).resolve()
                try:
                    child = subprocess.Popen(
                        [
                            sys.executable, "-I", "-c", program, str(root),
                            "grace" if slow_handler else
                            "normal" if normal_completion else "cancel",
                        ],
                        shell=False,
                        start_new_session=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    ready_deadline = time.monotonic() + 3
                    while time.monotonic() < ready_deadline:
                        if (root / "descendant").exists() and (root / "ready").exists():
                            break
                        time.sleep(0.01)
                    self.assertTrue((root / "ready").exists(), "fixture startup timed out")
                    descendant = int((root / "descendant").read_text(encoding="ascii"))
                    # The descriptor pins just the fixture process for teardown;
                    # a recycled numeric PID can never be signalled accidentally.
                    descendant_fd = os.pidfd_open(descendant)

                    def reap_orphan():
                        deadline = time.monotonic() + 12
                        while not stop_reaper.is_set() and time.monotonic() < deadline:
                            try:
                                pid, status = os.waitpid(descendant, os.WNOHANG)
                            except ChildProcessError:
                                time.sleep(0.01)
                                continue
                            if pid == descendant:
                                orphan_status.append(status)
                                orphan_reaped.set()
                                return
                            time.sleep(0.01)

                    reaper = threading.Thread(target=reap_orphan)
                    reaper.start()
                    if normal_completion:
                        deadline = time.monotonic() + 2
                        while not control.command_exited(child) and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue(control.command_exited(child))
                        self.assertIsNone(child.returncode, "leader must remain unreaped")
                        observed = os.waitid(
                            os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                        )
                        self.assertEqual(observed.si_pid, child.pid)
                        self.assertEqual(observed.si_code, os.CLD_EXITED)
                        self.assertEqual(observed.si_status, 0)
                    else:
                        self.assertFalse(control.command_exited(child))
                    started = time.monotonic()
                    result = control.stop_owned_command(child, grace=cleanup_grace)
                    self.assertLess(time.monotonic() - started, 12)
                    self.assertEqual(
                        result, 0 if normal_completion or slow_handler else -signal.SIGTERM
                    )
                    if slow_handler:
                        self.assertEqual(
                            (root / "cleanup-done").read_text(encoding="ascii"), "done"
                        )
                        self.assertGreaterEqual(time.monotonic() - started, 7)
                    self.assertEqual(child.returncode, result)
                    self.assertFalse(control.command_group_exists(child))
                    self.assertTrue(orphan_reaped.wait(1), "fixture orphan was not reaped")
                    self.assertTrue(os.WIFSIGNALED(orphan_status[0]))
                    self.assertEqual(os.WTERMSIG(orphan_status[0]), signal.SIGKILL)
                finally:
                    leader_reap_failed = False
                    if descendant is None and (root / "descendant").exists():
                        descendant = int(
                            (root / "descendant").read_text(encoding="ascii")
                        )
                        try:
                            descendant_fd = os.pidfd_open(descendant)
                        except ProcessLookupError:
                            pass
                    if descendant_fd is not None:
                        try:
                            signal.pidfd_send_signal(descendant_fd, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        os.close(descendant_fd)
                    if child is not None and child.returncode is None:
                        try:
                            control.signal_owned_command(child, signal.SIGKILL)
                            child.wait(timeout=2)
                        except (control.ControlError, OSError, subprocess.TimeoutExpired):
                            leader_reap_failed = True
                    if reaper is not None:
                        reaper.join(timeout=2)
                        stop_reaper.set()
                        reaper.join(timeout=1)
                        self.assertFalse(reaper.is_alive(), "fixture reaper did not stop")
                    elif descendant is not None:
                        deadline = time.monotonic() + 2
                        while time.monotonic() < deadline:
                            try:
                                pid, _ = os.waitpid(descendant, os.WNOHANG)
                            except ChildProcessError:
                                break
                            if pid == descendant:
                                break
                            time.sleep(0.01)
                    self.assertFalse(
                        leader_reap_failed, "fixture leader exceeded bounded teardown"
                    )
        finally:
            self.assertEqual(
                libc.prctl(set_subreaper, previous.value, 0, 0, 0), 0
            )

    def test_real_normal_exit_preserves_success_and_reaps_term_ignoring_descendant(self):
        self._exercise_owned_group(normal_completion=True)

    def test_real_cancellation_reaps_leader_and_term_ignoring_descendant(self):
        self._exercise_owned_group(normal_completion=False)

    def test_real_selected_grace_preserves_cleanup_handler_longer_than_default(self):
        self._exercise_owned_group(
            normal_completion=False, cleanup_grace=10, slow_handler=True
        )


if __name__ == "__main__":
    unittest.main()
