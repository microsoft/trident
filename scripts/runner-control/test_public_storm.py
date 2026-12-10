import copy
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import public_storm as runner
import host_devices

SOURCE = Path(os.environ["STORM_SOURCE"]) if "STORM_SOURCE" in os.environ else None


class PublicStormTests(unittest.TestCase):
    def qemu_fixture(self, root):
        mounts = "1 0 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
        before = {"loops": [], "mounts": host_devices.mountinfo(mounts)}
        after = {
            "loops": [],
            "mounts": host_devices.mountinfo(
                mounts
                + "2 1 0:45 / /run/qemu rw,nosuid,nodev,relatime - tmpfs tmpfs rw,mode=755,inode64\n"
            ),
        }
        path = root / "packages.stdout"
        path.write_text(runner.QEMU_UNIT_CREATED + "\n")
        runtime = SimpleNamespace(
            root=root,
            reports=root,
            env={},
            persist=lambda: None,
            result={
                "storm": {
                    "hostDependencyEvidence": {
                        "before": before,
                        "after": after,
                        "commandKey": "packages",
                    }
                },
                "commands": {
                    "packages": {
                        "command": [
                            "sudo",
                            "-n",
                            "env",
                            "NEEDRESTART_MODE=a",
                            "apt-get",
                            "-y",
                            "install",
                            *runner.vm_host.PACKAGES,
                        ],
                        "status": "PASS",
                        "exitCode": 0,
                        "stdout": str(path),
                        "stdoutSha256": runner.common.digest(path),
                        "completed": "2026-12-10T05:54:15+00:00",
                    }
                },
            },
        )
        return runtime, before, after

    def test_qemu_runtime_mount_requires_exact_package_evidence_and_no_other_deltas(
        self,
    ):
        for mode in (
            "allowed",
            "wrong-fstype",
            "missing-nosuid",
            "missing-nodev",
            "missing-unit-evidence",
            "extra-mount",
            "changed-mount",
            "removed-mount",
            "loop-change",
            "existed-before-step",
            "missing-receipt",
            "default-mode",
            "replaced-after-step",
            "changed-options-after-step",
            "duplicate-qemu-mount",
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                runtime, before, after = self.qemu_fixture(root)
                if mode == "wrong-fstype":
                    after["mounts"]["2"]["fstype"] = "ext4"
                elif mode in ("missing-nosuid", "missing-nodev"):
                    after["mounts"]["2"]["options"] = (
                        "rw,nodev" if mode == "missing-nosuid" else "rw,nosuid"
                    )
                elif mode == "missing-unit-evidence":
                    (root / "packages.stdout").write_text(
                        "No unit created in this job\n"
                    )
                    runtime.result["commands"]["packages"]["stdoutSha256"] = (
                        runner.common.digest(root / "packages.stdout")
                    )
                elif mode == "extra-mount":
                    after["mounts"]["3"] = {
                        **after["mounts"]["2"],
                        "target": "/unapproved",
                    }
                elif mode == "changed-mount":
                    after["mounts"]["1"]["source"] = "/dev/foreign"
                elif mode == "removed-mount":
                    after["mounts"].pop("1")
                elif mode == "loop-change":
                    after["loops"] = [{"name": "/dev/loop9"}]
                elif mode == "existed-before-step":
                    runtime.result["storm"]["hostDependencyEvidence"]["before"] = (
                        copy.deepcopy(after)
                    )
                elif mode == "missing-receipt":
                    runtime.result["storm"].clear()
                elif mode in ("replaced-after-step", "changed-options-after-step"):
                    after = copy.deepcopy(after)
                    if mode == "replaced-after-step":
                        after["mounts"]["2"]["device"] = "0:99"
                    else:
                        after["mounts"]["2"]["options"] += ",noexec"
                elif mode == "duplicate-qemu-mount":
                    after["mounts"]["3"] = copy.deepcopy(after["mounts"]["2"])
                comparison = host_devices.compare(
                    before,
                    after,
                    disposable_1es=mode != "default-mode",
                    qemu_setup=runner.qemu_setup(runtime),
                )
                self.assertEqual(
                    comparison["status"], "PASS" if mode == "allowed" else "FAIL"
                )
                if mode == "allowed":
                    self.assertEqual(
                        comparison["recordedQemuRuntimeAdded"],
                        {"2": after["mounts"]["2"]},
                    )
                    self.assertTrue(comparison["qemuUnitEvidence"]["created"])

    def test_qemu_output_receipt_rejects_modified_recorded_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime, _, _ = self.qemu_fixture(root)
            (root / "packages.stdout").write_text("Different bytes\n")
            with self.assertRaisesRegex(RuntimeError, "receipt"):
                runner.qemu_setup(runtime)

    def test_dependency_capture_brackets_the_package_step_without_moving_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, before, after = self.qemu_fixture(Path(directory))
            runtime.result["storm"].clear()
            events = []

            def snapshot(name):
                events.append(name)
                return before if name.startswith("before-") else after

            def command(name, argv):
                events.append(name)
                return runner.QEMU_UNIT_CREATED

            def verify(name, value):
                events.append(name)
                self.assertEqual(
                    host_devices.compare(
                        before,
                        value,
                        disposable_1es=True,
                        qemu_setup=runner.qemu_setup(runtime),
                    )["status"],
                    "PASS",
                )

            runtime.host_devices, runtime.command, runtime.verify_devices = (
                snapshot,
                command,
                verify,
            )
            with patch.object(
                runner.vm_host,
                "prepare",
                side_effect=lambda root, env, invoke: invoke(
                    "vm-host-packages",
                    runtime.result["commands"]["packages"]["command"],
                ),
            ):
                runner.prepare_host(runtime)
            self.assertEqual(
                events,
                [
                    "before-vm-host-packages",
                    "beforeVmHostPackagesDeviceDelta",
                    "vm-host-packages",
                    "after-vm-host-packages",
                    "afterVmHostPackagesDeviceDelta",
                ],
            )
            self.assertEqual(set(before["mounts"]), {"1"})

    def test_selected_profiles_consume_the_staged_regular_image_in_frozen_source(self):
        if SOURCE is None:
            self.skipTest(
                "Requires STORM_SOURCE pointing at the frozen candidate checkout"
            )
        configurations = (
            SOURCE / "tools/storm/e2e/configurations/trident_configurations"
        )
        for config in runner.REGULAR_HOST:
            with self.subTest(configuration=config):
                source = (configurations / config / "trident-config.yaml").read_text()
                urls = [
                    line.strip()
                    for line in source.splitlines()
                    if line.strip().startswith("url:")
                ]
                self.assertEqual(
                    urls, ["url: http://NETLAUNCH_HOST_ADDRESS/files/regular.cosi"]
                )

    def catalog(self, module):
        profiles = []
        for runtime in ("host", "container"):
            for config in module.CI_CONFIGURATIONS:
                if (
                    runtime == "host"
                    and config in module.PR_HOST_EXCLUSIONS
                    or runtime == "container"
                    and config in ("memory-constraint-combined", "split", "raid-small")
                ):
                    continue
                cases = (
                    module.REQUIRED_CASES + module.CONDITIONAL_CASES
                    if config in module.AB_CONFIGURATIONS
                    else module.INSTALL_REQUIRED_CASES
                    + tuple(
                        name
                        for name in module.CONDITIONAL_CASES
                        if name != "collect-ab-update-boot-metrics"
                    )
                )
                if config in module.REBUILD_RAID_CONFIGURATIONS:
                    cases += module.REBUILD_RAID_CASES
                profiles.append(
                    {
                        "scenario": f"{config}_vm-{runtime}",
                        "configuration": config,
                        "runtime": runtime,
                        "installerISO": (
                            "trident-split-installer"
                            if config == "split"
                            else (
                                "trident-container-installer"
                                if runtime == "container"
                                else "trident-installer"
                            )
                        ),
                        "cases": list(cases),
                    }
                )
        return {"schemaVersion": 1, "testRing": "pr-e2e", "scenarios": profiles}

    def junit(self, path, profile, fail=None):
        root = ET.Element("testsuite")
        failed = False
        for name in profile["cases"]:
            case = ET.SubElement(
                root,
                "testcase",
                classname=profile["scenario"],
                name=name,
                status="PASS",
            )
            if name == fail:
                failed = True
                case.set("status", "FAIL")
                ET.SubElement(
                    case, "failure", message="install-os: SELinux denial fixture"
                )
            elif failed:
                case.set("status", "NOTRUN")
                ET.SubElement(
                    case, "skipped", type="NotRun", message="prior case failed"
                )
        ET.ElementTree(root).write(path)

    def execute(self, root, fail=None, missing_junit=False):
        if SOURCE is None:
            self.skipTest(
                "Requires STORM_SOURCE pointing at the frozen candidate checkout"
            )
        reports = root / "reports"
        reports.mkdir()
        cohort = root / "cohort"
        cohort.mkdir()
        images = {}
        for name in (
            "trident-installer.iso",
            "trident-testimage_0.cosi",
            "trident-testimage_1.cosi",
        ):
            path = cohort / name
            path.write_bytes(name.encode())
            images[name] = {"path": str(path), "sha256": runner.common.digest(path)}
        result = {"run": "42", "attempt": "1", "images": images, "stormDeadline": 10000}
        calls, cleaned = [], []
        module = runner.helpers(SOURCE, lambda *args, **kwargs: "")
        catalog = self.catalog(module)

        def check_cli(destination):
            (destination / "storm-pr-e2e-catalog.json").write_text(json.dumps(catalog))

        def command(name, argv, **kwargs):
            calls.append((name, argv))
            if name == "guest-routes":
                return "[]"
            if name == "guest-scenario":
                self.assertTrue(result["storm"]["guest"]["armed"])
                storm = argv[argv.index("--observe-command") + 1 :]
                self.assertIn("--pipeline-run", storm)
                self.assertEqual(storm[storm.index("--test-ring") + 1], "pr-e2e")
                for forbidden in (
                    "--installer-loop-diagnostics",
                    "--dump-ssh-key",
                    "--pause-cleanup",
                    "--include",
                ):
                    self.assertNotIn(forbidden, storm)
                profile = next(
                    p for p in catalog["scenarios"] if p["scenario"] == storm[2]
                )
                if not missing_junit:
                    self.junit(Path(storm[storm.index("-j") + 1]), profile, fail)
                observer = Path(argv[argv.index("--reports") + 1])
                observer.mkdir()
                (observer / "state.json").write_text(
                    json.dumps(
                        {
                            "command_observation": {
                                "exit_code": 1 if fail else 0,
                                "group_cleanup": "verified_gone",
                            },
                        }
                    )
                )
            return ""

        def cleanup(runtime):
            guest = runtime.result["storm"]["guest"]
            guest["cleaned"] = True
            cleaned.append(guest["scenario"])

        module.check_cli = check_cli
        module.functional.FunctionalRun = lambda *args: SimpleNamespace(
            before={"domain": [], "pool": ["default"], "network": []},
            prepare=lambda: None,
        )
        runtime = SimpleNamespace(
            root=root,
            source=SOURCE,
            reports=reports,
            result=result,
            env={},
            command=command,
            persist=lambda: None,
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(runner, "build_tools"))
            stack.enter_context(patch.object(runner, "helpers", return_value=module))
            stack.enter_context(patch.object(runner.vm_host, "prepare"))
            stack.enter_context(patch.object(runner, "cleanup", side_effect=cleanup))
            stack.enter_context(
                patch.object(runner.time, "monotonic", side_effect=[0, 10000])
            )
            if fail or missing_junit:
                with self.assertRaises((RuntimeError, FileNotFoundError)):
                    runner.run(runtime)
            else:
                runner.run(runtime)
        return result["storm"], calls, cleaned

    def test_base_success_accounts_for_the_entire_catalog_and_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            state, calls, cleaned = self.execute(Path(directory))
        self.assertEqual(
            state["counts"],
            {
                "scenarios": 24,
                "cases": 579,
                "passed": 36,
                "failed": 0,
                "skipped": 0,
                "notRun": 543,
                "unverified": 0,
            },
        )
        self.assertEqual(cleaned, ["base_vm-host"])
        self.assertEqual(sum(name == "guest-scenario" for name, _ in calls), 1)
        self.assertIn(
            "90-minute",
            state["profiles"]["simple_vm-host"]["cases"]["install-os"]["reason"],
        )
        self.assertIn(
            "different stock image",
            state["profiles"]["root-verity_vm-host"]["cases"]["install-os"]["reason"],
        )
        for config in ("combined", "rerun"):
            self.assertIn(
                "different stock image",
                state["profiles"][config + "_vm-host"]["cases"]["install-os"]["reason"],
            )

    def test_real_install_failure_stops_and_cleans_without_reaching_other_profiles(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            state, calls, cleaned = self.execute(Path(directory), fail="install-os")
        self.assertEqual(state["counts"]["failed"], 1)
        self.assertEqual(
            state["profiles"]["base_vm-host"]["cases"]["install-os"]["status"], "FAIL"
        )
        self.assertEqual(cleaned, ["base_vm-host"])
        self.assertEqual(sum(name == "guest-scenario" for name, _ in calls), 1)

    def test_missing_junit_is_unverified_not_falsely_not_run_or_passed(self):
        with tempfile.TemporaryDirectory() as directory:
            state, _, cleaned = self.execute(Path(directory), missing_junit=True)
        self.assertEqual(state["counts"]["unverified"], 36)
        self.assertEqual(state["counts"]["passed"], 0)
        self.assertEqual(cleaned, ["base_vm-host"])

    def test_foreign_cleanup_namespace_is_rejected_before_resource_access(self):
        state = {
            "guest": {
                "armed": True,
                "scenario": "base_vm-host",
                "namespace": "foreign",
                "before": {"domain": [], "pool": []},
            }
        }
        runtime = SimpleNamespace(result={"run": "42", "attempt": "1", "storm": state})
        with patch.object(runner, "helpers") as helpers, self.assertRaisesRegex(
            RuntimeError, "authority"
        ):
            runner.cleanup(runtime)
        helpers.assert_not_called()

    def test_publication_is_text_only_bounded_and_excludes_nested_disks_and_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports, docker = root / "reports", root / "docker"
            reports.mkdir()
            docker.mkdir()
            (reports / "summary.json").write_text(
                json.dumps({"status": "FAIL", "padding": "x" * 300000})
            )
            (reports / "console.stdout").write_text("a" * 300000)
            (reports / "guest.raw").write_bytes(b"disk")
            (reports / "private").mkdir()
            (reports / "private/ssh-key").write_bytes(
                b"-----BEGIN OPENSSH PRIVATE KEY-----"
            )
            runner.publish(reports, docker)
            published = reports / "published"
            self.assertEqual(
                json.loads((published / "cohort-summary.json").read_text())["status"],
                "FAIL",
            )
            self.assertLess(
                (published / "cohort-console.stdout").stat().st_size, 300000
            )
            self.assertEqual(
                set(p.name for p in published.iterdir()),
                {
                    "cohort-summary.json",
                    "cohort-console.stdout",
                    "publication-manifest.json",
                },
            )

    def test_private_key_or_binary_refusal_never_commits_partial_publication(self):
        for data in (b"-----BEGIN OPENSSH PRIVATE KEY-----", b"raw\0disk"):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                reports, docker = root / "reports", root / "docker"
                reports.mkdir()
                docker.mkdir()
                (reports / "console.stdout").write_bytes(data)
                with self.assertRaisesRegex(RuntimeError, "private-key"):
                    runner.publish(reports, docker)
                self.assertFalse((reports / "published").exists())

    def test_junit_duplicate_identity_rejects_without_overwriting_case_outcomes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "junit.xml"
            profile = {
                "scenario": "base_vm-host",
                "cases": {"install-os": {"status": "UNKNOWN"}},
            }
            self.junit(path, profile)
            value = ET.parse(path)
            value.getroot().append(copy.deepcopy(value.getroot()[0]))
            value.write(path)
            with self.assertRaisesRegex(RuntimeError, "registered"):
                runner.apply_junit(path, profile)
            self.assertEqual(profile["cases"]["install-os"]["status"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
