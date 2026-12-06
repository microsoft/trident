import importlib.util
import copy
from pathlib import Path
import tempfile
import unittest
from unittest import mock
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
        self.assertIn("--installer-loop-diagnostics", args)
        self.assertEqual(args[args.index("--test-ring") + 1], "ci")
        self.assertNotIn("--dump-ssh-key", args)
        self.assertNotIn("--pause-cleanup", args)
        self.assertNotIn("--include", args)
        self.assertLess(args.index("-j"), args.index("--"))

    def test_loop_publication_keeps_only_explicit_diagnostics_not_raw_serial(self):
        raw = self.root / "raw"
        source = raw / "artifacts/install/serial.log"
        source.parent.mkdir(parents=True)
        reports = self.root / "reports"
        reports.mkdir()
        source.write_bytes(
            b"raw config or private serial data\n"
            b"-----BEGIN OPENSSH PRIVATE KEY-----\n"
            b"LOOP_DIAG phase: pre\r\n"
            b"LOOP_DIAG preflight-result: passed (unit shell context)\r\n"
            b"LOOP_DIAG preflight-exit: 0\r\n"
            b"LOOP_DIAG service-pid: 42 start-time: 17\r\n"
            b"LOOP_DIAG actual-trident-pid: 42 start-time: 17 main-pid: 42 context: system_u:system_r:trident_t:s0\r\n"
            b"LOOP_DIAG domain-observation: passed\r\n"
            b"unrelated serial output\n"
        )
        result = e2e.publish_loop_diagnostics(raw, reports)
        self.assertTrue(result["preflightPassed"])
        self.assertEqual(
            (reports / "installer-loop-diagnostics.log").read_bytes(),
            b"LOOP_DIAG phase: pre\n"
            b"LOOP_DIAG preflight-result: passed (unit shell context)\n"
            b"LOOP_DIAG preflight-exit: 0\n"
            b"LOOP_DIAG service-pid: 42 start-time: 17\n"
            b"LOOP_DIAG actual-trident-pid: 42 start-time: 17 main-pid: 42 context: system_u:system_r:trident_t:s0\n"
            b"LOOP_DIAG domain-observation: passed\n",
        )
        self.assertFalse((reports / "serial.log").exists())

    def test_failed_loop_probe_preserves_diagnostics_without_success_claim(self):
        raw = self.root / "raw"
        source = raw / "artifacts/install/serial.log"
        source.parent.mkdir(parents=True)
        reports = self.root / "reports"
        reports.mkdir()
        source.write_bytes(b"LOOP_DIAG mount: failed to setup loop device\n")
        result = e2e.publish_loop_diagnostics(raw, reports)
        self.assertFalse(result["preflightPassed"])
        self.assertFalse(result["postflightRecorded"])
        self.assertTrue((reports / "installer-loop-diagnostics.log").is_file())

    def test_policy_checks_without_actual_trident_domain_do_not_qualify(self):
        raw = self.root / "raw"
        source = raw / "artifacts/install/serial.log"
        source.parent.mkdir(parents=True)
        reports = self.root / "reports"
        reports.mkdir()
        checks = (
            b"LOOP_DIAG preflight-result: passed (policy checks)\n"
            b"LOOP_DIAG preflight-exit: 0\n"
        )
        for context in (None, b"system_u:system_r:initrc_t:s0"):
            with self.subTest(context=context):
                data = checks
                if context is not None:
                    data += (
                        b"LOOP_DIAG service-pid: 42 start-time: 17\n"
                        b"LOOP_DIAG actual-trident-pid: 42 start-time: 17 main-pid: 42 context: "
                        + context
                        + b"\n"
                    )
                    data += b"LOOP_DIAG domain-observation: passed\n"
                source.write_bytes(data)
                self.assertFalse(
                    e2e.publish_loop_diagnostics(raw, reports)["preflightPassed"]
                )

    def test_domain_observation_rejects_reused_mismatched_and_duplicate_identity(self):
        proof = (
            b"LOOP_DIAG service-pid: 42 start-time: 17\n"
            b"LOOP_DIAG actual-trident-pid: 42 start-time: 17 main-pid: 42 context: system_u:system_r:trident_t:s0\n"
            b"LOOP_DIAG domain-observation: passed\n"
        )
        for content in (
            proof.replace(b"start-time: 17 main-pid", b"start-time: 18 main-pid"),
            proof.replace(b"main-pid: 42", b"main-pid: 43"),
            proof + proof,
            proof + b"LOOP_DIAG domain-observation: process identity unavailable\n",
            proof.replace(b"service-pid: 42", b"service-pid: 43"),
        ):
            with self.subTest(content=content):
                self.assertFalse(e2e.observed_trident_domain(content))

    def test_computed_policy_requires_parent_and_file_requalification_not_child(self):
        parent = b"actual-trident-pid: 42 start-time: 17 main-pid: 42 context: system_u:system_r:trident_t:s0\n"
        files = (
            b"helper-file: name=repart path=/usr/bin/systemd-repart identity=1 2 755 actual=system_u:object_r:lvm_exec_t:s0 expected=system_u:object_r:lvm_exec_t:s0\n",
            b"helper-file: name=mkswap path=/usr/sbin/mkswap identity=1 3 755 actual=system_u:object_r:fsadm_exec_t:s0 expected=system_u:object_r:fsadm_exec_t:s0\n",
        )
        proof = (
            b"LOOP_DIAG service-pid: 42 start-time: 17\n"
            + b"LOOP_DIAG "
            + parent
            + b"LOOP_DIAG domain-observation: passed\n"
        )
        for phase in (b"before", b"after"):
            prefix = b"LOOP_DIAG computed-" + phase + b"-"
            proof += prefix + parent + prefix + b"domain-observation: passed\n"
            proof += b"".join(prefix + line for line in files)
        proof += (
            b"LOOP_DIAG computed-helper-expected-transition: source=system_u:system_r:trident_t:s0 expected=system_u:system_r:lvm_t:s0 scope=loaded-kernel\n"
            b"LOOP_DIAG computed-helper-access: name=mkswap allowed={ }\n"
            b"LOOP_DIAG computed-helper-access: name=loop-control allowed={ }\n"
            b"LOOP_DIAG computed-helper-access-status: name=mkswap query-status=0 filter-status=0 source=system_u:system_r:lvm_t:s0 target=system_u:object_r:fsadm_exec_t:s0 class=file scope=loaded-kernel\n"
            b"LOOP_DIAG computed-helper-access-status: name=loop-control query-status=0 filter-status=0 source=system_u:system_r:lvm_t:s0 target=system_u:object_r:loop_control_device_t:s0 class=chr_file scope=loaded-kernel\n"
            b"LOOP_DIAG computed-policy-observation: passed (expected only; not observed child identity)\n"
        )
        self.assertTrue(e2e.computed_helper_policy(proof))
        self.assertFalse(e2e.observed_helper_runtime(proof))
        for content in (
            proof.replace(
                b"computed-after-actual-trident-pid: 42 start-time: 17",
                b"computed-after-actual-trident-pid: 42 start-time: 99",
            ),
            proof.replace(b"main-pid: 42", b"main-pid: 43"),
            proof.replace(
                b"computed-after-domain-observation: passed",
                b"computed-after-domain-observation: failed",
            ),
            proof.replace(
                b"computed-after-helper-file: name=repart path=/usr/bin/systemd-repart identity=1 2",
                b"computed-after-helper-file: name=repart path=/usr/bin/systemd-repart identity=1 9",
            ),
            proof.replace(b"query-status=0", b"query-status=1"),
            proof.replace(
                b"target=system_u:object_r:fsadm_exec_t:s0",
                b"target=system_u:object_r:bin_t:s0",
            ),
            proof.replace(
                b"computed-helper-expected-transition:", b"missing-transition:"
            ),
            proof.replace(b"allowed={ }", b"malformed"),
            proof + b"LOOP_DIAG computed-policy-failure: reason=query-failed\n",
            proof + b"LOOP_DIAG computed-policy-worker: failed\n",
            proof + b"LOOP_DIAG computed-after-" + parent,
        ):
            with self.subTest(content=content):
                self.assertFalse(e2e.computed_helper_policy(content))

    def test_helper_runtime_observation_requires_linked_identity_paths_and_audit_queries(
        self,
    ):
        proof = (
            b"LOOP_DIAG service-pid: 42 start-time: 17\n"
            b"LOOP_DIAG actual-trident-pid: 42 start-time: 17 main-pid: 42 context: system_u:system_r:trident_t:s0\n"
            b"LOOP_DIAG domain-observation: passed\n"
            b"LOOP_DIAG helper-trident-path: pid: 42 start-time: 17 value: /usr/bin:/usr/sbin\n"
            b"LOOP_DIAG helper-repart: pid: 43 start-time: 18 parent-pid: 42 parent-start: 17 context: system_u:system_r:trident_t:s0\n"
            b"LOOP_DIAG helper-repart-path: pid: 43 start-time: 18 value: /usr/bin:/usr/sbin\n"
            b"LOOP_DIAG helper-exe-file: pid=43 start=18 identity=1 2\n"
            b"LOOP_DIAG helper-file: name=repart path=/usr/bin/systemd-repart identity=1 2 755 actual=system_u:object_r:lvm_exec_t:s0 expected=system_u:object_r:lvm_exec_t:s0\n"
            b"LOOP_DIAG helper-file: name=mkswap path=/usr/sbin/mkswap identity=1 3 755 actual=system_u:object_r:fsadm_exec_t:s0 expected=system_u:object_r:fsadm_exec_t:s0\n"
            b"LOOP_DIAG helper-transition: expected=system_u:system_r:trident_t:s0 actual=system_u:system_r:trident_t:s0 scope=loaded-kernel\n"
            b"LOOP_DIAG helper-access: name=mkswap allowed={ getattr open }\n"
            b"LOOP_DIAG helper-access: name=loop-control allowed={ }\n"
            b"LOOP_DIAG helper-access-status: name=mkswap query-status=0 filter-status=0 source=system_u:system_r:trident_t:s0 target=system_u:object_r:fsadm_exec_t:s0 class=file scope=loaded-kernel\n"
            b"LOOP_DIAG helper-access-status: name=loop-control query-status=0 filter-status=0 source=system_u:system_r:trident_t:s0 target=system_u:object_r:loop_control_device_t:s0 class=chr_file scope=loaded-kernel\n"
            b"LOOP_DIAG helper-observation: passed\n"
            b"LOOP_DIAG helper-audit-input: comm=systemd-repart shape=records bytes=100\n"
            b"LOOP_DIAG helper-audit-input: comm=mkswap shape=raw-empty bytes=0\n"
            b"LOOP_DIAG helper-audit-query: command=ausearch --raw -c systemd-repart -m AVC,USER_AVC -ts recent\n"
            b"LOOP_DIAG helper-audit-query: command=ausearch --raw -c mkswap -m AVC,USER_AVC -ts recent\n"
            b"LOOP_DIAG helper-audit: passed comm=systemd-repart query-status=0 filter-status=0 (observation only)\n"
            b"LOOP_DIAG helper-audit: passed comm=mkswap query-status=1 filter-status=3 (observation only)\n"
        )
        self.assertTrue(e2e.observed_helper_runtime(proof))
        for content in (
            proof.replace(b"parent-start: 17", b"parent-start: 99"),
            proof.replace(
                b"pid: 43 start-time: 18 value:", b"pid: 43 start-time: 99 value:"
            ),
            proof.replace(b"parent-pid: 42", b"parent-pid: 44"),
            proof.replace(b"helper-observation: passed", b"helper-observation: failed"),
            proof.replace(
                b"query-status=1 filter-status=3", b"query-status=124 filter-status=3"
            ),
            proof + b"LOOP_DIAG helper-observation: passed\n",
            proof.replace(b"LOOP_DIAG helper-repart: ", b"missing: "),
            proof.replace(b"identity=1 2\n", b"identity=1 9\n"),
            proof.replace(
                b"actual=system_u:object_r:fsadm_exec_t:s0",
                b"actual=system_u:object_r:bin_t:s0",
            ),
            proof.replace(b"helper-file: name=mkswap", b"missing-file: name=mkswap"),
            proof.replace(
                b"query-status=0 filter-status=0 source=",
                b"query-status=3 filter-status=0 source=",
            ),
            proof.replace(
                b"target=system_u:object_r:fsadm_exec_t:s0",
                b"target=system_u:object_r:bin_t:s0",
            ),
            proof.replace(b"shape=raw-empty bytes=0", b"shape=raw-empty bytes=1"),
            proof.replace(b"helper-transition:", b"missing-transition:"),
        ):
            with self.subTest(content=content):
                self.assertFalse(e2e.observed_helper_runtime(content))
        for unsafe in (b"/FAKE_SECRET_DIRECTORY", b"/usr/bin::/bin", b"x" * 1025):
            with self.subTest(unsafe=unsafe[:30]):
                with self.assertRaisesRegex(RuntimeError, "Unsafe or malformed"):
                    e2e.observed_helper_runtime(
                        proof.replace(b"/usr/bin:/usr/sbin", unsafe)
                    )

    def test_loop_publication_rejects_missing_oversized_and_secret_diagnostics(self):
        raw = self.root / "raw"
        source = raw / "artifacts/install/serial.log"
        source.parent.mkdir(parents=True)
        reports = self.root / "reports"
        reports.mkdir()
        for content in (
            b"raw serial without diagnostic evidence\n",
            b"LOOP_DIAG -----BEGIN OPENSSH PRIVATE KEY-----\n",
            b"LOOP_DIAG " + b"x" * e2e.MAX_LOOP_DIAGNOSTIC_BYTES,
        ):
            with self.subTest(content=content[:50]):
                source.write_bytes(content)
                with self.assertRaises(RuntimeError):
                    e2e.publish_loop_diagnostics(raw, reports)
        source.unlink()
        with self.assertRaisesRegex(RuntimeError, "Missing or invalid"):
            e2e.publish_loop_diagnostics(raw, reports)

    def test_loop_publication_does_not_follow_serial_symlink(self):
        raw = self.root / "raw"
        source = raw / "artifacts/install/serial.log"
        source.parent.mkdir(parents=True)
        reports = self.root / "reports"
        reports.mkdir()
        target = self.root / "other.log"
        target.write_bytes(b"LOOP_DIAG foreign diagnostics\n")
        source.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "Missing or invalid"):
            e2e.publish_loop_diagnostics(raw, reports)


class InstalledCatalogContractTests(unittest.TestCase):
    def catalog(self, ring="ci"):
        ab_configs = {
            "base",
            "combined",
            "memory-constraint-combined",
            "raid-resync-small",
            "raid-small",
            "rerun",
            "root-verity",
            "usr-verity",
        }
        raid_configs = {
            "encrypted-raid",
            "raid-mirrored",
            "raid-resync-small",
            "raid-small",
        }
        profiles = []
        for runtime in ("host", "container"):
            for config in e2e.CI_CONFIGURATIONS:
                if runtime == "container" and config in (
                    "memory-constraint-combined",
                    "split",
                ):
                    continue
                if ring == "pr-e2e" and (
                    (runtime == "host" and config in e2e.PR_HOST_EXCLUSIONS)
                    or (runtime == "container" and config == "raid-small")
                ):
                    continue
                cases = list(
                    e2e.REQUIRED_CASES + e2e.CONDITIONAL_CASES
                    if config in ab_configs
                    else e2e.REQUIRED_CASES[:8] + e2e.CONDITIONAL_CASES[:3]
                )
                if config in raid_configs:
                    cases += [
                        "rebuild-raid-fail-disk",
                        "rebuild-raid",
                        "validate-rebuild-raid",
                    ]
                installer = (
                    "trident-split-installer"
                    if config == "split"
                    else (
                        "trident-container-installer"
                        if runtime == "container"
                        else "trident-installer"
                    )
                )
                profiles.append(
                    {
                        "scenario": f"{config}_vm-{runtime}",
                        "configuration": config,
                        "runtime": runtime,
                        "installerISO": installer,
                        "cases": cases,
                    }
                )
        return {"schemaVersion": 1, "testRing": ring, "scenarios": profiles}

    def test_accepts_complete_ci_and_pr_with_their_distinct_scope(self):
        for ring in ("ci", "pr-e2e"):
            with self.subTest(ring=ring):
                e2e.verify_catalog(self.catalog(ring), ring)

    def test_rejects_missing_duplicate_foreign_and_wrong_installer_profiles(self):
        original = self.catalog()
        for mutation in ("missing", "duplicate", "foreign", "installer"):
            with self.subTest(mutation=mutation):
                catalog = copy.deepcopy(original)
                profiles = catalog["scenarios"]
                if mutation == "missing":
                    profiles.pop()
                elif mutation == "duplicate":
                    profiles.append(copy.deepcopy(profiles[0]))
                elif mutation == "foreign":
                    profiles[0]["scenario"] = "acl_vm-host"
                else:
                    profiles[0]["installerISO"] = "trident-container-installer"
                with self.assertRaises(RuntimeError):
                    e2e.verify_catalog(catalog, "ci")

    def test_rejects_case_identity_substitution_duplicate_and_missing_registration(
        self,
    ):
        for mutation in ("substitute", "duplicate", "missing"):
            with self.subTest(mutation=mutation):
                catalog = self.catalog()
                cases = catalog["scenarios"][0]["cases"]
                if mutation == "substitute":
                    cases[0] = "foreign-case"
                elif mutation == "duplicate":
                    cases.append(cases[0])
                else:
                    cases.pop()
                with self.assertRaises(RuntimeError):
                    e2e.verify_catalog(catalog, "ci")

    def test_rejects_unknown_or_mismatched_ring_and_schema(self):
        for mutation in ("ring", "version", "unknown"):
            with self.subTest(mutation=mutation):
                catalog = self.catalog()
                ring = "ci"
                if mutation == "ring":
                    catalog["testRing"] = "pr-e2e"
                elif mutation == "version":
                    catalog["schemaVersion"] = True
                else:
                    ring = "unknown"
                with self.assertRaises(RuntimeError):
                    e2e.verify_catalog(catalog, ring)


class StagedImageContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name)
        self.images = self.data / "private/images"
        self.images.mkdir(parents=True)
        source = self.data / "cohort/trident-testimage"
        source.mkdir(parents=True)
        self.sources = [
            source / f"trident-testimage_{index}.cosi" for index in range(2)
        ]
        for index, path in enumerate(self.sources):
            path.write_bytes(f"candidate clone {index}".encode())
        self.identities = {
            str(path): e2e.functional.digest(path) for path in self.sources
        }

    def test_readable_inputs_are_independent_verified_copies_without_hardlinks(self):
        with mock.patch.object(e2e.os, "link", side_effect=PermissionError):
            staged = e2e.stage_test_images(self.data, self.images, self.identities)
        for source, name in zip(self.sources, ("regular.cosi", "regular_v2.cosi")):
            destination = self.images / name
            self.assertEqual(staged[str(destination)], self.identities[str(source)])
            self.assertEqual(destination.read_bytes(), source.read_bytes())
            destination.write_bytes(b"scenario mutation")
            self.assertEqual(
                e2e.functional.digest(source), self.identities[str(source)]
            )

    def test_existing_alias_is_not_overwritten(self):
        destination = self.images / "regular.cosi"
        destination.write_bytes(b"existing input")
        with self.assertRaises(FileExistsError):
            e2e.stage_test_images(self.data, self.images, self.identities)
        self.assertEqual(destination.read_bytes(), b"existing input")

    def test_changed_candidate_bytes_fail_before_use(self):
        self.sources[0].write_bytes(b"changed candidate")
        with self.assertRaisesRegex(RuntimeError, "differs from candidate cohort"):
            e2e.stage_test_images(self.data, self.images, self.identities)

    def test_destination_symlinks_are_not_followed_or_replaced(self):
        destination = self.images / "regular.cosi"
        for target in (self.sources[1], self.data / "missing"):
            with self.subTest(target=target):
                destination.symlink_to(target)
                with self.assertRaises(FileExistsError):
                    e2e.stage_test_images(self.data, self.images, self.identities)
                self.assertTrue(destination.is_symlink())
                destination.unlink()
        self.assertEqual(
            e2e.functional.digest(self.sources[1]),
            self.identities[str(self.sources[1])],
        )

    def test_source_symlink_is_rejected(self):
        self.sources[0].unlink()
        self.sources[0].symlink_to(self.sources[1])
        with self.assertRaisesRegex(RuntimeError, "Invalid candidate COSI source"):
            e2e.stage_test_images(self.data, self.images, self.identities)
        self.assertFalse((self.images / "regular.cosi").exists())

    def test_source_replacement_during_open_is_rejected(self):
        original_open = Path.open

        def replace_source(path, *args, **kwargs):
            if path == self.sources[0] and args == ("rb",):
                path.unlink()
                path.symlink_to(self.sources[1])
            return original_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", replace_source):
            with self.assertRaisesRegex(RuntimeError, "changed while opening"):
                e2e.stage_test_images(self.data, self.images, self.identities)
        self.assertFalse((self.images / "regular.cosi").exists())


if __name__ == "__main__":
    unittest.main()
