import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import independent_builds as runner


class IndependentBuilds(unittest.TestCase):
    def execute(self, rust_reason=None, go_reason=None):
        result = {"checks": {}}
        calls = []
        snapshots = []

        def run(source, reports, name, command, env):
            calls.append((name, command, env))
            return {
                "status": (
                    "FAIL" if name in ("cargo-locked", "liveinstaller") else "PASS"
                ),
                "exitCode": 42 if name in ("cargo-locked", "liveinstaller") else 0,
            }

        with patch.object(runner.common, "run", side_effect=run):
            runner.execute_checks(
                Path("."),
                Path("."),
                result,
                {"lane": "rust"},
                {"lane": "go"},
                rust_reason,
                go_reason,
                lambda: snapshots.append(json.loads(json.dumps(result))),
            )
        self.assertEqual(len(snapshots), 4)
        self.assertEqual(len(result["checks"]), 4)
        return result["checks"], calls

    def test_command_failures_do_not_suppress_other_commands(self):
        checks, calls = self.execute()
        self.assertEqual([item[0] for item in calls], list(runner.COMMANDS))
        self.assertEqual(
            [item["status"] for item in checks.values()],
            ["FAIL", "PASS", "FAIL", "PASS"],
        )
        self.assertEqual(
            [item[2]["lane"] for item in calls], ["rust", "rust", "go", "go"]
        )

    def test_rust_setup_blocked_still_executes_both_go_targets(self):
        checks, calls = self.execute(rust_reason="missing native prerequisite")
        self.assertEqual(
            [item[0] for item in calls], ["liveinstaller", "attended-simulator"]
        )
        self.assertEqual(checks["cargo-locked"]["status"], "BLOCKED")
        self.assertNotIn("exitCode", checks["cargo-locked"])

    def test_go_setup_blocked_still_executes_both_cargo_checks(self):
        checks, calls = self.execute(go_reason="archive unavailable")
        self.assertEqual(
            [item[0] for item in calls], ["cargo-locked", "cargo-all-features"]
        )
        self.assertEqual(checks["liveinstaller"]["status"], "BLOCKED")

    def test_environment_cannot_redirect_tools_cache_or_run_make_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = runner.build_environment(
                root,
                {
                    "PATH": "fixture",
                    "GOTOOLCHAIN": "auto",
                    "GOPATH": "global",
                    "GOENV": "global",
                    "MAKEFLAGS": "--eval=unexpected",
                    "BASH_ENV": "unexpected",
                    "LD_PRELOAD": "unexpected",
                    "CARGO_HOME": "global",
                    "GH_TOKEN": "do-not-log",
                },
            )
            self.assertEqual(env["GOTOOLCHAIN"], "local")
            self.assertEqual(env["GOENV"], "off")
            self.assertEqual(env["GOFLAGS"], "-mod=readonly -p=2")
            self.assertNotIn("MAKEFLAGS", env)
            self.assertNotIn("BASH_ENV", env)
            self.assertNotIn("LD_PRELOAD", env)
            self.assertNotIn("GH_TOKEN", env)
            for name in (
                "GOPATH",
                "GOMODCACHE",
                "GOCACHE",
                "CARGO_HOME",
                "CARGO_TARGET_DIR",
            ):
                self.assertTrue(Path(env[name]).is_relative_to(root))

    def test_go_checksum_failure_blocks_without_extraction_or_version_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            setup = {}
            with patch.object(
                runner.common, "tooling_root", return_value=root
            ), patch.object(runner.shutil, "which", return_value=None), patch.object(
                runner.urllib.request, "urlopen", return_value=io.BytesIO(b"bad")
            ), patch.object(
                runner, "GO_BYTES", 3
            ), patch.object(
                runner.tarfile, "open"
            ) as extract:
                runner.provision_go(root, root, {}, setup)
            self.assertFalse(setup["ready"])
            self.assertIn("checksum mismatch", setup["blocked"])
            extract.assert_not_called()

    def test_cleanup_rejects_replaced_output_link_without_deleting_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            saved = runner.link_outputs(source, root)
            (source / "bin").unlink()
            (source / "bin").mkdir()
            with self.assertRaisesRegex(RuntimeError, "changed candidate output link"):
                runner.remove_output_link(source, saved)
            self.assertTrue((source / "bin").is_dir())
            self.assertTrue(Path(saved["target"]).is_dir())

    def test_cleanup_failure_keeps_saved_poststate_and_error(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            result = {"sourceUnchanged": True, "securityUnchanged": True}
            with patch.object(
                runner.common,
                "cleanup_tooling",
                side_effect=OSError("fixture rmdir failure"),
            ):
                with self.assertRaises(OSError):
                    runner.cleanup(
                        reports,
                        reports,
                        result,
                        lambda: (reports / "summary.json").write_text(
                            json.dumps(result)
                        ),
                    )
            saved = json.loads((reports / "summary.json").read_text())
            self.assertTrue(saved["sourceUnchanged"])
            self.assertTrue(saved["securityUnchanged"])
            self.assertEqual(saved["toolingCleanup"]["status"], "FAIL")

    def test_output_cleanup_binds_target_identity_and_removes_only_new_link(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source"
            source.mkdir()
            saved = runner.link_outputs(source, root)
            output = Path(saved["target"])
            binary = output / "liveinstaller"
            binary.write_bytes(b"fixture")
            with patch.object(runner.common, "tooling_root", return_value=root):
                runner.validate_output_target(saved)
                runner.remove_output_link(source, saved)
            self.assertFalse((source / "bin").is_symlink())
            self.assertEqual(binary.read_bytes(), b"fixture")

    def test_output_target_replacement_is_rejected_without_unlinking(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source"
            source.mkdir()
            saved = runner.link_outputs(source, root)
            output = Path(saved["target"])
            output.rename(root / "preserved-output")
            output.mkdir()
            with patch.object(runner.common, "tooling_root", return_value=root):
                with self.assertRaisesRegex(RuntimeError, "directory identity changed"):
                    runner.remove_output_link(source, saved)
            self.assertTrue((source / "bin").is_symlink())
            self.assertTrue((root / "preserved-output").is_dir())


if __name__ == "__main__":
    unittest.main()
