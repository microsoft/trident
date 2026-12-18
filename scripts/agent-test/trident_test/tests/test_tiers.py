import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import unittest
from unittest import mock

from trident_test import schema, tiers
from trident_test.common import (
    AGENT_TEST_DIR,
    EXIT_HARNESS,
    EXIT_OK,
    EXIT_TEST_FAILURE,
    HarnessError,
    UsageError,
)
from trident_test.tests.helpers import RepoTestCase


def tiers_yaml(checks: str, tools: str = "") -> str:
    return textwrap.dedent(
        """\
        schemaVersion: 1
        tools:
          present:
            check: "true"
          absent:
            check: "false"
          installable:
            check: test -x "$TRIDENT_TEST_TOOLS/bin/fake"
            install: mkdir -p "$TRIDENT_TEST_TOOLS/bin" && printf '#!/bin/sh\\n' > "$TRIDENT_TEST_TOOLS/bin/fake" && chmod +x "$TRIDENT_TEST_TOOLS/bin/fake"
        {tools}
        tiers:
          t0:
            checks:
        {checks}
        """
    ).format(checks=textwrap.indent(textwrap.dedent(checks), " " * 6), tools=tools)


class RunTierTests(RepoTestCase):
    def run_t0(self, checks: str, **kw):
        self.write({"scripts/agent-test/tiers.yaml": tiers_yaml(checks)})
        self.commit("tiers")
        code = tiers.run_tier(self.paths, "t0", echo=lambda _: None, **kw)
        result = json.loads((self.paths.results / "t0.json").read_text())
        self.assertEqual(schema.validate_named(result, "results"), [])
        return code, result

    def test_all_pass(self):
        code, result = self.run_t0(
            """\
            - name: a
              command: echo one
            - name: b
              command: "echo 'test result: ok. 4 passed; 0 failed; 2 ignored'"
              summary: cargo-test
            """
        )
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["commit"], self.git("rev-parse", "HEAD"))
        self.assertFalse(result["dirty"])
        self.assertFalse(result["partial"])
        self.assertEqual(
            result["checks"][1]["summary"], "4 passed, 0 failed, 2 ignored"
        )
        self.assertIn("one", (self.paths.out / result["checks"][0]["log"]).read_text())

    def test_tree_change_during_run_marks_result_dirty(self):
        code, result = self.run_t0(
            """\
            - name: edits-tracked-file
              command: echo changed >> README.md
            """
        )
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(result["dirty"])

    def test_inherited_cargo_target_dir_is_cleared(self):
        self.assertNotIn("CARGO_TARGET_DIR", os.environ)

    def test_failure_continues_unless_fail_fast(self):
        checks = """\
            - name: bad
              command: exit 3
            - name: good
              command: "true"
            """
        code, result = self.run_t0(checks)
        self.assertEqual(code, EXIT_TEST_FAILURE)
        self.assertEqual([c["status"] for c in result["checks"]], ["failed", "passed"])
        self.assertEqual(result["checks"][0]["exitCode"], 3)

        code, result = self.run_t0(checks, fail_fast=True)
        self.assertEqual(len(result["checks"]), 1)
        self.assertTrue(result["partial"])

    def test_preflight_rejects_missing_tool_and_low_disk(self):
        self.write(
            {
                "scripts/agent-test/tiers.yaml": tiers_yaml(
                    """\
                    - name: needs-tool
                      command: "true"
                      requires: [absent, installable]
                    - name: big
                      command: "true"
                      diskGiB: 100000
                      cacheDir: debug
                    """
                )
            }
        )
        self.commit("tiers")
        with self.assertRaises(HarnessError) as ctx:
            tiers.run_tier(self.paths, "t0", echo=lambda _: None)
        msg = str(ctx.exception)
        self.assertIn("required tool absent is not installed", msg)
        self.assertNotIn("installable", msg)
        self.assertIn("needs about 100000 GiB free", msg)
        self.assertFalse((self.paths.results / "t0.json").exists())

    def test_failed_start_removes_previous_pass(self):
        self.run_t0(
            """\
            - name: ok
              command: "true"
            """
        )
        self.write(
            {
                "scripts/agent-test/tiers.yaml": tiers_yaml(
                    """\
                    - name: needs-tool
                      command: "true"
                      requires: [absent]
                    """
                )
            }
        )
        with self.assertRaises(HarnessError):
            tiers.run_tier(self.paths, "t0", echo=lambda _: None)
        self.assertFalse((self.paths.results / "t0.json").exists())

    def test_preflight_counts_existing_cache(self):
        cache = self.repo / "target" / "debug"
        cache.mkdir(parents=True)
        (cache / "blob").write_bytes(b"x" * 4096)
        checks = [{"name": "a", "diskGiB": 4096 / tiers.GIB, "cacheDir": "debug"}]
        env = tiers.tool_env(self.paths)
        with mock.patch.dict(os.environ):
            os.environ.pop("CARGO_TARGET_DIR", None)
            with mock.patch.object(tiers.shutil, "disk_usage") as usage:
                usage.return_value = mock.Mock(free=0)
                self.assertEqual(
                    tiers.preflight(checks, {"tools": {}}, self.paths, env), []
                )
                checks[0]["diskGiB"] = 8192 / tiers.GIB
                self.assertIn(
                    "needs about",
                    tiers.preflight(checks, {"tools": {}}, self.paths, env)[0],
                )
            os.environ["CARGO_TARGET_DIR"] = str(self.tmp / "elsewhere")
            self.assertIn(
                "is not <repo>/target",
                tiers.preflight([], {"tools": {}}, self.paths, env)[0],
            )

    def test_missing_tool_or_command_is_error(self):
        code, result = self.run_t0(
            """\
            - name: needs-tool
              command: "true"
              requires: [absent]
            - name: no-such-command
              command: definitely-not-a-command-xyz
            """,
            skip_preflight=True,
        )
        self.assertEqual(code, EXIT_HARNESS)
        self.assertEqual(result["status"], "error")
        self.assertEqual(
            result["checks"][0]["summary"], "required tool absent is not installed"
        )
        self.assertEqual(result["checks"][1]["status"], "error")

    def test_tool_installed_lazily_and_on_path(self):
        code, result = self.run_t0(
            """\
            - name: uses-tool
              command: fake
              requires: [installable]
            """
        )
        self.assertEqual(code, EXIT_OK, result)
        self.assertTrue((self.paths.tools / "bin" / "fake").exists())

    def test_timeout_fails_check(self):
        with mock.patch.object(tiers, "KILL_GRACE_SECONDS", 1):
            code, result = self.run_t0(
                """\
                - name: slow
                  command: sleep 30
                  timeoutMinutes: 0.01
                """
            )
        self.assertEqual(code, EXIT_TEST_FAILURE)
        self.assertIn("timed out", result["checks"][0]["summary"])

    def test_only_marks_partial(self):
        code, result = self.run_t0(
            """\
            - name: a
              command: "true"
            - name: b
              command: "false"
            """,
            only=["a"],
        )
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(result["partial"])
        with self.assertRaises(UsageError):
            tiers.run_tier(self.paths, "t0", only=["zzz"], echo=lambda _: None)

    def test_coverage_gate(self):
        def cov(percent):
            self.write(
                {
                    "target/coverage.json": json.dumps(
                        {"data": [{"totals": {"lines": {"percent": percent}}}]}
                    )
                }
            )

        checks = """\
            - name: coverage
              command: "true"
              gate: {kind: coverage, file: target/coverage.json, minimumLinePercent: 70}
            """
        cov(78.5)
        code, result = self.run_t0(checks)
        self.assertEqual(code, EXIT_OK)
        self.assertIn("78.5% >= 70%", result["checks"][0]["summary"])
        cov(61.0)
        code, result = self.run_t0(checks)
        self.assertEqual(code, EXIT_TEST_FAILURE)
        self.assertIn("61.0% < 70%", result["checks"][0]["summary"])

    def test_e2e_tiers_are_rejected(self):
        with self.assertRaises(UsageError):
            tiers.run_tier(self.paths, "t2", echo=lambda _: None)

    def test_sigterm_stops_running_check_group(self):
        pid_file = self.tmp / "check.pid"
        self.write(
            {
                "scripts/agent-test/tiers.yaml": tiers_yaml(
                    f"""\
                    - name: hang
                      command: echo $$ > {pid_file} && exec sleep 300
                    """
                )
            }
        )
        self.commit("tiers")
        script = (
            "import sys; from pathlib import Path; from trident_test.cli import main; "
            "sys.exit(main(['run', 't0'], repo=Path(sys.argv[1])))"
        )
        env = dict(os.environ, PYTHONPATH=str(AGENT_TEST_DIR))
        cli = subprocess.Popen(
            [sys.executable, "-c", script, str(self.repo)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 20
        while not pid_file.exists() or not pid_file.read_text().strip():
            self.assertLess(time.monotonic(), deadline, "check never started")
            time.sleep(0.1)
        check_pid = int(pid_file.read_text())
        cli.send_signal(signal.SIGTERM)
        _, err = cli.communicate(timeout=60)
        self.assertEqual(cli.returncode, EXIT_HARNESS, err)
        with self.assertRaises(ProcessLookupError):
            os.kill(check_pid, 0)


class SummaryTests(unittest.TestCase):
    def test_cargo_totals_across_crates(self):
        text = (
            "test result: ok. 10 passed; 0 failed; 1 ignored; 0 measured\n"
            "test result: FAILED. 5 passed; 2 failed; 0 ignored; 0 measured\n"
        )
        self.assertEqual(
            tiers.summarize("cargo-test", text), "15 passed, 2 failed, 1 ignored"
        )

    def test_go_and_unittest_and_nextest(self):
        go = "ok  \tpkg/a\t0.1s\n--- FAIL: TestX\nFAIL\nFAIL\tpkg/b\t0.2s\nok  \tpkg/c\t(cached)\nFAIL\n"
        self.assertEqual(tiers.summarize("go-test", go), "2 packages ok, 1 failed")
        self.assertEqual(
            tiers.summarize("unittest", "Ran 12 tests in 1s\n\nOK\n"), "12 tests, OK"
        )
        nextest = "     Summary [  80.1s] 1429 tests run: 1429 passed, 3 skipped\n"
        self.assertEqual(tiers.summarize("nextest", nextest), "1429 passed, 0 failed")


if __name__ == "__main__":
    unittest.main()
