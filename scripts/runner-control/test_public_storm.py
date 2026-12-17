import copy
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import public_storm as runner
import host_devices

SOURCE = Path(os.environ["STORM_SOURCE"]) if "STORM_SOURCE" in os.environ else None


class PublicStormTests(unittest.TestCase):
    def test_serial_is_sanitized_scanned_and_requires_real_command_line_arguments(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source, output = root / "serial.log", root / "safe.log"
            arguments = "console=tty0 console=ttyS0 rd.luks=0 " + " ".join(
                runner.public_cohort.INSTALLER_CONSOLE_ARGS
            )
            raw = (
                b"\x1b[31m[ 0.000] Command line: "
                + arguments.encode()
                + b"\x1b[0m\x00\n\xff"
            )
            source.write_bytes(raw)
            receipt = runner.project_serial(source, output)
            self.assertEqual(receipt["kernelArgumentsStatus"], "PASS")
            self.assertEqual(receipt["sha256"], runner.hashlib.sha256(raw).hexdigest())
            self.assertIn("invalid-utf8-replaced-with-U+FFFD", receipt["transforms"])
            self.assertNotIn(b"\x1b", output.read_bytes())
            self.assertNotIn(b"\0", output.read_bytes())
            for text in (
                arguments,
                "Command line: " + arguments.replace("console=ttyS0", "console=ttyS1"),
                "Command line: " + arguments.replace("systemd.log_level=info", ""),
                "Command line: " + arguments.replace("modules-load=virtio_net", ""),
            ):
                source.write_text(text)
                self.assertEqual(
                    runner.project_serial(source, output)["kernelArgumentsStatus"],
                    "FAIL",
                )
            output.unlink()
            source.write_bytes(
                raw
                + b"x" * runner.MAX_PROJECTED_TEXT
                + b"\n-----BEGIN OPENSSH PRIVATE KEY-----"
            )
            receipt = runner.project_serial(source, output)
            self.assertNotIn(b"PRIVATE KEY", output.read_bytes())
            self.assertGreater(receipt["lineCounts"]["raw"]["redactedLines"], 0)

    def test_serial_redacts_pem_pgp_blocks_neighbors_and_credentials_only(self):
        for label in ("RSA PRIVATE KEY", "PGP PRIVATE KEY BLOCK", "CERTIFICATE"):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                source, output = root / "serial.log", root / "storm-base-serial.log"
                lines = [
                    "safe start",
                    "before two",
                    "before one",
                    f"-----BEGIN {label}-----",
                    "opaque base64 payload",
                    f"-----END {label}-----",
                    "after one",
                    "after two",
                    "safe middle",
                    "gap one",
                    "gap two",
                    "Authorization: Bearer sensitive-value",
                    "trailing one",
                    "trailing two",
                    "safe end",
                ]
                raw = "\n".join(lines).encode()
                source.write_bytes(raw)
                receipt = runner.project_serial(source, output)
                actual = output.read_text().splitlines()
                for index in (*range(1, 8), *range(9, 14)):
                    self.assertTrue(
                        actual[index].startswith(f"[REDACTED line {index + 1}:")
                    )
                for index in (0, 8, 14):
                    self.assertEqual(actual[index], lines[index])
                self.assertEqual(source.read_bytes(), raw)
                self.assertEqual(
                    receipt["lineCounts"]["raw"]["matchedLineCounts"]["pem-block"], 3
                )
                self.assertEqual(
                    receipt["lineCounts"]["raw"]["matchedLineCounts"][
                        "secret-signature"
                    ],
                    1,
                )
                self.assertEqual(
                    receipt["redactedSha256"], runner.common.digest(output)
                )
                self.assertEqual(receipt["bytes"], len(raw))
                self.assertEqual(
                    receipt["sha256"], runner.hashlib.sha256(raw).hexdigest()
                )
                docker = root / "docker"
                docker.mkdir()
                reports = root / "reports"
                reports.mkdir()
                output.rename(reports / output.name)
                output.with_suffix(".redaction.json").rename(
                    reports / output.with_suffix(".redaction.json").name
                )
                self.assertEqual(runner.publish(reports, docker)["status"], "PASS")
                published = reports / "published"
                manifest = json.loads(
                    (published / "publication-manifest.json").read_text()
                )
                self.assertEqual(
                    manifest["cohort-storm-base-serial.log"]["serialProjection"],
                    receipt,
                )
                for path in published.iterdir():
                    content = path.read_bytes()
                    self.assertNotIn(b"sensitive-value", content)
                    self.assertNotIn(b"opaque base64 payload", content)
                    self.assertNotEqual(content, raw)

    def test_serial_rescans_after_redaction_and_refuses_residual_secret(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source, output = root / "serial.log", root / "safe.log"
            source.write_bytes(b"password=still-sensitive")
            with patch.object(
                runner, "redact_serial_lines", side_effect=lambda data: (data, {})
            ):
                with self.assertRaises(runner.ReportRefused):
                    runner.project_serial(source, output)
            self.assertFalse(output.exists())
            receipt = json.loads(output.with_suffix(".redaction.json").read_text())
            self.assertNotIn("still-sensitive", json.dumps(receipt))
            self.assertEqual(receipt["redactedSha256"], runner.common.digest(source))

    def test_serial_redacts_cross_line_and_sanitized_only_credentials(self):
        for data in (
            b"prefix\npassword=\nvalue\nsuffix",
            b"prefix\npass\x00word=value\nsuffix",
            b"prefix\n-----BEGIN PGP SECRET KEY BLOCK-----\nunclosed payload\nsuffix",
        ):
            with self.subTest(data=data):
                redacted, _ = runner.redact_serial_lines(data)
                text, _ = runner.sanitized_text(redacted)
                redacted, _ = runner.redact_serial_lines(text.encode())
                self.assertFalse(runner.secret_rules(redacted))
                self.assertNotIn(b"value", redacted)
                self.assertNotIn(b"unclosed payload", redacted)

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
                            "-o",
                            "Acquire::Retries=3",
                            "-o",
                            "Acquire::http::Timeout=60",
                            "-o",
                            "Acquire::https::Timeout=60",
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
                self.assertEqual(
                    argv,
                    [
                        "sudo",
                        "-n",
                        "env",
                        "NEEDRESTART_MODE=a",
                        "apt-get",
                        "-o",
                        "Acquire::Retries=3",
                        "-o",
                        "Acquire::http::Timeout=60",
                        "-o",
                        "Acquire::https::Timeout=60",
                        "-y",
                        "install",
                        *runner.vm_host.PACKAGES,
                    ],
                )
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
                    [
                        "sudo",
                        "-n",
                        "env",
                        "NEEDRESTART_MODE=a",
                        "apt-get",
                        "-y",
                        "install",
                        *runner.vm_host.PACKAGES,
                    ],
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

    def catalog(self, module, ring="pr-e2e"):
        profiles = []
        container_exclusions = ("memory-constraint-combined", "split") + (
            ("raid-small",) if ring == "pr-e2e" else ()
        )
        for runtime in ("host", "container"):
            for config in module.CI_CONFIGURATIONS:
                if (
                    runtime == "host"
                    and ring == "pr-e2e"
                    and config in module.PR_HOST_EXCLUSIONS
                    or runtime == "container"
                    and config in container_exclusions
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
        return {"schemaVersion": 1, "testRing": ring, "scenarios": profiles}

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
                time="0.25",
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

    def execute(
        self,
        root,
        fail=None,
        missing_junit=False,
        refused_serial=False,
        batch=None,
        fail_scenarios=None,
        clock=None,
        monitor_failed=(),
    ):
        if SOURCE is None:
            self.skipTest(
                "Requires STORM_SOURCE pointing at the frozen candidate checkout"
            )
        reports = root / "reports"
        reports.mkdir()
        cohort = root / "cohort"
        cohort.mkdir()
        images = {}
        batch_cohort = runner.BATCHES[batch or runner.DEFAULT_BATCH]["cohort"]
        names = [item[3] for item in runner.public_cohort.recipes_for(batch_cohort)]
        if batch_cohort["containerArchive"]:
            names.append(runner.public_cohort.CONTAINER_ARCHIVE)
        signing = {}
        for kind in batch_cohort.get("signedCosis", []):
            image = runner.public_cohort.SIGNED_COSIS[kind][0]
            names += [f"{image}_0.cosi", f"{image}_1.cosi"]
            cert = cohort / f"{kind}-ca_cert.pem"
            cert.write_text("-----BEGIN CERTIFICATE-----\n")
            signing[kind] = {"path": str(cert), "sha256": runner.common.digest(cert)}
        for name in names:
            path = cohort / name
            path.write_bytes(name.encode())
            images[name] = {"path": str(path), "sha256": runner.common.digest(path)}
        result = {"run": "42", "attempt": "1", "images": images, "stormDeadline": 10000}
        if signing:
            result["signingCerts"] = signing
        if batch:
            result["stormBatch"] = batch
        ring = runner.BATCHES[batch or runner.DEFAULT_BATCH]["ring"]
        calls, cleaned = [], []
        module = runner.helpers(SOURCE, lambda *args, **kwargs: "")
        catalogs = {name: self.catalog(module, name) for name in ("pr-e2e", "ci")}
        catalog = catalogs[ring]

        def check_cli(destination):
            for name, value in catalogs.items():
                (destination / f"storm-{name}-catalog.json").write_text(json.dumps(value))

        def command(name, argv, **kwargs):
            calls.append((name, argv))
            if name == "guest-routes":
                return "[]"
            if name == "guest-scenario":
                self.assertTrue(result["storm"]["guest"]["armed"])
                storm = argv[argv.index("--observe-command") + 1 :]
                self.assertIn("--pipeline-run", storm)
                self.assertEqual(storm[storm.index("--test-ring") + 1], ring)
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
                failing = fail if fail_scenarios is None or storm[2] in fail_scenarios else None
                if not (
                    missing_junit is True
                    or isinstance(missing_junit, set)
                    and storm[2] in missing_junit
                ):
                    self.junit(Path(storm[storm.index("-j") + 1]), profile, failing)
                serial = (
                    Path(storm[storm.index("-j") + 1]).parent
                    / "artifacts/install/serial.log"
                )
                serial.parent.mkdir(parents=True)
                if refused_serial:
                    serial.write_bytes(b"-----BEGIN OPENSSH PRIVATE KEY-----")
                else:
                    serial.write_text(
                        "Command line: console=ttyS0 "
                        + " ".join(runner.public_cohort.INSTALLER_CONSOLE_ARGS)
                        + "\n"
                    )
                observer = Path(argv[argv.index("--reports") + 1])
                observer.mkdir()
                observation = {"exit_code": 1 if failing else 0, "group_cleanup": "verified_gone"}
                if storm[2] in monitor_failed:
                    observation = {"status": "monitor_failed", "returncode": -15,
                                   "monitor_error_class": "ControlError", "group_cleanup": "verified_gone"}
                (observer / "state.json").write_text(json.dumps({"command_observation": observation}))
            return ""

        def cleanup(runtime):
            guest = runtime.result["storm"]["guest"]
            guest["cleaned"] = True
            cleaned.append(guest["scenario"])

        module.check_cli = check_cli
        module.functional.FunctionalRun = lambda *args, **kwargs: SimpleNamespace(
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
            echoed = stack.enter_context(redirect_stdout(io.StringIO()))
            if refused_serial:
                stack.enter_context(
                    patch.object(
                        runner,
                        "redact_serial_lines",
                        side_effect=lambda data: (data, {}),
                    )
                )
                project_serial = runner.project_serial

                def check_before_projection(source, destination):
                    self.assertIn("case=install-os status=FAIL", echoed.getvalue())
                    self.assertIn(
                        "STORM_OBSERVER scenario=base_vm-host exit_code=1",
                        echoed.getvalue(),
                    )
                    return project_serial(source, destination)

                stack.enter_context(
                    patch.object(
                        runner, "project_serial", side_effect=check_before_projection
                    )
                )
            stack.enter_context(patch.object(runner, "build_tools"))
            stack.enter_context(patch.object(runner, "helpers", return_value=module))
            stack.enter_context(patch.object(runner.vm_host, "prepare"))
            stack.enter_context(patch.object(runner, "cleanup", side_effect=cleanup))
            stack.enter_context(
                patch.object(
                    runner.time,
                    "monotonic",
                    **(
                        {"side_effect": clock}
                        if clock
                        else {"return_value": 0}
                        if batch
                        else {"side_effect": [0, 10000]}
                    ),
                )
            )
            if fail or missing_junit or monitor_failed:
                with self.assertRaises((RuntimeError, FileNotFoundError)) as raised:
                    runner.run(runtime)
                self.last_error = raised.exception
            else:
                runner.run(runtime)
        self.last_echo = echoed.getvalue()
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
            "STORM_OBSERVER scenario=base_vm-host exit_code=0", self.last_echo
        )
        self.assertIn(
            "case=install-os status=PASS duration_seconds=0.25", self.last_echo
        )
        self.assertEqual(self.last_echo.count("STORM_CASE "), 579)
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
        self.assertIn(
            "case=install-os status=FAIL duration_seconds=0.25", self.last_echo
        )
        self.assertEqual(self.last_echo.count("STORM_CASE "), 579)
        self.assertEqual(
            state["profiles"]["base_vm-host"]["cases"]["install-os"]["status"], "FAIL"
        )
        self.assertEqual(cleaned, ["base_vm-host"])
        self.assertEqual(sum(name == "guest-scenario" for name, _ in calls), 1)

    def test_encrypted_batch_runs_control_first_and_records_every_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            state, calls, cleaned = self.execute(
                Path(directory),
                fail="install-os",
                batch="encrypted-host-ci",
                fail_scenarios={"encrypted-partition_vm-host", "encrypted-raid_vm-host"},
            )
        order = [
            "encrypted-swap_vm-host",
            "encrypted-partition_vm-host",
            "encrypted-raid_vm-host",
        ]
        self.assertEqual(cleaned, order)
        self.assertEqual(sum(name == "guest-scenario" for name, _ in calls), 3)
        self.assertEqual(state["batch"], "encrypted-host-ci")
        self.assertEqual(state["failedScenarios"], order[1:])
        self.assertEqual(
            state["profiles"]["encrypted-swap_vm-host"]["cases"]["install-os"]["status"],
            "PASS",
        )
        for name in order[1:]:
            self.assertEqual(
                state["profiles"][name]["cases"]["install-os"]["status"], "FAIL"
            )
        self.assertEqual(state["counts"]["scenarios"], 30)
        self.assertEqual(state["counts"]["cases"], 729)
        self.assertEqual(self.last_echo.count("STORM_CASE "), 729)
        self.assertIn(
            "Not selected by approved batch encrypted-host-ci",
            state["profiles"]["base_vm-host"]["cases"]["install-os"]["reason"],
        )
        self.assertIn(
            "different stock image",
            state["profiles"]["root-verity_vm-host"]["cases"]["install-os"]["reason"],
        )

    def test_encrypted_batch_all_pass_completes_without_required_base(self):
        with tempfile.TemporaryDirectory() as directory:
            state, _, cleaned = self.execute(
                Path(directory), batch="encrypted-host-ci"
            )
        self.assertEqual(len(cleaned), 3)
        self.assertNotIn("failedScenarios", state)
        self.assertFalse(state["profiles"]["base_vm-host"].get("attempted"))

    def test_encrypted_batch_continues_after_missing_junit_as_unverified(self):
        with tempfile.TemporaryDirectory() as directory:
            state, calls, cleaned = self.execute(
                Path(directory),
                batch="encrypted-host-ci",
                missing_junit={"encrypted-partition_vm-host"},
            )
        self.assertEqual(len(cleaned), 3)
        self.assertEqual(state["failedScenarios"], ["encrypted-partition_vm-host"])
        self.assertIn("junitError", state["profiles"]["encrypted-partition_vm-host"])
        self.assertEqual(
            state["profiles"]["encrypted-raid_vm-host"]["cases"]["install-os"]["status"],
            "PASS",
        )
        self.assertEqual(state["counts"]["unverified"], 11)

    def test_encrypted_batch_without_time_for_all_scenarios_is_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            state, _, cleaned = self.execute(
                Path(directory),
                batch="encrypted-host-ci",
                clock=[0, 9000, 9000],
                fail="never-matches",
            )
        self.assertIn("Incomplete batch", str(self.last_error))
        self.assertIn("encrypted-raid_vm-host", str(self.last_error))
        self.assertEqual(cleaned, ["encrypted-swap_vm-host"])

    def test_rejected_junit_leaves_no_partial_outcomes(self):
        profile = {
            "scenario": "encrypted-raid_vm-host",
            "cases": {
                name: {"status": "UNKNOWN", "reason": "admitted"}
                for name in ("install-os", "validate-install")
            },
        }
        before = json.loads(json.dumps(profile))
        root = ET.Element("testsuite")
        ET.SubElement(
            root,
            "testcase",
            classname=profile["scenario"],
            name="install-os",
            status="PASS",
            time="1",
        )
        ET.SubElement(
            root,
            "testcase",
            classname=profile["scenario"],
            name="validate-install",
            status="WEIRD",
            time="1",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "junit.xml"
            ET.ElementTree(root).write(path)
            with self.assertRaisesRegex(RuntimeError, "Unrecognized"):
                runner.apply_junit(path, profile)
        self.assertEqual(profile, before)

    def test_every_batch_names_catalog_scenarios_and_unique_stage_names(self):
        module = runner.helpers(SOURCE, lambda *args, **kwargs: "") if SOURCE else None
        for name, batch in runner.BATCHES.items():
            with self.subTest(batch=name):
                selected = runner.selected_names(batch)
                self.assertEqual(len(selected), len(set(selected)))
                self.assertTrue(all(seconds >= 300 for _, seconds in batch["scenarios"]))
                stages = [
                    runner.public_cohort.COSIS[kind][3] for kind in batch["cohort"]["cosis"]
                ]
                self.assertEqual(len(stages), len(set(stages)))
                container = batch["cohort"]["installer"] == "container"
                self.assertEqual(batch["cohort"]["containerArchive"], container)
                self.assertTrue(
                    all(scenario.endswith("_vm-container") == container for scenario in selected)
                )
                if module and batch.get("ring"):
                    catalog = {
                        p["scenario"] for p in self.catalog(module, batch["ring"])["scenarios"]
                    }
                    self.assertLessEqual(set(selected), catalog)
        self.assertEqual(
            runner.BATCHES[runner.DEFAULT_BATCH]["cohort"], runner.public_cohort.DEFAULT_COHORT
        )

    def test_container_batch_stages_archive_and_uses_container_installer(self):
        with tempfile.TemporaryDirectory() as directory:
            state, calls, cleaned = self.execute(Path(directory), batch="C-V")
            storm = [argv for name, argv in calls if name == "guest-scenario"][0]
            storm = storm[storm.index("--observe-command") + 1 :]
            staged = sorted(
                path.name
                for path in Path(storm[storm.index("--test-image-dir") + 1]).iterdir()
            )
        self.assertEqual(cleaned, ["root-verity_vm-container", "raid-small_vm-container"])
        self.assertTrue(storm[storm.index("--iso") + 1].endswith("trident-container-installer.iso"))
        self.assertEqual(
            staged,
            ["regular.cosi", "regular_v2.cosi", "trident-container.tar.gz", "verity.cosi", "verity_v2.cosi"],
        )
        self.assertNotIn("failedScenarios", state)

    def test_every_scenario_uses_owned_guest_storage_with_search_grant(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            sibling = root / "work-sibling"
            sibling.mkdir(mode=0o755)
            sibling.chmod(0o755)
            state, calls, _ = self.execute(root, batch="H-U2a")
            self.assertEqual(stat.S_IMODE(sibling.stat().st_mode), 0o750)
            runs = [argv for name, argv in calls if name == "guest-scenario"]
            storm = runs[0][runs[0].index("--observe-command") + 1 :]
            storage = root / runner.GUEST_STORAGE
            self.assertEqual(storm[storm.index("--storage-directory") + 1], str(storage))
            self.assertEqual(state["guest"]["storageDirectory"], str(storage))
            self.assertEqual(
                [item["path"] for item in state["guest"]["searchGrant"]], [str(root), str(storage)]
            )
            runner.revoke_guest_search(SimpleNamespace(result={"storm": state}, persist=lambda: None), "guest")
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(storage.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(sibling.stat().st_mode), 0o755)

    def test_host_sample_reports_memory_swap_load_and_largest_qemu_rss(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            (proc / "meminfo").write_text("MemTotal: 32000000 kB\nMemAvailable: 2048000 kB\nSwapFree: 1024000 kB\n")
            (proc / "loadavg").write_text("7.50 6.00 5.25 3/900 1234\n")
            for pid, comm, rss in (("10", "qemu-system-x86\n", 4096000), ("11", "qemu-system-x86\n", 8192000),
                                   ("12", "python3\n", 99999999)):
                (proc / pid).mkdir()
                (proc / pid / "comm").write_text(comm)
                (proc / pid / "status").write_text(f"Name: x\nVmRSS:\t{rss} kB\n")
            (proc / "13").mkdir()  # exited between listing and reading
            with patch.object(runner.os, "statvfs", return_value=SimpleNamespace(f_bavail=3 * 1024**2, f_frsize=4096)):
                self.assertEqual(
                    runner.host_sample(proc),
                    "HOST_SAMPLE root_free_mb=12288 mem_available_mb=2000 swap_free_mb=1000 "
                    "load=7.50/6.00/5.25 qemu_top_rss_mb=8000",
                )

    def test_host_sampler_writes_whole_lines_to_its_own_fd_and_joins(self):
        read_fd, write_fd = os.pipe()
        try:
            with patch.object(runner, "host_sample", return_value="HOST_SAMPLE x=1"):
                sampler = runner.HostSampler(interval=0.01, fd=write_fd).start()
                time.sleep(0.05)
                sampler.stop()
            self.assertFalse(sampler.thread.is_alive())
            os.close(write_fd)
            write_fd = None
            data = b""
            while chunk := os.read(read_fd, 4096):
                data += chunk
            lines = data.decode().splitlines()
            self.assertTrue(lines)
            self.assertTrue(all(line == "HOST_SAMPLE x=1" for line in lines))
        finally:
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)

    def test_monitor_failed_observation_is_a_failure_not_a_driver_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            state, _, cleaned = self.execute(
                Path(directory), batch="H-U1", fail_scenarios=set(),
                monitor_failed={"usr-verity-raid_vm-host"},
            )
        self.assertEqual(cleaned, runner.selected_names(runner.BATCHES["H-U1"]))
        self.assertEqual(state["failedScenarios"], ["usr-verity-raid_vm-host"])
        command = state["profiles"]["usr-verity-raid_vm-host"]["command"]
        self.assertEqual(command["monitor_error_class"], "ControlError")
        self.assertIn("exit_code=None status=monitor_failed", self.last_echo)
        self.assertIn("failing scenarios: usr-verity-raid_vm-host", str(self.last_error))

    def test_signed_batches_stage_usrverity_pair_and_pass_signing_cert(self):
        for batch, archive in (("H-U1", False), ("C-U1", True)):
            with self.subTest(batch=batch), tempfile.TemporaryDirectory() as directory:
                state, calls, cleaned = self.execute(Path(directory), batch=batch)
                runs = [argv for name, argv in calls if name == "guest-scenario"]
                storm = runs[0][runs[0].index("--observe-command") + 1 :]
                staged = sorted(
                    path.name for path in Path(storm[storm.index("--test-image-dir") + 1]).iterdir()
                )
                kind = runner.BATCHES[batch]["cohort"]["signedCosis"][0]
                self.assertEqual(
                    staged,
                    ["trident-container.tar.gz"] * archive + ["usrverity.cosi", "usrverity_v2.cosi"],
                )
                self.assertTrue(all("--signing-cert" in run for run in runs))
                self.assertTrue(storm[storm.index("--signing-cert") + 1].endswith(f"{kind}-ca_cert.pem"))
                self.assertEqual(cleaned, runner.selected_names(runner.BATCHES[batch]))

    def test_vm_flags_match_pipeline_templates(self):
        mic = "mcr.microsoft.com/azurelinux/imagecustomizer@sha256:" + "0" * 64
        self.assertEqual(
            runner.vm_flags("rollback", "qemu", mic),
            ["--verbose", "--secure-boot", "--uki", "--image-customizer-image", mic,
             "--skip-extension-testing", "--skip-runtime-updates", "--skip-netplan-runtime-testing"],
        )
        self.assertEqual(
            runner.vm_flags("rollback", "uki", mic),
            ["--verbose", "--uki", "--image-customizer-image", mic],
        )
        self.assertEqual(
            runner.vm_flags("servicing", "qemu", mic),
            ["--verbose", "--secure-boot", "--retry-count", "3", "--rollback-retry-count", "3", "--rollback"],
        )
        self.assertNotIn("--secure-boot", runner.vm_flags("servicing", "uki", mic))
        builds = runner.public_cohort.recipes_for(runner.BATCHES["VM"]["cohort"])
        self.assertEqual(
            [(b[1], b[2], b[3], b[4]) for b in builds],
            [
                ("base/baseimg-grub-verity.yaml", "qemu_guest.vhdx", "trident-vm-grub-verity-testimage.qcow2", "qcow2"),
                ("base/updateimg-grub-verity.yaml", "qemu_guest.vhdx", "trident-vm-grub-verity-testimage_0.cosi", "cosi"),
                ("base/updateimg-grub-verity.yaml", "qemu_guest.vhdx", "trident-vm-grub-verity-testimage_1.cosi", "cosi"),
                ("base/baseimg-usr-verity.yaml", "qemu_guest.vhdx", "trident-vm-usr-verity-testimage.qcow2", "qcow2"),
                ("base/baseimg-usr-verity.yaml", "qemu_guest.vhdx", "trident-vm-usr-verity-testimage_0.cosi", "cosi"),
                ("base/baseimg-usr-verity.yaml", "qemu_guest.vhdx", "trident-vm-usr-verity-testimage_1.cosi", "cosi"),
            ],
        )

    def test_vm_config_places_key_in_real_candidate_recipe_layout(self):
        if SOURCE is None:
            self.skipTest("Requires STORM_SOURCE pointing at the frozen candidate checkout")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def command(name, argv, **kwargs):
                key = Path(argv[argv.index("-f") + 1])
                key.write_text("private")
                key.with_suffix(".pub").write_text("ssh-rsa AAAA trident-vm-test")
                return ""

            runtime = SimpleNamespace(root=root, command=command)
            source = SOURCE / "tests/images" / runner.public_cohort.VM_RECIPE
            receipt = runner.public_cohort.vm_config(runtime, source, root / "vm-config")
            placed = root / "vm-config" / runner.public_cohort.VM_SSH_KEY
            self.assertEqual(placed.read_text(), "ssh-rsa AAAA trident-vm-test")
            self.assertFalse((source / runner.public_cohort.VM_SSH_KEY).exists())
            for flavor in runner.public_cohort.VM_FLAVORS.values():
                for config in flavor[:2]:
                    self.assertTrue((root / "vm-config" / config).is_file())
            self.assertEqual(receipt["addedFile"], "base/files/id_rsa.pub")
    def vm_cleanup_fixture(self, root, pool_target, leftover=()):
        before = {"domain": [], "network": ["default"], "pool": ["default"]}
        live = {"domain": [runner.VM_NAME], "network": ["default"], "pool": ["default", "inputs"]}
        containers = {"owned1", *leftover}
        calls = []

        def command(name, argv, **kwargs):
            calls.append((name, argv))
            if name == "vm-containers":
                return "\n".join(sorted(containers))
            if name == "vm-container-remove":
                containers.discard(argv[-1])
            if name == "vm-undefine":
                live["domain"] = []
            if name == "vm-pool-xml":
                return f"<pool><name>inputs</name><target><path>{pool_target}</path></target></pool>"
            if name == "vm-pool-undefine":
                live["pool"] = ["default"]
            return ""

        module = SimpleNamespace(functional=SimpleNamespace(inventory=lambda: json.loads(json.dumps(live))))
        runtime = SimpleNamespace(
            root=root, source=root, command=command, persist=lambda: None,
            result={"storm": {"vmGuest": {"before": before, "armed": True, "cleaned": False,
                                          "containersBefore": ["owned1"]}}},
        )
        return runtime, module, calls

    def test_vm_cleanup_removes_only_owned_vm_pool_and_fixed_serial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "storm-private/rollback-qemu"
            (raw / "inputs").mkdir(parents=True)
            serial = root / "fixed-serial.log"
            serial.write_text("login:")
            runtime, module, calls = self.vm_cleanup_fixture(root, raw / "inputs", leftover=["storm-ic"])
            with patch.object(runner, "helpers", return_value=module), patch.object(runner, "VM_SERIAL", serial):
                runner.vm_cleanup(runtime, raw)
            names = [name for name, _ in calls]
            self.assertEqual(runtime.result["storm"]["vmGuest"]["reapedContainers"], ["storm-ic"])
            self.assertEqual(
                names,
                ["vm-containers", "vm-container-remove", "vm-containers", "vm-destroy", "vm-undefine", "vm-pool-xml", "vm-pool-destroy", "vm-pool-undefine",
                 "vm-serial-copy", "vm-serial-remove", "vm-owner-restore"],
            )
            self.assertTrue(runtime.result["storm"]["vmGuest"]["cleaned"])
            chown = dict(calls)["vm-owner-restore"]
            self.assertEqual(chown[-1], str((root / "storm-private").resolve()))
            self.assertIn("-h", chown)

    def test_guest_search_grant_is_other_execute_only_and_cleanup_restores_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "storm-private/rollback-qemu"
            inputs = raw / "inputs"
            inputs.mkdir(parents=True)
            chain = [root, root / "storm-private", raw, inputs]
            for path, mode in zip(chain, (0o700, 0o755, 0o700, 0o700)):
                path.chmod(mode)
            secret = root / "vm-ssh"
            secret.mkdir(mode=0o700)
            runtime, module, calls = self.vm_cleanup_fixture(root, inputs)
            runner.grant_guest_search(runtime, chain)
            runner.grant_guest_search(runtime, chain[:2])
            self.assertEqual(
                [stat.S_IMODE(path.stat().st_mode) for path in chain],
                [0o701, 0o755, 0o701, 0o701],
            )
            self.assertEqual(len(runtime.result["storm"]["vmGuest"]["searchGrant"]), 4)
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o700)
            with patch.object(runner, "helpers", return_value=module), patch.object(
                runner, "VM_SERIAL", root / "absent.log"
            ):
                runner.vm_cleanup(runtime, raw)
            self.assertEqual(
                [stat.S_IMODE(path.stat().st_mode) for path in chain],
                [0o700, 0o755, 0o700, 0o700],
            )
            self.assertEqual(runtime.result["storm"]["vmGuest"]["searchGrant"], [])
            with patch.object(runner.os, "getuid", return_value=os.getuid() + 1):
                with self.assertRaisesRegex(RuntimeError, "foreign path"):
                    runner.grant_guest_search(runtime, [root])
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)

    def test_vm_batches_expected_counts_match_their_runs(self):
        for name in ("VM", "VM-S"):
            batch = runner.BATCHES[name]
            cases = sum(len(runner.VM_CASES[kind]) for kind, _, _ in batch["runs"])
            self.assertEqual(batch["expected"], (len(batch["runs"]), cases), name)
        self.assertEqual({kind for kind, _, _ in runner.BATCHES["VM-S"]["runs"]}, {"servicing"})
        self.assertEqual({flavor for _, flavor, _ in runner.BATCHES["VM-S"]["runs"]}, {"qemu", "uki"})

    def test_vm_relative_inputs_cover_storm_cwd_paths(self):
        source = os.environ.get("STORM_SOURCE")
        if not source:
            self.skipTest("STORM_SOURCE not set")
        source = Path(source)
        for relative in runner.VM_RELATIVE_INPUTS:
            if not relative.startswith("bin/"):
                self.assertTrue((source / relative).is_file(), relative)
        update = (source / "tools/storm/servicing/tests/update.go").read_text()
        script = re.search(r'triggerRollbackScript := "([^"]+)"', update)[1]
        self.assertIn(script, runner.VM_RELATIVE_INPUTS)
        netlisten = (source / "tools/storm/utils/netlisten/netlisten.go").read_text()
        self.assertIn(re.search(r'cmdPath := "([^"]+)"', netlisten)[1], runner.VM_RELATIVE_INPUTS)

    def test_iso_cleanup_copies_evidence_then_removes_only_template_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            raw.mkdir()
            fixed = [root / name for name in ("iso", "volume", "serial0.log", "test.log")]
            for path in fixed:
                path.write_text("x")
            before = {"domain": [], "network": ["default"], "pool": ["default"]}
            live = {"domain": [runner.AZL_VM], "network": ["default", runner.AZL_NETWORK], "pool": ["default"]}
            calls = []
            domstate = ["running"]

            def command(name, argv, **kwargs):
                calls.append((name, argv))
                if name == "azl-domstate":
                    return domstate[0] + "\n"
                if name == "azl-undefine":
                    live["domain"] = []
                if name == "azl-net-destroy":
                    live["network"] = ["default"]
                if name == "azl-log-copy":
                    Path(argv[-1]).write_text(Path(argv[-2]).read_text())
                if name == "azl-fixed-remove":
                    Path(argv[-1]).unlink()
                return ""

            reports = root / "reports"
            reports.mkdir()
            module = SimpleNamespace(functional=SimpleNamespace(inventory=lambda: json.loads(json.dumps(live))))
            case = {"status": "FAIL", "reason": "exit 1"}
            runtime = SimpleNamespace(root=root, source=root, command=command, persist=lambda: None, reports=reports,
                                      result={"storm": {
                                          "profiles": {"azl-unattended": {"scenario": "azl-unattended",
                                                                          "cases": {runner.AZL_CASE: case}}},
                                          "isoGuest": {"before": before, "armed": True, "cleaned": False,
                                                       "raw": str(raw)}}})
            with patch.object(runner, "helpers", return_value=module), \
                    patch.object(runner, "AZL_FIXED", tuple(fixed)), \
                    patch.object(runner, "AZL_SERIAL", fixed[2]), patch.object(runner, "AZL_TEST_LOG", fixed[3]), \
                    patch.object(runner, "root_path_exists", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "still 'running'"):
                    runner.iso_cleanup(runtime)
                self.assertNotIn("azl-undefine", [name for name, _ in calls])
                domstate[0] = "shut off"
                fixed[1].unlink()
                fixed[1].symlink_to(fixed[0])
                with self.assertRaisesRegex(RuntimeError, "not a regular file"):
                    runner.iso_cleanup(runtime)
                self.assertNotIn("azl-fixed-remove", [name for name, _ in calls])
                fixed[1].unlink()
                fixed[1].write_text("x")
                calls.clear()
                runner.iso_cleanup(runtime)
            names = [name for name, _ in calls]
            self.assertEqual(names[:2], ["azl-log-copy", "azl-log-copy"])
            self.assertLess(names.index("azl-log-owner"), names.index("azl-fixed-remove"))
            self.assertEqual(sorted(path.name for path in raw.iterdir()), ["serial0.log", "test.log"])
            self.assertTrue((reports / "storm-azl-unattended.junit.xml").exists())
            self.assertFalse(any(path.exists() for path in fixed))
            self.assertTrue(runtime.result["storm"]["isoGuest"]["cleaned"])
            self.assertEqual(runner.BATCHES["AZL-ISO"]["cohort"]["cosis"], ["regular"])

    def test_azl_iso_constants_match_candidate_templates(self):
        source = os.environ.get("STORM_SOURCE")
        if not source:
            self.skipTest("STORM_SOURCE not set")
        templates = Path(source) / runner.AZL_TEMPLATES
        vm = (templates / "azl-installer-vm-template.xml").read_text()
        network = (templates / "azl-installer-net-template.xml").read_text()
        validate = (templates / "validate-azl-installer-iso.yml").read_text()
        build = (templates / "azl-installer.yml").read_text()
        self.assertIn(f"<name>{runner.AZL_VM}</name>", vm)
        self.assertIn(f"<name>{runner.AZL_NETWORK}</name>", network)
        self.assertIn(f"address='{runner.AZL_SUBNET}1'", network)
        for path in (runner.AZL_ISO, runner.AZL_VOLUME, runner.AZL_SERIAL):
            self.assertIn(f'file="{path}"', vm)
        self.assertIn(f'default="{runner.AZL_TEST_LOG}"', (templates / "test-azl-installer-iso.py").read_text())
        self.assertIn(f"timeoutInMinutes: {runner.AZL_TEST_SECONDS // 60}", validate)
        self.assertIn(f"timeoutInMinutes: {runner.public_cohort.AZL_INSTALLER_BUILD_SECONDS // 60}", build)
        self.assertIn(f"--patch {runner.AZL_HOST_CONFIG}:/installer/trident-config.yaml.tmpl", build)
        self.assertIn("head -n 1", build)  # pipeline stages the first COSI clone (_0)

    def test_vm_cleanup_refuses_pool_outside_owned_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "storm-private").mkdir()
            runtime, module, calls = self.vm_cleanup_fixture(root, "/var/lib/libvirt/images")
            with patch.object(runner, "helpers", return_value=module), patch.object(
                runner, "VM_SERIAL", root / "absent.log"
            ), self.assertRaisesRegex(RuntimeError, "Unowned libvirt pool"):
                runner.vm_cleanup(runtime)
            self.assertNotIn("vm-pool-undefine", [name for name, _ in calls])
            self.assertFalse(runtime.result["storm"]["vmGuest"]["cleaned"])

    def test_batch_cleanup_uses_the_batch_namespace_order(self):
        state = {
            "batch": "encrypted-host-ci",
            "guest": {
                "armed": True,
                "scenario": "base_vm-host",
                "namespace": "trident-public-42-1-0",
                "before": {"domain": [], "pool": []},
            },
        }
        runtime = SimpleNamespace(result={"run": "42", "attempt": "1", "storm": state})
        with patch.object(runner, "helpers") as helpers, self.assertRaisesRegex(
            RuntimeError, "authority"
        ):
            runner.cleanup(runtime)
        helpers.assert_not_called()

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
                    "refusal-manifest.json",
                },
            )

    def test_refused_logs_are_listed_without_content_while_safe_reports_publish(self):
        for data, rule in (
            (b"-----BEGIN OPENSSH PRIVATE KEY-----", "key-signature"),
            (b"raw\0disk", "binary"),
            (b"\xff\xfe", "binary"),
        ):
            with self.subTest(rule=rule), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                reports, docker = root / "reports", root / "docker"
                reports.mkdir()
                docker.mkdir()
                (reports / "console.stdout").write_bytes(data)
                (reports / "summary.json").write_text('{"status":"FAIL"}')
                (docker / "safe.log").write_text("restore verified")
                result = runner.publish(reports, docker)
                published = reports / "published"
                self.assertEqual(result["status"], "FAIL")
                self.assertEqual(result["refused"], 1)
                self.assertEqual(
                    result["files"],
                    [
                        {
                            "path": "cohort/console.stdout",
                            "bytes": len(data),
                            "sha256": runner.hashlib.sha256(data).hexdigest(),
                            "rules": [rule],
                        }
                    ],
                )
                self.assertFalse((published / "cohort-console.stdout").exists())
                self.assertTrue((published / "cohort-summary.json").exists())
                self.assertEqual(
                    (published / "docker-safe.log").read_text(), "restore verified"
                )
                self.assertEqual(
                    json.loads((published / "refusal-manifest.json").read_text()),
                    result,
                )

    def test_refused_junit_or_summary_publishes_only_refusal_manifest(self):
        for name in ("z-junit.xml", "summary.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                reports, docker = root / "reports", root / "docker"
                reports.mkdir()
                docker.mkdir()
                (reports / "a-safe.log").write_text("safe but must not publish")
                (reports / name).write_bytes(b"raw\0critical")
                result = runner.publish(reports, docker)
                self.assertEqual(result["status"], "FAIL")
                self.assertTrue(result["critical"])
                self.assertEqual(result["files"][0]["path"], "cohort/" + name)
                self.assertEqual(
                    [path.name for path in (reports / "published").iterdir()],
                    ["refusal-manifest.json"],
                )

    def test_refused_stream_publishes_only_sanitized_text_with_exact_provenance(self):
        data = (
            b"\x1b[31mtrident ERROR\x1b[0m\0: failure\r\nlastError\tbad\xff\n"
            b"\x1b]0;title\x07\x1bPignored VT payload\x1b\\okay\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports, docker = root / "reports", root / "docker"
            reports.mkdir()
            docker.mkdir()
            (reports / "console.stdout").write_bytes(data)
            result = runner.publish(reports, docker)
            published = reports / "published"
            self.assertFalse((published / "cohort-console.stdout").exists())
            text = (published / "cohort-console.stdout.sanitized.txt").read_text()
            self.assertEqual(
                text, "trident ERROR: failure\nlastError\tbad\ufffd\nokay\n"
            )
            manifest = json.loads((published / "publication-manifest.json").read_text())
            entry = manifest["cohort-console.stdout.sanitized.txt"]
            self.assertEqual(entry["bytes"], len(data))
            self.assertEqual(entry["sha256"], runner.hashlib.sha256(data).hexdigest())
            self.assertEqual(
                entry["transforms"],
                [
                    "invalid-utf8-replaced-with-U+FFFD",
                    "ansi-vt-sequences-removed",
                    "c0-controls-except-LF-TAB-removed",
                ],
            )
            self.assertEqual(entry["sanitizedBytes"], len(text.encode("utf-8")))
            self.assertEqual(
                entry["publishedSha256"],
                runner.hashlib.sha256(text.encode("utf-8")).hexdigest(),
            )
            self.assertEqual(result["status"], "FAIL")
            self.assertEqual(result["refused"], 1)

    def test_full_stream_secret_scan_blocks_sanitized_publication_and_all_echoes(self):
        for secret in (
            b"-----BE\0GIN OPENSSH PRI\x1b[31mVATE KEY-----",
            b"-----BEGIN PGP PRIVATE KEY BLOCK-----",
            b"password='fixture-credential'",
            b"Authorization: Bearer fixture-credential",
            b"ghp_" + b"A" * 36,
            b"x" * runner.MAX_PROJECTED_TEXT + b"\nclient_secret=fixture-credential",
        ):
            with self.subTest(
                secretPrefix=secret[:12]
            ), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                reports, docker = root / "reports", root / "docker"
                reports.mkdir()
                docker.mkdir()
                path = reports / "cleanup-1-guest-scenario.stdout"
                path.write_bytes(b"trident ERROR useful detail\0\n" + secret)
                with redirect_stdout(io.StringIO()) as output:
                    result = runner.publish(reports, docker)
                self.assertEqual(output.getvalue(), "")
                published = reports / "published"
                self.assertFalse((published / ("cohort-" + path.name)).exists())
                self.assertFalse(
                    (published / ("cohort-" + path.name + ".sanitized.txt")).exists()
                )
                self.assertEqual(result["status"], "FAIL")
                self.assertTrue(
                    set(result["files"][0]["rules"])
                    & {"key-signature", "secret-signature"}
                )
                self.assertTrue(result["diagnostics"][0]["rules"])

    def test_diagnostics_scan_before_projection_and_cap_across_both_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports, docker = root / "reports", root / "docker"
            reports.mkdir()
            docker.mkdir()
            lines = [
                "\x1b[31mtrident ERROR failure\x1b[0m\0",
                "WARN trident warning",
                "lastError: fixture",
                "panic: fixture",
                "thread main panicked at fixture",
                "avc: fixture",
                "access denied",
            ] + ["trident WARN " + "x" * 5000] * 400
            for suffix in ("stderr", "stdout"):
                (reports / ("cleanup-1-guest-scenario." + suffix)).write_text(
                    "\n".join(lines)
                )
            original = runner.project_file
            with redirect_stdout(io.StringIO()) as output:

                def project(source, destination):
                    self.assertEqual(output.getvalue().count("STORM_DIAGNOSTIC "), 400)
                    return original(source, destination)

                with patch.object(runner, "project_file", side_effect=project):
                    result = runner.publish(reports, docker)
            emitted = output.getvalue().splitlines()
            self.assertEqual(len(emitted), 400)
            self.assertTrue(
                all("\x1b" not in line and "\0" not in line for line in emitted)
            )
            self.assertTrue(all(len(line) < 4300 for line in emitted))
            self.assertEqual(sum(r["matchedLines"] for r in result["diagnostics"]), 814)
            self.assertEqual(sum(r["emittedLines"] for r in result["diagnostics"]), 400)

    def test_ansi_obfuscated_key_in_valid_utf8_is_refused_without_raw_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports, docker = root / "reports", root / "docker"
            reports.mkdir()
            docker.mkdir()
            (reports / "console.stdout").write_bytes(
                b"-----BEGIN RSA PRI\x1b[0mVATE KEY-----"
            )
            result = runner.publish(reports, docker)
            self.assertIn("key-signature", result["files"][0]["rules"])
            self.assertEqual(
                set(path.name for path in (reports / "published").iterdir()),
                {"publication-manifest.json", "refusal-manifest.json"},
            )

    def test_serial_refusal_survives_private_cleanup_without_masking_case_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, _, _ = self.execute(root, fail="install-os", refused_serial=True)
            self.assertEqual(state["counts"]["failed"], 1)
            self.assertEqual(
                state["profiles"]["base_vm-host"]["serial"]["status"], "REFUSED"
            )
            self.assertNotIn("PRIVATE KEY", self.last_echo)
            docker = root / "docker"
            docker.mkdir()
            result = runner.publish(root / "reports", docker)
            self.assertEqual(result["refused"], 1)
            self.assertEqual(
                result["files"][0]["path"],
                "tooling/storm-private/base_vm-host/artifacts/install/serial.log",
            )
            self.assertEqual(result["files"][0]["rules"], ["key-signature"])

    def test_refused_log_cli_is_failure_after_publishing_safe_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports, docker = root / "reports", root / "docker"
            reports.mkdir()
            docker.mkdir()
            (reports / "unsafe.log").write_bytes(b"binary\0log")
            result = subprocess.run(
                [
                    sys.executable,
                    runner.__file__,
                    "--reports",
                    str(reports),
                    "--docker-reports",
                    str(docker),
                ],
                capture_output=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")
            self.assertTrue((reports / "published/refusal-manifest.json").exists())

    def test_case_echo_omits_raw_failure_text_and_invalid_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "junit.xml"
            profile = {
                "scenario": "base_vm-host",
                "cases": {"install-os": {"status": "UNKNOWN"}},
            }
            self.junit(path, profile, fail="install-os")
            value = ET.parse(path)
            value.getroot()[0].set("time", "1\n::warning::not-a-duration")
            value.getroot()[0].find("failure").set(
                "message", "-----BEGIN OPENSSH PRIVATE KEY-----"
            )
            value.write(path)
            runner.apply_junit(path, profile)
            with redirect_stdout(io.StringIO()) as output:
                runner.echo_results({"profiles": {"base_vm-host": profile}})
            self.assertEqual(
                output.getvalue(),
                "STORM_CASE scenario=base_vm-host case=install-os status=FAIL duration_seconds=UNKNOWN\n",
            )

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

# 1ES-qualified batches so far: encrypted-host-ci (partial), H-R, H-CI, H-V, S-R, C-R1, C-R2, C-V, H-U1 (partial), H-U2a, H-U2b, H-U3, C-U1, C-U2a, VM, VM-S.
