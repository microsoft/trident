import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import independent_builds as runner


class SourceProfiles(unittest.TestCase):
    def exercise(self, missing=(), config_failure=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, reports, tools = (
                root / name for name in ("source", "reports", "tools")
            )
            for path in (source, reports, tools):
                path.mkdir()
            (source / "config.yaml").write_text("storage: {}\n")
            names = (
                "cc",
                "clang",
                "ar",
                "ld",
                "pkg-config",
                "libclang",
                "make",
                "bash",
                "find",
                "findmnt",
                "git",
                "python3",
                "grep",
                "rustup",
                "protoc",
                "static-openssl-header",
                "static-openssl-archive",
                "jq",
                "bc",
            )
            probes = {
                name: {"status": "BLOCKED" if name in missing else "PASS"}
                for name in names
            }
            result = {"checks": {}}
            calls, installs = [], []

            def provision(source, reports, env, result, tool_versions):
                installs.append(tool_versions)
                result["isolatedTooling"] = {
                    "ready": True,
                    "setup": {tool: {"status": "PASS"} for tool in tool_versions},
                }
                return runner.build_environment(tools, env)

            def protoc(source, reports, env, setup):
                setup.update(ready=True, probe={"status": "PASS"})
                env.update(PROTOC="private-protoc", PROTOC_INCLUDE="private-include")

            def run(source, reports, name, command, env):
                calls.append(name)
                log = ""
                if name == "config-discovery":
                    log = "./config.yaml\n"
                elif name == "validate-configs":
                    log = "Validating ./config.yaml\n"
                    self.assertEqual(env["CARGO_PROFILE_RELEASE_OPT_LEVEL"], "0")
                elif name.endswith("-version"):
                    tool = name.removesuffix("-version")
                    log = tool + " " + runner.PROFILE_TOOLS[tool]
                elif name == "coverage-llvm":
                    target = tools / "build" / "checks"
                    (target / "coverage.json").write_text(
                        json.dumps({"data": [{"totals": {"lines": {"percent": 75.5}}}]})
                    )
                    (target / "lcov.info").write_text("TN:\n")
                    junit = target / "nextest" / "ci" / "trident_unit_tests.xml"
                    junit.parent.mkdir(parents=True)
                    junit.write_text(
                        "<testsuites><testsuite><testcase/><testcase><skipped/></testcase></testsuite></testsuites>"
                    )
                    raw = target / "llvm-cov-target" / "fixture.profraw"
                    raw.parent.mkdir()
                    raw.write_bytes(b"raw")
                    (raw.parent / "test-binary").write_bytes(b"\x7fELFfixture")
                (reports / (name + ".log")).write_text(log)
                failed = name == "validate-configs" and config_failure
                return {
                    "status": "FAIL" if failed else "PASS",
                    "exitCode": 9 if failed else 0,
                }

            with patch.object(
                runner, "profile_preflight", return_value=probes
            ), patch.object(
                runner.common, "provision_tools", side_effect=provision
            ), patch.object(
                runner.common, "tooling_root", return_value=tools
            ), patch.object(
                runner, "provision_protoc", side_effect=protoc
            ), patch.object(
                runner, "native_link_probe", return_value={"status": "PASS"}
            ), patch.object(
                runner.common, "run", side_effect=run
            ), patch.object(
                runner.shutil, "which", return_value="existing"
            ):
                runner.execute_source_profiles(
                    source, reports, result, {"PATH": "fixture"}, lambda: None
                )
                if result.get("targetLink"):
                    runner.remove_output_link(source, result["targetLink"])
                    self.assertFalse((source / "target").is_symlink())
                    self.assertTrue((tools / "build" / "checks").is_dir())
            return result, calls, installs

    def test_config_failure_does_not_suppress_unit_coverage_or_gate(self):
        result, calls, installs = self.exercise(config_failure=True)
        self.assertEqual(result["checks"]["validate-configs"]["status"], "FAIL")
        self.assertEqual(result["checks"]["coverage-llvm"]["status"], "PASS")
        self.assertEqual(result["checks"]["coverage-gate"]["status"], "PASS")
        self.assertIn("coverage-gate", calls)
        self.assertEqual(installs, [runner.PROFILE_TOOLS])
        self.assertEqual(
            result["junitCounts"],
            {"testcases": 2, "failures": 0, "errors": 0, "skipped": 1},
        )
        self.assertEqual(result["profileHashes"]["profileCount"], 1)
        self.assertEqual(result["profileHashes"]["binaryCount"], 1)
        self.assertEqual(result["junitPublicationContract"]["status"], "PASS")
        self.assertEqual(result["unitLineCoverage"], 75.5)

    def test_missing_jq_still_runs_config_scan_without_coverage_tool_install(self):
        result, calls, installs = self.exercise(missing=("jq",))
        self.assertIn("validate-configs", calls)
        self.assertNotIn("coverage-llvm", calls)
        self.assertEqual(installs, [{}])
        self.assertEqual(result["checks"]["coverage-llvm"]["status"], "BLOCKED")
        self.assertNotIn("exitCode", result["checks"]["coverage-llvm"])

    def test_missing_bc_preserves_raw_unit_coverage_without_substitute_gate(self):
        result, calls, _ = self.exercise(missing=("bc",))
        self.assertEqual(result["checks"]["coverage-llvm"]["status"], "PASS")
        self.assertEqual(result["checks"]["coverage-gate"]["status"], "BLOCKED")
        self.assertNotIn("coverage-gate", calls)
        self.assertIn("coverage.json", result["profileReports"])
        self.assertIn("rawProfiles", result)

    def test_missing_static_archive_blocks_only_release_scan(self):
        result, calls, _ = self.exercise(missing=("static-openssl-archive",))
        self.assertEqual(result["checks"]["validate-configs"]["status"], "BLOCKED")
        self.assertNotIn("validate-configs", calls)
        self.assertIn("coverage-llvm", calls)

    def test_missing_shared_native_prerequisite_installs_nothing(self):
        result, calls, installs = self.exercise(missing=("clang",))
        self.assertEqual(calls, [])
        self.assertEqual(installs, [])
        self.assertTrue(
            all(item["status"] == "BLOCKED" for item in result["checks"].values())
        )

    def test_target_link_rejects_existing_dangling_and_replaced_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source"
            source.mkdir()
            (root / "build").mkdir()
            link = source / "target"
            link.symlink_to(root / "absent", target_is_directory=True)
            with self.assertRaisesRegex(RuntimeError, "existing candidate target"):
                runner.link_outputs(source, root, kind="target")
            link.unlink()
            saved = runner.link_outputs(source, root, kind="target")
            output = Path(saved["target"])
            output.rename(root / "build" / "preserved")
            output.mkdir()
            with patch.object(runner.common, "tooling_root", return_value=root):
                with self.assertRaisesRegex(RuntimeError, "identity changed"):
                    runner.remove_output_link(source, saved)
            self.assertTrue(link.is_symlink())
            self.assertTrue((root / "build" / "preserved").is_dir())


if __name__ == "__main__":
    unittest.main()
