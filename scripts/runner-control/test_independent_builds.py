import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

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

    def test_protoc_checksum_failure_never_extracts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Makefile").write_text(
                f"PROTOC_VERSION := {runner.PROTOC_VERSION}\n"
                f"PROTOC_SHA256_x86_64 := {runner.PROTOC_SHA256}\n"
            )
            setup = {}
            with patch.object(
                runner.common, "tooling_root", return_value=root
            ), patch.object(
                runner.urllib.request, "urlopen", return_value=io.BytesIO(b"bad")
            ), patch.object(
                runner, "PROTOC_BYTES", 3
            ), patch.object(
                runner.zipfile, "ZipFile"
            ) as extract:
                runner.provision_protoc(root, root, {}, setup)
            self.assertFalse(setup["ready"])
            self.assertIn("checksum mismatch", setup["blocked"])
            extract.assert_not_called()

    def test_protoc_rejects_archive_escape_before_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Makefile").write_text(
                f"PROTOC_VERSION := {runner.PROTOC_VERSION}\n"
                f"PROTOC_SHA256_x86_64 := {runner.PROTOC_SHA256}\n"
            )
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as archive:
                archive.writestr("../escaped", "must not extract")
            payload = data.getvalue()
            setup = {}
            with patch.object(
                runner.common, "tooling_root", return_value=root
            ), patch.object(
                runner.urllib.request, "urlopen", return_value=io.BytesIO(payload)
            ), patch.object(
                runner, "PROTOC_BYTES", len(payload)
            ), patch.object(
                runner.common, "digest", return_value=runner.PROTOC_SHA256
            ):
                runner.provision_protoc(root, root, {}, setup)
            self.assertFalse(setup["ready"])
            self.assertIn("Unexpected member", setup["blocked"])
            self.assertFalse((root.parent / "escaped").exists())

    def test_cargo_only_runs_both_checks_after_first_failure_without_go_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source"
            source.mkdir()
            tooling = root / "tooling"
            tooling.mkdir()
            for name in (
                "Makefile",
                "Cargo.toml",
                "Cargo.lock",
                ".cargo/config.toml",
                "scripts/cloud-agent/configure-cargo.sh",
                "scripts/cloud-agent/setup.sh",
                "tools/installer/go.mod",
                "tools/installer/go.sum",
            ):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    f"go {runner.GO_VERSION}\n" if name.endswith("go.mod") else ""
                )
            reports = root / "trident-source-only-123-1"
            calls = []

            def provision(source, reports, env, result, tool_versions):
                result["isolatedTooling"] = {"ready": True}
                return dict(env)

            def run(source, reports, name, command, env):
                calls.append(name)
                return {
                    "status": "FAIL" if name == "cargo-locked" else "PASS",
                    "exitCode": 9 if name == "cargo-locked" else 0,
                }

            def protoc(source, reports, env, setup):
                setup["ready"] = True
                setup["probe"] = {"status": "PASS"}

            with patch.dict(
                os.environ,
                RUNNER_TEMP=str(root),
                GITHUB_RUN_ID="123",
                GITHUB_RUN_ATTEMPT="1",
                GITHUB_SHA="control",
                SOURCE_CANDIDATE=runner.common.CANDIDATE,
            ), patch.object(
                sys,
                "argv",
                [
                    "runner",
                    "--source",
                    str(source),
                    "--reports",
                    str(reports),
                    "--cargo-only",
                ],
            ), patch.object(
                runner.shutil, "which", return_value="existing"
            ), patch.object(
                runner.common,
                "capture",
                side_effect=lambda source, *args: (
                    runner.common.CANDIDATE if args[-1] == "HEAD" else ""
                ),
            ), patch.object(
                runner,
                "native_prerequisites",
                return_value={
                    "cc": {"status": "PASS"},
                    "protoc": {"status": "BLOCKED"},
                },
            ), patch.object(
                runner.common, "provision_tools", side_effect=provision
            ), patch.object(
                runner.common, "tooling_root", return_value=tooling
            ), patch.object(
                runner, "provision_protoc", side_effect=protoc
            ), patch.object(
                runner, "native_link_probe", return_value={"status": "PASS"}
            ), patch.object(
                runner.common, "run", side_effect=run
            ), patch.object(
                runner.common, "security_state", return_value={}
            ), patch.object(
                runner.common,
                "cleanup_tooling",
                return_value="Run-owned tooling removed",
            ), patch.object(
                runner, "provision_go"
            ) as go, patch.object(
                runner, "link_outputs"
            ) as link:
                with self.assertRaises(SystemExit) as exited:
                    runner.main()
            self.assertEqual(exited.exception.code, 1)
            self.assertEqual(
                calls, ["public-cargo-config", "cargo-locked", "cargo-all-features"]
            )
            go.assert_not_called()
            link.assert_not_called()
            saved = json.loads((reports / "summary.json").read_text())
            self.assertEqual(saved["totals"], {"FAIL": 1, "PASS": 1})
            self.assertEqual(len(saved["checks"]), 2)

    @unittest.skipUnless(hasattr(os, "getuid"), "Linux ownership contract")
    def test_go_cache_cleanup_scrubs_external_cache_and_retains_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "gomod").mkdir()
            binary = root / "go"
            binary.write_bytes(b"fixture")
            result = {
                "goTooling": {
                    "ready": True,
                    "executable": str(binary),
                    "binarySha256": runner.common.digest(binary),
                }
            }
            seen = []

            def run(source, reports, name, command, env):
                seen.append(env)
                return {"status": "FAIL", "exitCode": 1}

            with patch.dict(
                os.environ, GOMODCACHE="external", GOENV="external"
            ), patch.object(runner.common, "run", side_effect=run):
                with self.assertRaisesRegex(RuntimeError, "cache cleanup failed"):
                    runner.clean_go_cache(root, root, result, lambda: None)
            self.assertEqual(seen[0]["GOMODCACHE"], str(root / "gomod"))
            self.assertEqual(seen[0]["GOENV"], "off")
            self.assertEqual(result["goCacheCleanup"]["status"], "FAIL")

    @unittest.skipUnless(hasattr(os, "getuid"), "Linux ownership contract")
    def test_go_cache_symlink_is_rejected_before_running_go(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            outside = root / "preserved"
            outside.mkdir()
            (root / "gomod").symlink_to(outside, target_is_directory=True)
            with patch.object(runner.common, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "unexpected job-owned"):
                    runner.clean_go_cache(root, root, {}, lambda: None)
            run.assert_not_called()
            self.assertTrue(outside.is_dir())


if __name__ == "__main__":
    unittest.main()
