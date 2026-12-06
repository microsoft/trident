import importlib.util
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

spec = importlib.util.spec_from_file_location(
    "e2e", Path(__file__).with_name("run-e2e.py")
)
e2e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e2e)


class RepresentativeContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def junit(self):
        root = ET.Element("testsuites")
        suite = ET.SubElement(root, "testsuite")
        for name in e2e.REQUIRED_CASES + e2e.CONDITIONAL_CASES:
            case = ET.SubElement(
                suite, "testcase", classname=e2e.SCENARIO, name=name, status="PASS"
            )
            if name == "collect-container-logs":
                case.set("status", "SKIP")
                ET.SubElement(
                    case, "skipped", type="Skipped", message="not container runtime"
                )
        return root

    def write(self, root):
        path = self.root / "junit.xml"
        ET.ElementTree(root).write(path)
        return path

    def test_requires_all_32_cases_and_four_accounted_diagnostics(self):
        result = e2e.verify_junit(self.write(self.junit()))
        self.assertEqual(result["required"], 32)
        self.assertEqual(len(result["outcomes"]), 36)

    def test_missing_duplicate_and_foreign_identity_fail(self):
        for mutation in ("missing", "duplicate", "foreign"):
            with self.subTest(mutation=mutation):
                root = self.junit()
                suite = root.find("testsuite")
                first = suite.find("testcase")
                if mutation == "missing":
                    suite.remove(first)
                elif mutation == "duplicate":
                    ET.SubElement(suite, "testcase", first.attrib)
                else:
                    first.set("classname", "other_vm-host")
                with self.assertRaisesRegex(RuntimeError, "identities differ"):
                    e2e.verify_junit(self.write(root))

    def test_required_failure_skip_and_not_run_fail(self):
        for status, child in (
            ("FAIL", "failure"),
            ("SKIP", "skipped"),
            ("NOTR", "skipped"),
        ):
            with self.subTest(status=status):
                root = self.junit()
                first = root.find(".//testcase")
                first.set("status", status)
                ET.SubElement(first, child, type="NotRun")
                with self.assertRaises(RuntimeError):
                    e2e.verify_junit(self.write(root))

    def test_only_source_defined_telemetry_skips_are_accepted(self):
        root = self.junit()
        telemetry = next(
            case
            for case in root.iter("testcase")
            if case.get("name") == "collect-install-boot-metrics"
        )
        telemetry.set("status", "SKIP")
        skipped = ET.SubElement(
            telemetry,
            "skipped",
            type="Skipped",
            message="boot metrics unavailable: fixture",
        )
        e2e.verify_junit(self.write(root))
        skipped.set("type", "NotRun")
        with self.assertRaisesRegex(RuntimeError, "not invoked"):
            e2e.verify_junit(self.write(root))

    def test_publication_excludes_broker_disks_and_keys_and_rejects_pem(self):
        raw = self.root / "raw"
        reports = self.root / "reports"
        (raw / "artifacts/failure").mkdir(parents=True)
        reports.mkdir()
        (raw / "artifacts/failure/ssh-key").write_text("private fixture")
        (raw / "artifacts/failure/os-disk.qcow2.zst").write_bytes(b"disk fixture")
        (raw / "console.log").write_text("safe diagnostics")
        result = e2e.publish_allowlist(raw, reports)
        self.assertEqual(set(result["published"]), {"console.log"})
        self.assertFalse((reports / "artifacts").exists())
        (raw / "console.log").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
        with self.assertRaisesRegex(RuntimeError, "Private key"):
            e2e.publish_allowlist(raw, reports)

    def test_invocation_keeps_ci_pipeline_split_cases_without_secret_dump(self):
        args = e2e.scenario_command(
            self.root,
            self.root / "images",
            self.root / "installer.iso",
            "trident-b3-42-1-ci-base-vm-host",
            self.root / "storage",
            "192.168.7.0/24",
        )
        self.assertIn("--pipeline-run", args)
        self.assertIn("--verify-secure-boot", args)
        self.assertEqual(args[args.index("--test-ring") + 1], "ci")
        self.assertNotIn("--dump-ssh-key", args)
        self.assertNotIn("--pause-cleanup", args)
        self.assertNotIn("--include", args)
        self.assertLess(args.index("-j"), args.index("--"))


if __name__ == "__main__":
    unittest.main()
