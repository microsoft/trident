"""Mocked tests only: no Linux APIs, commands, real sleep or temporary directories."""

import copy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import idle_control as control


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
            "runner_service": {"properties": {"NRestarts": "0"}},
        }


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.files = {}
        self.messages = []
        self.patches = [
            patch.object(Path, "mkdir"),
            patch.object(Path, "resolve", lambda path: path),
            patch.object(Path, "exists", lambda path: str(path) in self.files),
            patch.object(Path, "read_text", lambda path, **kw: self.files[str(path)]),
            patch.object(control, "atomic_json", self.write),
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


class CliTests(unittest.TestCase):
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


class CommandTests(unittest.TestCase):
    def test_collection_keeps_only_process_names_and_allowed_service_properties(self):
        filesystem = SimpleNamespace(f_bfree=10, f_frsize=4096, f_bavail=8, f_ffree=20)
        commands = [
            {"text": "\n".join(["runner"] * 100), "truncated": False},
            {
                "text": (
                    "ActiveState=active\nSubState=running\nMainPID=12\n"
                    "NRestarts=0\nExecMainStartTimestampMonotonic=100\n"
                    "Environment=private\nExecStart=private\n"
                ),
                "truncated": False,
            },
        ]
        with (
            patch.object(control, "read_text", return_value={"text": "boot-a\n"}),
            patch.object(control, "read_command", side_effect=commands) as command,
            patch.object(control.os, "statvfs", return_value=filesystem, create=True),
            patch.object(control.os, "stat", return_value=SimpleNamespace(st_dev=7)),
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
        ):
            sample = control.collect(Path("mock-reports"), "runner.service")
        control.verify_identity(None, sample)
        self.assertEqual(sample["runner_service"], {"returncode": 1})
        self.assertEqual(sample["filesystem"], {"error": "OSError"})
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
                    {"timestamp": "2026-12-05T01:00:00Z", "valid_till": expected},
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
            {"timestamp": "2026-12-05T01:00:00Z", "valid_till": "2026-12-05T01:10:00Z"},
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
            {"timestamp": "2026-12-05T01:00:01Z", "valid_till": None},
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


if __name__ == "__main__":
    unittest.main()
