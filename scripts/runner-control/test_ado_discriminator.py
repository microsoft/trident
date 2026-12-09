import copy
from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import ado_discriminator as runner
import host_devices


class DiscriminatorTests(unittest.TestCase):
    def devices(self):
        return {
            "mounts": host_devices.mountinfo(
                "1 0 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
                "2 1 0:1 / /sys rw - sysfs sysfs rw\n"
            ),
            "loops": [],
        }

    def test_only_exact_added_kernel_pseudo_mounts_on_approved_pool_are_recorded(self):
        before = self.devices()
        after = copy.deepcopy(before)
        after["mounts"].update(
            host_devices.mountinfo(
                "3 2 0:3 / /sys/kernel/debug rw - debugfs debugfs rw\n"
                "4 3 0:4 / /sys/kernel/debug/tracing rw - tracefs tracefs rw\n"
            )
        )
        self.assertEqual(host_devices.compare(before, after)["status"], "FAIL")
        result = host_devices.compare(before, after, disposable_1es=True)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(len(result["recordedKernelPseudoFsAdded"]), 2)
        mutations = (
            lambda x: x["loops"].append(
                {"name": "/dev/loop1", "back-file": "/owned/a"}
            ),
            lambda x: x["mounts"].pop("1"),
            lambda x: x["mounts"]["1"].update(options="ro"),
            lambda x: x["mounts"]["4"].update(target="/mnt/storage/owned"),
            lambda x: x["mounts"]["4"].update(
                target="/sys/kernel/debug/tracing/subdir"
            ),
            lambda x: x["mounts"]["4"].update(root="/bind-root"),
            lambda x: x["mounts"]["4"].update(source="/dev/sdb"),
            lambda x: x["mounts"]["4"].update(fstype="ext4"),
            lambda x: x["mounts"]["4"].update(parent="999"),
        )
        for mutate in mutations:
            changed = copy.deepcopy(after)
            mutate(changed)
            with self.subTest(changed=changed):
                self.assertEqual(
                    host_devices.compare(before, changed, disposable_1es=True)[
                        "status"
                    ],
                    "FAIL",
                )

    def test_mount_order_does_not_hide_changes_and_duplicate_ids_reject(self):
        value = self.devices()
        reordered = copy.deepcopy(value)
        reordered["mounts"] = dict(reversed(list(value["mounts"].items())))
        self.assertEqual(host_devices.compare(value, reordered)["status"], "PASS")
        with self.assertRaises(ValueError):
            host_devices.mountinfo(
                "1 0 8:1 / / rw - ext4 /dev/sda rw\n"
                "1 0 8:1 / /other rw - ext4 /dev/sda rw\n"
            )

    def xml(self, failed=False):
        root = ET.Element("testsuites")
        suite = ET.SubElement(root, "testsuite", name="base_vm-host")
        for name in runner.EXPECTED:
            case = ET.SubElement(suite, "testcase", name=name)
            if name == "collect-container-logs":
                ET.SubElement(case, "skipped")
            elif failed and name == "install-os":
                ET.SubElement(case, "failure", message="original failure")
        return ET.tostring(root)

    def test_original_case_shape_and_artifact_bytes_are_required(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            path = root / "junit.xml"
            path.write_bytes(self.xml())
            self.assertEqual(runner.junit(path)["status"], "PASS")
            tree = ET.fromstring(self.xml())
            suite = tree.find("testsuite")
            suite.remove(suite.find("testcase"))
            path.write_bytes(ET.tostring(tree))
            self.assertEqual(runner.junit(path)["status"], "FAIL")
            path.write_bytes(b"frozen")
            pin = (6, runner.digest(path))
            runner.verify(path, pin)
            path.write_bytes(b"edited")
            with self.assertRaises(RuntimeError):
                runner.verify(path, pin)

    @unittest.skipUnless(os.name == "posix", "Linux ownership publication contract")
    def test_publication_projects_bounded_text_never_images_or_runtime_tree(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "summary.json").write_text(
                json.dumps(
                    {
                        "commands": {"scenario": {"log": "scenario.log"}},
                        "status": "FAIL",
                    }
                )
            )
            (root / "scenario.log").write_bytes(b"a" * 300000)
            (root / "trident-installer.iso").write_bytes(b"INTERNAL-ISO")
            (root / "guest.qcow2").write_bytes(b"INTERNAL-GUEST")
            (root / "private-token-file").write_bytes(b"NEVER-PUBLISH")
            (root / "storm").mkdir()
            (root / "storm" / "guest.qcow2").write_bytes(b"INTERNAL-DISK")
            (root / "storm-e2e.junit.xml").write_bytes(self.xml())
            runner.publish(root)
            output = root / "published"
            self.assertEqual(
                {p.name for p in output.iterdir()},
                {
                    "summary.json",
                    "scenario.log",
                    "storm-e2e.junit.xml",
                    "publication-manifest.json",
                },
            )
            self.assertLess((output / "scenario.log").stat().st_size, 263000)
            self.assertEqual(
                runner.junit(output / "storm-e2e.junit.xml")["status"], "PASS"
            )
            (output / "scenario.log").unlink()
            (output / "scenario.log").symlink_to(root / "private-token-file")
            # A second invocation cannot reuse a possibly externally modified projection.
            with self.assertRaises(FileExistsError):
                runner.publish(root)

    @unittest.skipUnless(
        os.name == "posix", "Real descriptor-bound Linux allocator fixture"
    )
    def test_complete_real_allocator_driver_report_and_always_cleanup_contract(self):
        for mode in (
            "normal",
            "scenario-failure",
            "cleanup-retry",
            "final-root-retry",
            "bad-input",
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                temporary = Path(name)
                data = temporary / "data"
                data.mkdir(mode=0o700)
                device = temporary / "device"
                device.touch()
                executable = temporary / "external-tool"
                executable.write_bytes(b"external executable fixture")
                reports = temporary / "trident-ado-parity-1-1"
                owned = data / "trident-source-tools-1-1"
                source = temporary / "source"
                helper = source / "scripts/cloud-agent/run-functional.py"
                helper.parent.mkdir(parents=True)
                actual_helper = (
                    Path(os.environ["PARITY_SOURCE"])
                    / "scripts/cloud-agent/run-functional.py"
                )
                helper.write_bytes(actual_helper.read_bytes())
                firmware = temporary / "firmware"
                firmware.mkdir()
                for filename in ("OVMF_CODE_4M.ms.fd", "OVMF_VARS_4M.ms.fd"):
                    (firmware / filename).write_bytes(b"firmware fixture")
                real_stat, real_lstat, real_fstat = Path.stat, Path.lstat, os.fstat
                real_read, real_rmdir = Path.read_text, Path.rmdir
                metadata = data.stat()
                fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    mount_id = runner.common.cleanup_mount_id(fd)
                finally:
                    os.close(fd)

                def changed(value, **fields):
                    return SimpleNamespace(
                        **{
                            key: fields.get(key, getattr(value, key))
                            for key in dir(value)
                            if key.startswith("st_")
                        }
                    )

                def path_stat(path, *args, **kwargs):
                    if path == Path("/dev/kvm"):
                        return changed(metadata, st_mode=stat.S_IFCHR | 0o660)
                    value = real_stat(path, *args, **kwargs)
                    if path == executable:
                        return changed(value, st_uid=0)
                    if path == data:
                        return changed(value, st_uid=0)
                    if path == Path("/"):
                        return changed(value, st_dev=metadata.st_dev + 1)
                    if path == device:
                        return changed(
                            value, st_mode=stat.S_IFBLK | 0o600, st_rdev=metadata.st_dev
                        )
                    return value

                def descriptor_stat(fd):
                    value = real_fstat(fd)
                    return (
                        changed(value, st_uid=0)
                        if (value.st_dev, value.st_ino)
                        == (metadata.st_dev, metadata.st_ino)
                        else value
                    )

                def read(path, *args, **kwargs):
                    if path == Path("/etc/os-release"):
                        return 'ID=ubuntu\nVERSION_ID="22.04"\n'
                    if path == Path("/proc/meminfo"):
                        return "MemAvailable: 20000000 kB\n"
                    return real_read(path, *args, **kwargs)

                filesystem = {
                    "target": str(data),
                    "source": str(device),
                    "fstype": "ext4",
                    "options": "rw",
                    "maj:min": f"{os.major(metadata.st_dev)}:{os.minor(metadata.st_dev)}",
                    "id": mount_id,
                }
                pins = copy.deepcopy(runner.PINS)
                contents = {}
                for artifact, files in pins.items():
                    for filename in files:
                        body = f"original:{filename}".encode()
                        contents[filename] = body
                        files[filename] = (
                            len(body),
                            runner.hashlib.sha256(body).hexdigest(),
                        )
                calls, cleanup_attempts, root_removals = [], [], []

                def rmdir(path):
                    if path == owned:
                        root_removals.append(path)
                        if mode == "final-root-retry" and len(root_removals) == 1:
                            raise PermissionError(
                                "fixture failed final empty-root removal"
                            )
                    return real_rmdir(path)

                class Process:
                    pid = 123456789

                    def __init__(self, argv, **kwargs):
                        calls.append(argv)
                        self.returncode = 0
                        output = ""
                        if argv[0] == "findmnt":
                            output = json.dumps({"filesystems": [filesystem]})
                        elif argv[0] == "losetup":
                            output = '{"loopdevices":[]}'
                        elif argv[:2] == ["id", "-un"]:
                            output = "fixture-user"
                        elif argv[:4] == ["sudo", "-n", "python3", "-c"]:
                            output = "26.2"
                        elif argv[:4] == ["sudo", "-n", "sh", "-c"]:
                            output = str(executable)
                        elif argv[:4] == ["sudo", "-n", "virt-fw-vars", "--help"]:
                            output = "--inplace --set-boot-uri --set-true"
                        elif "artifact" in argv and "download" in argv:
                            directory = Path(argv[argv.index("--path") + 1])
                            directory.mkdir(parents=True)
                            artifact = argv[argv.index("--artifact-name") + 1]
                            for filename in pins[artifact]:
                                body = contents[filename]
                                if mode == "bad-input" and filename == "storm-trident":
                                    body = b"changed"
                                (directory / filename).write_bytes(body)
                        elif (
                            Path(argv[0]).name == "storm-trident"
                            and "--help" not in argv
                        ):
                            (reports / "storm-e2e.junit.xml").write_bytes(
                                DiscriminatorTests().xml(mode == "scenario-failure")
                            )
                            if mode == "scenario-failure":
                                self.returncode = 2
                        elif Path(argv[0]).name == "virtdeploy":
                            cleanup_attempts.append(argv)
                            if mode == "cleanup-retry" and len(cleanup_attempts) == 1:
                                self.returncode = 3
                        elif argv[:3] == ["ip", "-j", "-4"]:
                            output = "[]"
                        kwargs["stdout"].write(output)

                    def wait(self, **kwargs):
                        return self.returncode

                class Response:
                    def __init__(self, request):
                        self.request = request

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                    def read(self, limit):
                        name = self.request.full_url.split("packageNameQuery=")[
                            1
                        ].split("&")[0]
                        return json.dumps(
                            {
                                "value": [
                                    {
                                        "name": name,
                                        "versions": [
                                            {
                                                "version": runner.FEED_VERSION,
                                                "id": "version-id",
                                            }
                                        ],
                                    }
                                ]
                            }
                        ).encode()

                opener = SimpleNamespace(
                    open=lambda request, **kwargs: Response(request)
                )
                env = {
                    "PATH": os.environ["PATH"],
                    "RUNNER_TEMP": str(temporary),
                    "GITHUB_RUN_ID": "1",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": "a" * 40,
                    "APPROVED_DISPOSABLE_1ES": "ado-parity-1279999",
                }
                with ExitStack() as stack:
                    stack.enter_context(patch.dict(os.environ, env))
                    stack.enter_context(patch.object(runner.common, "DATA_DISK", data))
                    stack.enter_context(patch.object(runner, "PINS", pins))
                    stack.enter_context(patch.object(runner, "FIRMWARE_ROOT", firmware))
                    stack.enter_context(patch.object(Path, "stat", path_stat))
                    stack.enter_context(
                        patch.object(
                            Path,
                            "lstat",
                            lambda p: (
                                changed(real_lstat(p), st_uid=0)
                                if p == data
                                else real_lstat(p)
                            ),
                        )
                    )
                    stack.enter_context(
                        patch.object(Path, "is_mount", lambda p: p == data)
                    )
                    stack.enter_context(patch.object(Path, "read_text", read))
                    stack.enter_context(patch.object(Path, "rmdir", rmdir))
                    stack.enter_context(patch.object(os, "fstat", descriptor_stat))
                    stack.enter_context(
                        patch.object(
                            runner.common,
                            "capture",
                            side_effect=lambda source, *args, **kwargs: (
                                runner.common.CANDIDATE
                                if args[1] == "rev-parse"
                                else ""
                            ),
                        )
                    )
                    stack.enter_context(
                        patch.object(runner.subprocess, "Popen", Process)
                    )
                    stack.enter_context(
                        patch.object(
                            runner.subprocess,
                            "check_output",
                            side_effect=lambda argv, **kwargs: (
                                "not-a-real-credential"
                                if argv[0] == "az"
                                else "fixture-cpu"
                            ),
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            runner.shutil, "which", return_value=str(executable)
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            runner.shutil,
                            "disk_usage",
                            return_value=SimpleNamespace(free=64 * 1024**3),
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            runner.urllib.request, "build_opener", return_value=opener
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            runner.host_metadata,
                            "image_reference",
                            return_value={
                                "status": "ok",
                                "immutable_version_available": True,
                                "image": {"id": "fixture/1.0.0"},
                            },
                        )
                    )
                    args = ["--source", str(source), "--reports", str(reports)]
                    if mode == "normal":
                        runner.main(args)
                    else:
                        with self.assertRaises((RuntimeError, OSError, SystemExit)):
                            runner.main(args)
                    initial = json.loads((reports / "summary.json").read_text())
                    if mode in ("cleanup-retry", "final-root-retry"):
                        self.assertTrue(owned.exists())
                        self.assertEqual(initial["cleanup"]["status"], "FAIL")
                        self.assertEqual(initial["scenarioStatus"], "PASS")
                        if mode == "final-root-retry":
                            self.assertEqual(list(owned.iterdir()), [])
                    elif mode != "bad-input":
                        self.assertTrue(initial["cleanup"]["afterStateVerified"])
                    if mode == "normal":
                        runner.main([*args, "--cleanup-only"])
                    else:
                        with self.assertRaises(SystemExit):
                            runner.main([*args, "--cleanup-only"])
                    result = json.loads((reports / "summary.json").read_text())
                    self.assertEqual(result["alwaysCleanup"]["status"], "PASS")
                    self.assertTrue(result["alwaysCleanup"]["afterStateVerified"])
                    self.assertFalse(owned.exists())
                    self.assertEqual(
                        result["status"],
                        (
                            "PASS"
                            if mode == "normal"
                            else "BLOCKED" if mode == "bad-input" else "FAIL"
                        ),
                    )
                    if mode != "bad-input":
                        scenario = result["commands"]["scenario"]["command"]
                        self.assertIn("--pipeline-run", scenario)
                        self.assertNotIn("--namespace", scenario)
                        self.assertNotIn("--storage-directory", scenario)
                        self.assertEqual(
                            result["junit"]["counts"].get("FAIL", 0),
                            1 if mode == "scenario-failure" else 0,
                        )
                    self.assertFalse(
                        any("unmount" in argv or "umount" in argv for argv in calls)
                    )
                    self.assertTrue(
                        "not-a-real-credential"
                        not in (reports / "summary.json").read_text(),
                        "A retained report contains the synthetic bearer token",
                    )


if __name__ == "__main__":
    unittest.main()
