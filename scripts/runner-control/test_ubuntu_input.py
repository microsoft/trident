import copy
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ubuntu_input as runner
import public_storm
import test_public_bases as staging_fixtures

MOUNTINFO = (
    "1 0 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
    "2 1 0:1 / /sys rw - sysfs sysfs rw\n"
)
PSEUDO_MOUNTINFO = (
    "3 2 0:3 / /sys/kernel/debug rw - debugfs debugfs rw\n"
    "4 3 0:4 / /sys/kernel/debug/tracing rw - tracefs tracefs rw\n"
)


class UbuntuInputTests(unittest.TestCase):
    def fixture(self):
        container = "a" * 64
        ledger = {
            "owner": "1-1-owned",
            "imageId": runner.MIC_AMD64_ID,
            "imageUser": "",
            "entrypoint": ["/usr/bin/imagecustomizer"],
            "vhdx": "/owned/input.vhdx",
            "kinds": {container: "convert"},
            "commands": {
                container: runner.conversion_arguments(
                    "/owned/input.vhdx", "1-1-owned"
                )[
                    runner.conversion_arguments("/owned/input.vhdx", "1-1-owned").index(
                        runner.MIC
                    )
                    + 1 :
                ]
            },
            "ids": [container],
        }
        value = {
            "Id": container,
            "Image": ledger["imageId"],
            "Config": {
                "Image": runner.MIC,
                "Labels": {runner.LABEL: ledger["owner"]},
                "Cmd": ledger["commands"][container],
                "User": "",
                "Entrypoint": ledger["entrypoint"],
            },
            "HostConfig": {
                "NetworkMode": "none",
                "PidMode": "",
                "IpcMode": "private",
                "Privileged": True,
                "ReadonlyRootfs": False,
            },
            "Mounts": [
                {
                    "Source": "/owned/input.vhdx",
                    "Destination": "/inputs/ubuntu_2404_amd64.vhdx",
                    "RW": False,
                    "Propagation": "rprivate",
                },
                {
                    "Source": "/dev",
                    "Destination": "/dev",
                    "RW": True,
                    "Propagation": "rprivate",
                },
            ],
            "State": {"Running": False, "ExitCode": 0},
        }
        return container, ledger, value

    def test_foreign_identity_privilege_and_mount_replacements_reject(self):
        container, ledger, value = self.fixture()
        runner.validate_container(value, ledger, container)
        mutations = (
            lambda x: x.update(Id="c" * 64),
            lambda x: x["Config"]["Labels"].update({runner.LABEL: "foreign"}),
            lambda x: x.update(Image="sha256:foreign"),
            lambda x: x["Config"].update(Cmd=["different"]),
            lambda x: x["Mounts"][0].update(RW=True),
            lambda x: x["Mounts"][0].update(Source="/"),
            lambda x: x["HostConfig"].update(NetworkMode="host"),
            lambda x: x["HostConfig"].update(Privileged=False),
        )
        for mutate in mutations:
            changed = copy.deepcopy(value)
            mutate(changed)
            with self.subTest(value=changed), self.assertRaises(RuntimeError):
                runner.validate_container(changed, ledger, container)

    def archive(self, members):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            for name, kind, body in members:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.size = len(body) if kind == tarfile.REGTYPE else 0
                info.linkname = "/outside"
                archive.addfile(
                    info, io.BytesIO(body) if kind == tarfile.REGTYPE else None
                )
        data.seek(0)
        return data

    def test_qemu_scope_rejects_uid_entrypoint_capability_and_mount_replacements(self):
        for kind in runner.QEMU_KINDS:
            container, ledger, value = self.fixture()
            ledger.update(
                qemuUser="1000:1000",
                qemuInput="/owned/input/image.qcow2",
                qemuOutput="/owned/output",
            )
            ledger["kinds"][container] = kind
            argv = runner.qemu_arguments(kind, ledger)
            ledger["commands"][container] = argv[argv.index(runner.MIC) + 1 :]
            value["Config"].update(
                User=ledger["qemuUser"],
                Entrypoint=[
                    "/usr/bin/sha256sum" if kind == "qemu-hash" else "/usr/bin/qemu-img"
                ],
                Cmd=ledger["commands"][container],
            )
            value["HostConfig"].update(
                ReadonlyRootfs=True,
                Privileged=False,
                CapDrop=["ALL"],
                SecurityOpt=["no-new-privileges"],
            )
            value["Mounts"] = [
                {
                    "Source": path,
                    "Destination": target,
                    "RW": writable,
                    "Propagation": "rprivate",
                }
                for path, target, writable in runner.qemu_mounts(kind, ledger)
            ]
            runner.validate_container(value, ledger, container)
            mutations = [
                lambda x: x["Config"].update(User="0:0"),
                lambda x: x["Config"].update(Entrypoint=ledger["entrypoint"]),
                lambda x: x["HostConfig"].update(Privileged=True),
                lambda x: x["HostConfig"].update(CapDrop=[]),
                lambda x: x["HostConfig"].update(CapAdd=["SYS_ADMIN"]),
                lambda x: x["HostConfig"].update(SecurityOpt=[]),
                lambda x: x["HostConfig"].update(Devices=[{"PathOnHost": "/dev/sda"}]),
                lambda x: x["HostConfig"].update(IpcMode="shareable"),
            ]
            if value["Mounts"]:
                mutations.append(lambda x: x["Mounts"][0].update(RW=True))
            for mutate in mutations:
                changed = copy.deepcopy(value)
                mutate(changed)
                with self.subTest(kind=kind, mutation=changed), self.assertRaises(
                    RuntimeError
                ):
                    runner.validate_container(changed, ledger, container)
        ledger["qemuUser"] = "0:0"
        with self.assertRaises(RuntimeError):
            runner.qemu_arguments("qemu-version", ledger)
        ledger.update(qemuUser="1000:1000", qemuInput="/owned/output/input.qcow2")
        with self.assertRaises(RuntimeError):
            runner.qemu_arguments("qemu-convert", ledger)

    def test_qemu_mount_identity_rejects_symlink_hardlink_foreign_uid_and_replacement(
        self,
    ):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            inputs = root / "input"
            inputs.mkdir(mode=0o700)
            path = inputs / "image"
            path.write_bytes(b"fixture")
            original = runner.owned_mount_identity(path, root, False)
            path.rename(inputs / "previous")
            path.write_bytes(b"replacement")
            self.assertNotEqual(
                original, runner.owned_mount_identity(path, root, False)
            )
            with patch.object(
                runner.os, "getuid", return_value=os.getuid() + 1
            ), self.assertRaises(RuntimeError):
                runner.owned_mount_identity(path, root, False)
            with self.assertRaises(RuntimeError):
                runner.owned_mount_identity(path, root, True)
            link = inputs / "link"
            link.symlink_to(path)
            with self.assertRaises(RuntimeError):
                runner.owned_mount_identity(link, root, False)
            hardlink = inputs / "hardlink"
            os.link(path, hardlink)
            with self.assertRaises(RuntimeError):
                runner.owned_mount_identity(path, root, False)

    def test_copy_only_one_exact_regular_cosi(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / runner.OUTPUT
            runner.copy_cosi(
                self.archive([(runner.OUTPUT, tarfile.REGTYPE, b"actual bytes")]), path
            )
            self.assertEqual(path.read_bytes(), b"actual bytes")
        for members in (
            [(runner.OUTPUT, tarfile.SYMTYPE, b"")],
            [("../outside", tarfile.REGTYPE, b"bad")],
            [
                (runner.OUTPUT, tarfile.REGTYPE, b"one"),
                ("extra", tarfile.REGTYPE, b"two"),
            ],
        ):
            with self.subTest(members=members), tempfile.TemporaryDirectory() as name:
                with self.assertRaises(RuntimeError):
                    runner.copy_cosi(self.archive(members), Path(name) / runner.OUTPUT)

    def test_copy_refuses_preexisting_symlink_without_touching_target(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            outside = root / "canary"
            outside.write_text("unchanged")
            (root / runner.OUTPUT).symlink_to(outside)
            with self.assertRaises(FileExistsError):
                runner.copy_cosi(
                    self.archive([(runner.OUTPUT, tarfile.REGTYPE, b"bad")]),
                    root / runner.OUTPUT,
                )
            self.assertEqual(outside.read_text(), "unchanged")

    def test_cosi_metadata_rejects_nonregular_inner_members(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "image"
            path.write_bytes(
                self.archive(
                    [("metadata.json", tarfile.REGTYPE, b'{"version":"1"}')]
                ).getvalue()
            )
            self.assertEqual(runner.cosi_metadata(path), {"version": "1"})
            path.write_bytes(
                self.archive([("metadata.json", tarfile.SYMTYPE, b"")]).getvalue()
            )
            with self.assertRaises(RuntimeError):
                runner.cosi_metadata(path)

    def test_missing_tools_is_blocked_nonzero_without_allocation_or_docker(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            reports = root / "trident-ubuntu-input-1-1"
            env = {
                "RUNNER_TEMP": str(root),
                "GITHUB_RUN_ID": "1",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": "a" * 40,
                "SOURCE_CANDIDATE": runner.common.CANDIDATE,
            }
            before = {"candidate": runner.common.CANDIDATE, "source": ""}
            with patch.dict(os.environ, env), patch(
                "sys.argv",
                [
                    "runner",
                    "--source",
                    str(Path(__file__).resolve().parents[2]),
                    "--reports",
                    str(reports),
                    "--execute-reviewed-image-preparation",
                ],
            ), patch.object(runner.replay, "state", return_value=before), patch.object(
                runner.shutil, "which", return_value=None
            ), patch.object(
                runner.common, "allocate_tooling"
            ) as allocate, patch.object(
                runner.common, "cleanup_tooling", return_value="absent"
            ), patch.object(
                runner.subprocess, "run"
            ) as process:
                with self.assertRaises(SystemExit) as error:
                    runner.main()
            self.assertEqual(error.exception.code, 2)
            allocate.assert_not_called()
            process.assert_not_called()
            self.assertEqual(
                json.loads((reports / "summary.json").read_text())["status"], "BLOCKED"
            )

    def test_aggregate_preflight_uses_private_allowlist_without_early_exit(
        self,
    ):
        calls = []
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            owned = root / "owned"
            reports = root / "trident-ubuntu-input-1-1"
            tool = root / "fixture-tool"
            tool.write_text("not executed")
            source = Path(__file__).resolve().parents[2]

            def allocate(reports, env, setup):
                self.assertNotIn("GH_TOKEN", env)
                self.assertNotIn("BASH_ENV", env)
                owned.mkdir(mode=0o700)
                return True

            def process(argv, **kwargs):
                calls.append(argv)
                env = kwargs["env"]
                self.assertEqual(env["HOME"], str(reports / "native-preflight"))
                self.assertEqual(env["TMPDIR"], str(reports / "native-preflight"))
                self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")
                self.assertNotIn("GH_TOKEN", env)
                self.assertNotIn("BASH_ENV", env)
                if argv == ["cat", "/proc/self/mountinfo"]:
                    kwargs["stdout"].write(MOUNTINFO)
                    return SimpleNamespace(returncode=0)
                if argv[:3] == ["docker", "context", "inspect"]:
                    output = [
                        {
                            "Endpoints": {
                                "docker": {"Host": "unix:///var/run/docker.sock"}
                            }
                        }
                    ]
                elif argv[:2] == ["docker", "info"]:
                    output = {
                        "DockerRootDir": str(root),
                        "OSType": "linux",
                        "Architecture": "arm64",
                    }
                elif argv[:2] == ["docker", "version"] or argv[0] in (
                    "losetup",
                    "findmnt",
                ):
                    output = {}
                elif argv[-1] == "--version":
                    output = ""
                else:
                    self.fail(f"Unexpected operation before prerequisite block: {argv}")
                kwargs["stdout"].write(json.dumps(output))
                return SimpleNamespace(returncode=0)

            env = {
                "RUNNER_TEMP": str(root),
                "GITHUB_RUN_ID": "1",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": "a" * 40,
                "GH_TOKEN": "fixture-value",
                "BASH_ENV": "fixture-value",
            }
            before = {"candidate": runner.common.CANDIDATE, "source": ""}
            with patch.dict(os.environ, env), patch(
                "sys.argv",
                [
                    "runner",
                    "--source",
                    str(source),
                    "--reports",
                    str(reports),
                    "--execute-reviewed-image-preparation",
                ],
            ), patch.object(runner.replay, "state", return_value=before), patch.object(
                runner.shutil, "which", return_value=str(tool)
            ), patch.object(
                runner.common, "allocate_tooling", side_effect=allocate
            ) as allocation, patch.object(
                runner.common, "tooling_root", return_value=owned
            ), patch.object(
                runner.common, "cleanup_tooling", return_value="fixture absent"
            ), patch.object(
                runner.subprocess, "run", side_effect=process
            ):
                with self.assertRaises(SystemExit) as error:
                    runner.main()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(len(calls), 12)
            allocation.assert_not_called()
            result = json.loads((reports / "summary.json").read_text())
            self.assertEqual(result["status"], "BLOCKED")
            self.assertIn("not Linux amd64", result["reason"])

    def test_pinned_cli_preflight_precedes_download_and_rejects_missing_flag(self):
        complete = "baremetal-image --log-level --build-dir --image-file --output-image-format --output-image-file"
        real_allocate = runner.common.allocate_tooling
        for help_text in (
            complete,
            complete.replace("--output-image-file", ""),
            "qemu-failure",
            "real-allocation-contract",
        ):
            with self.subTest(help=help_text), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                owned = root / "owned"
                reports = root / "trident-ubuntu-input-1-1"
                tool = root / "fixture-tool"
                tool.write_text("not executed")
                container, fixture_ledger, value = self.fixture()
                calls, removed, created = [], [], []

                def allocate(*args):
                    if help_text == "real-allocation-contract":
                        data = root / "data"
                        data.mkdir(mode=0o700)
                        with patch.object(
                            runner.common, "DATA_DISK", data
                        ), patch.object(
                            Path, "is_mount", return_value=True
                        ), patch.object(
                            runner.common,
                            "run",
                            return_value={
                                "status": "BLOCKED",
                                "error": "explicit fixture mount-probe failure",
                            },
                        ):
                            return real_allocate(*args)
                    owned.mkdir(mode=0o700)
                    return True

                def process(argv, **kwargs):
                    calls.append(argv)
                    output = ""
                    if argv[:3] == ["docker", "context", "inspect"]:
                        output = json.dumps(
                            [
                                {
                                    "Endpoints": {
                                        "docker": {
                                            "Host": "unix:///var/run/docker.sock"
                                        }
                                    }
                                }
                            ]
                        )
                    elif argv[:2] == ["docker", "info"]:
                        output = json.dumps(
                            {
                                "DockerRootDir": str(root),
                                "OSType": "linux",
                                "Architecture": "amd64",
                            }
                        )
                    elif argv[:3] == ["docker", "image", "inspect"]:
                        output = json.dumps(
                            [
                                {
                                    "RepoDigests": [runner.MIC],
                                    "Architecture": "amd64",
                                    "Os": "linux",
                                    "Id": runner.MIC_AMD64_ID,
                                    "Config": {
                                        "User": "",
                                        "Entrypoint": fixture_ledger["entrypoint"],
                                    },
                                }
                            ]
                        )
                    elif argv[:2] == ["docker", "create"]:
                        created.append(f"{len(created) + 1:064x}")
                        output = created[-1]
                    elif argv[:2] == ["docker", "inspect"]:
                        ledger = json.loads((reports / "containers.json").read_text())
                        current = copy.deepcopy(value)
                        selected = argv[-1]
                        kind = ledger["kinds"][selected]
                        is_qemu = kind in runner.QEMU_KINDS
                        current["Id"] = selected
                        current["Image"] = runner.MIC_AMD64_ID
                        current["Config"]["Labels"][runner.LABEL] = ledger["owner"]
                        current["Config"]["Cmd"] = ledger["commands"][selected]
                        current["Config"]["User"] = (
                            ledger["qemuUser"] if is_qemu else ""
                        )
                        if is_qemu:
                            current["Config"]["Entrypoint"] = [
                                (
                                    "/usr/bin/sha256sum"
                                    if kind == "qemu-hash"
                                    else "/usr/bin/qemu-img"
                                )
                            ]
                        current["HostConfig"].update(
                            ReadonlyRootfs=True, Privileged=False
                        )
                        if is_qemu:
                            current["HostConfig"].update(
                                CapDrop=["ALL"], SecurityOpt=["no-new-privileges"]
                            )
                        current["Mounts"] = []
                        output = json.dumps([current])
                    elif argv[:2] == ["docker", "start"]:
                        ledger = json.loads((reports / "containers.json").read_text())
                        kind = ledger["kinds"][argv[-1]]
                        if kind == "qemu-version" and help_text == "qemu-failure":
                            kwargs["stdout"].write("explicit fixture nonzero")
                            return SimpleNamespace(returncode=1)
                        output = {
                            "help": help_text,
                            "qemu-version": "qemu-img version 10.1.0\n",
                            "qemu-help": "Supported formats: qcow2 vhdx\n",
                            "qemu-hash": f"{runner.QEMU_SHA256}  /usr/bin/qemu-img\n",
                        }[kind]
                    elif argv[:3] == ["docker", "ps", "-a"]:
                        output = "\n".join(x for x in created if x not in removed)
                    elif argv[:2] == ["docker", "rm"]:
                        removed.append(argv[-1])
                    elif argv[:2] == ["docker", "version"]:
                        output = "{}"
                    elif argv[0] == "losetup":
                        output = '{"loopdevices":[]}'
                    elif argv == ["cat", "/proc/self/mountinfo"]:
                        output = MOUNTINFO
                    elif argv[0] == "gpg" and "--verify" in argv:
                        output = f"[GNUPG:] VALIDSIG {runner.SIGNER} fixture"
                    elif argv[-1] == "--version":
                        output = ""
                    elif argv[0] not in ("bash", "gpg") and argv[:3] not in (
                        ["docker", "image", "ls"],
                        ["docker", "pull", "--platform"],
                    ):
                        self.fail(f"Unexpected prerequisite operation: {argv}")
                    kwargs["stdout"].write(output)
                    return SimpleNamespace(returncode=0)

                def download(path):
                    self.assertEqual(len(created), 4)
                    self.assertIn(["docker", "start", "-a", created[-1]], calls)
                    raise RuntimeError("fixture stops before image download")

                env = {
                    "RUNNER_TEMP": str(root),
                    "GITHUB_RUN_ID": "1",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": "a" * 40,
                }
                before = {"candidate": runner.common.CANDIDATE, "source": ""}
                with patch.dict(os.environ, env), patch(
                    "sys.argv",
                    [
                        "runner",
                        "--source",
                        str(Path(__file__).resolve().parents[2]),
                        "--reports",
                        str(reports),
                        "--execute-reviewed-image-preparation",
                    ],
                ), patch.object(
                    runner.replay, "state", return_value=before
                ), patch.object(
                    runner.shutil, "which", return_value=str(tool)
                ), patch.object(
                    runner.shutil,
                    "disk_usage",
                    return_value=SimpleNamespace(free=runner.MIN_DOCKER_FREE + 1),
                ), patch.object(
                    runner.common, "allocate_tooling", side_effect=allocate
                ), patch.object(
                    runner.common, "tooling_root", return_value=owned
                ), patch.object(
                    runner.common, "cleanup_tooling", return_value="fixture absent"
                ), patch.object(
                    runner.subprocess, "run", side_effect=process
                ), patch.object(
                    runner, "download_image", side_effect=download
                ) as image_download, patch.object(
                    runner.os, "getuid", return_value=1000
                ):
                    with self.assertRaises((RuntimeError, SystemExit)):
                        runner.main()
                result = json.loads((reports / "summary.json").read_text())
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(removed, list(reversed(created)))
                if help_text == complete:
                    image_download.assert_called_once()
                    self.assertEqual(result["nativePreflight"], "PASS")
                else:
                    image_download.assert_not_called()
                    self.assertNotIn("nativePreflight", result)
                if help_text == "real-allocation-contract":
                    self.assertEqual(
                        result["allocation"]["setup"]["dataMount"]["status"], "BLOCKED"
                    )
                    self.assertNotIn("error", result)
                    self.assertEqual(created, [])

    def test_interrupted_container_receipt_recovers_only_exact_owned_id(self):
        self.recover_receipt(False)

    def test_interrupted_qemu_receipt_recovers_nonroot_identity_before_cleanup(self):
        self.recover_receipt(True)

    def recover_receipt(self, qemu):
        container, ledger, value = self.fixture()
        kind = "qemu-version" if qemu else "convert"
        if qemu:
            ledger["qemuUser"] = "1000:1000"
            value["Config"].update(
                User="1000:1000", Entrypoint=["/usr/bin/qemu-img"], Cmd=["--version"]
            )
            value["HostConfig"].update(
                ReadonlyRootfs=True,
                Privileged=False,
                CapDrop=["ALL"],
                SecurityOpt=["no-new-privileges"],
            )
            value["Mounts"] = []
        ledger["ids"] = []
        ledger["pending"] = {
            "kind": kind,
            "argv": (
                runner.qemu_arguments(kind, ledger)
                if qemu
                else runner.conversion_arguments(ledger["vhdx"], ledger["owner"])
            ),
            "mountIdentities": {},
        }
        ledger["commands"] = {}
        ledger["kinds"] = {}
        commands = []

        def process(argv, **kwargs):
            commands.append(argv)
            output = ""
            if argv[:3] == ["docker", "ps", "-a"]:
                output = container + "\n"
            elif argv[:2] == ["docker", "inspect"]:
                output = json.dumps([value])
            elif argv[0] == "losetup":
                output = '{"loopdevices":[]}'
            elif argv == ["cat", "/proc/self/mountinfo"]:
                output = MOUNTINFO
            kwargs["stdout"].write(output)
            return SimpleNamespace(returncode=0)

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            reports = root / "trident-ubuntu-input-1-1"
            reports.mkdir()
            before = {"candidate": runner.common.CANDIDATE, "source": ""}
            result = {
                "run": "1",
                "attempt": "1",
                "control": "a" * 40,
                "candidate": runner.common.CANDIDATE,
                "before": before,
                "beforeDevices": {
                    "loops": [],
                    "mounts": runner.devices.mountinfo(MOUNTINFO),
                },
                "status": "FAIL",
            }
            (reports / "summary.json").write_text(json.dumps(result))
            (reports / "containers.json").write_text(json.dumps(ledger))
            env = {
                "RUNNER_TEMP": str(root),
                "GITHUB_RUN_ID": "1",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": "a" * 40,
                "SOURCE_CANDIDATE": runner.common.CANDIDATE,
            }
            with patch.dict(os.environ, env), patch(
                "sys.argv",
                [
                    "runner",
                    "--source",
                    str(root),
                    "--reports",
                    str(reports),
                    "--execute-reviewed-image-preparation",
                    "--cleanup-only",
                ],
            ), patch.object(runner.replay, "state", return_value=before), patch.object(
                runner.subprocess, "run", side_effect=process
            ), patch.object(
                runner.common, "cleanup_tooling", return_value="absent"
            ):
                runner.main()
            saved = json.loads((reports / "summary.json").read_text())
            self.assertEqual(saved["status"], "FAIL")
            self.assertTrue(saved["alwaysCleanupAfterStateVerified"])
            self.assertEqual(
                [x for x in commands if x[:2] == ["docker", "rm"]],
                [["docker", "rm", container]],
            )

    def test_complete_driver_uses_real_common_allocation_isolation_and_cleanup(self):
        # Only the mounted-device metadata and external tools are synthetic.
        # Real private files, allocator, contexts, serialization and traversal run.
        for mode in (
            "normal",
            "conversion-failure",
            "approved-pseudo-fs",
            "strict-pseudo-fs",
            "loop-delta",
            "owned-mount-delta",
            "stock-cohort",
            "stock-storm",
            "stock-storm-failure",
            "stock-storm-cleanup-failure",
            "stock-build-failure",
            "stock-image-failure",
            "stock-policy-failure",
            "stock-device-failure",
            "stock-low-space",
            "stock-wrong-docker-root",
        ):
            stock = mode.startswith("stock-")
            storm = mode.startswith("stock-storm")
            conversion_failure = mode == "conversion-failure"
            device_failure = mode in (
                "strict-pseudo-fs",
                "loop-delta",
                "owned-mount-delta",
            )
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                temporary = Path(name)
                data = temporary / "data"
                data.mkdir(mode=0o700)
                device = temporary / "fixture-block-device"
                device.touch()
                executable = temporary / "external-tool-fixture"
                executable.write_bytes(b"fixture external executable")
                reports = temporary / (
                    "trident-public-cohort-1-1" if stock else "trident-ubuntu-input-1-1"
                )
                staging_root = temporary / "staging-fixture"
                staging_root.mkdir()
                _, _, _, stage_command, stage_patches = (
                    staging_fixtures.PublicBasesTests().fixtures(staging_root)
                )
                owned = data / "trident-source-tools-1-1"
                real_stat, real_lstat, real_fstat = Path.stat, Path.lstat, os.fstat
                metadata = data.stat()
                descriptor = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    mount_id = runner.common.cleanup_mount_id(descriptor)
                finally:
                    os.close(descriptor)

                def changed(value, **fields):
                    return SimpleNamespace(
                        **{
                            key: fields.get(key, getattr(value, key))
                            for key in dir(value)
                            if key.startswith("st_")
                        }
                    )

                def path_stat(path, *args, **kwargs):
                    value = real_stat(path, *args, **kwargs)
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
                    if (value.st_dev, value.st_ino) == (
                        metadata.st_dev,
                        metadata.st_ino,
                    ):
                        return changed(value, st_uid=0)
                    return value

                def path_lstat(path):
                    value = real_lstat(path)
                    return changed(value, st_uid=0) if path == data else value

                filesystem = {
                    "target": str(data),
                    "source": str(device),
                    "fstype": "ext4",
                    "options": "rw",
                    "maj:min": f"{os.major(metadata.st_dev)}:{os.minor(metadata.st_dev)}",
                    "id": mount_id,
                }
                created, removed, calls = [], [], []
                conversion_started = False
                container, fixture_ledger, fixture_value = self.fixture()
                cosi = self.archive(
                    [("metadata.json", tarfile.REGTYPE, b'{"version":"1"}')]
                ).getvalue()
                copied = self.archive(
                    [(runner.OUTPUT, tarfile.REGTYPE, cosi)]
                ).getvalue()
                image_ids = {
                    "core": "sha256:" + "1" * 64,
                    "builder": "sha256:" + "2" * 64,
                    "packager": "sha256:" + "3" * 64,
                }

                def copy_stream(argv):
                    if not stock:
                        return copied
                    inside = argv[-2].split(":", 1)[1]
                    filename = Path(inside).name
                    if filename == "trident-rpms.tar.gz":
                        buffer = io.BytesIO()
                        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                            member = tarfile.TarInfo(
                                "./RPMS/x86_64/trident-service.rpm"
                            )
                            member.size = 3
                            archive.addfile(member, io.BytesIO(b"rpm"))
                        payload = buffer.getvalue()
                    elif filename.endswith(".iso"):
                        payload = b"\0" * 0x8001 + b"CD001"
                    else:
                        release = f"dev.1.v{runner.common.CANDIDATE[:12]}.azl3"
                        payload = self.archive(
                            [
                                (
                                    "metadata.json",
                                    tarfile.REGTYPE,
                                    json.dumps(
                                        {
                                            "images": [{"fsUuid": filename}],
                                            "osRelease": {"ID": "azurelinux"},
                                            "osPackages": [
                                                {
                                                    "name": "trident-service",
                                                    "version": "2.1.0",
                                                    "release": release,
                                                }
                                            ],
                                        }
                                    ).encode(),
                                )
                            ]
                        ).getvalue()
                    return self.archive(
                        [(filename, tarfile.REGTYPE, payload)]
                    ).getvalue()

                def process(argv, **kwargs):
                    nonlocal conversion_started
                    calls.append(argv)
                    if argv[0] == "git":
                        if argv[1] == "clone":
                            checkout = Path(argv[-1])
                            checkout.mkdir()
                            for recipe in ("trident-installer", "trident-testimage"):
                                source = (
                                    Path(__file__).resolve().parents[2]
                                    / "tests/images"
                                    / recipe
                                )
                                shutil.copytree(
                                    source, checkout / "tests/images" / recipe
                                )
                        text = runner.common.CANDIDATE if "rev-parse" in argv else ""
                        if hasattr(kwargs.get("stdout"), "write"):
                            kwargs["stdout"].write(text)
                        return SimpleNamespace(returncode=0, stdout=text)
                    output = ""
                    if argv[:3] == ["docker", "context", "inspect"]:
                        output = json.dumps(
                            [
                                {
                                    "Endpoints": {
                                        "docker": {
                                            "Host": "unix:///var/run/docker.sock"
                                        }
                                    }
                                }
                            ]
                        )
                    elif argv[:2] == ["docker", "info"]:
                        output = json.dumps(
                            {
                                "DockerRootDir": str(
                                    Path("/var/lib/docker")
                                    if mode == "stock-wrong-docker-root"
                                    else (
                                        data / "trident-docker-data-1-1" / "data"
                                        if stock
                                        else temporary
                                    )
                                ),
                                "OSType": "linux",
                                "Architecture": "amd64",
                            }
                        )
                    elif argv[:2] == ["docker", "version"]:
                        output = "{}"
                    elif argv[0] == "losetup":
                        output = json.dumps(
                            {
                                "loopdevices": (
                                    [{"name": "/dev/loop9", "back-file": "/owned/a"}]
                                    if conversion_started
                                    and mode in ("loop-delta", "stock-device-failure")
                                    else []
                                )
                            }
                        )
                    elif argv == ["cat", "/proc/self/mountinfo"]:
                        output = MOUNTINFO
                        if conversion_started:
                            if mode in ("approved-pseudo-fs", "strict-pseudo-fs"):
                                output += PSEUDO_MOUNTINFO
                            elif mode == "owned-mount-delta":
                                output += (
                                    "3 1 8:2 / /mnt/storage/owned rw "
                                    "- ext4 /dev/sdb rw\n"
                                )
                    elif argv[:3] == ["docker", "image", "inspect"]:
                        if stock and argv[-1] != runner.MIC:
                            reference = argv[-1]
                            key = (
                                "core"
                                if reference == runner.public_cohort.CORE + ":3.0"
                                else (
                                    "packager"
                                    if "packager:" in reference
                                    else "builder"
                                )
                            )
                            output = json.dumps(
                                [
                                    {
                                        "RepoDigests": [
                                            runner.public_cohort.CORE
                                            + "@sha256:"
                                            + "4" * 64
                                        ],
                                        "Architecture": "amd64",
                                        "Os": "linux",
                                        "Id": image_ids[key],
                                        "RootFS": {
                                            "Layers": ["base"]
                                            + ([] if key == "core" else ["builder"])
                                            + (["package"] if key == "packager" else [])
                                        },
                                        "Config": {
                                            "Labels": {
                                                "io.trident.source-revision": runner.common.CANDIDATE
                                            }
                                        },
                                    }
                                ]
                            )
                            kwargs["stdout"].write(output)
                            return SimpleNamespace(returncode=0)
                        output = json.dumps(
                            [
                                {
                                    "RepoDigests": [runner.MIC],
                                    "Architecture": "amd64",
                                    "Os": "linux",
                                    "Id": runner.MIC_AMD64_ID,
                                    "Config": {
                                        "User": "",
                                        "Entrypoint": fixture_ledger["entrypoint"],
                                    },
                                }
                            ]
                        )
                    elif argv[:2] == ["docker", "create"]:
                        created.append(f"{len(created) + 1:064x}")
                        output = created[-1]
                    elif argv[:2] == ["docker", "inspect"]:
                        ledger = json.loads((reports / "containers.json").read_text())
                        selected = argv[-1]
                        kind = ledger["kinds"][selected]
                        if stock:
                            expected = ledger["publicExpected"][kind]
                            value = copy.deepcopy(fixture_value)
                            value.update(Id=selected, Image=expected["imageId"])
                            value["Config"].update(
                                Image=expected["image"],
                                User=expected["user"],
                                Entrypoint=expected["entrypoint"],
                                Cmd=ledger["commands"][selected],
                                Labels={runner.LABEL: ledger["owner"]},
                                Env=[
                                    f"{k}={v}"
                                    for k, v in expected.get("environment", {}).items()
                                ],
                                WorkingDir=expected.get("workdir", ""),
                            )
                            value["HostConfig"].update(
                                NetworkMode=expected["network"],
                                ReadonlyRootfs=expected["readonly"],
                                Privileged=expected["privileged"],
                                CapDrop=[] if expected["privileged"] else ["ALL"],
                                SecurityOpt=(
                                    []
                                    if expected["privileged"]
                                    else ["no-new-privileges"]
                                ),
                            )
                            value["Mounts"] = [
                                {
                                    "Source": path,
                                    "Destination": target,
                                    "RW": writable,
                                    "Propagation": "rprivate",
                                }
                                for path, target, writable in expected["mounts"]
                            ]
                            value["State"]["ExitCode"] = (
                                7
                                if conversion_started
                                and mode == "stock-image-failure"
                                and kind == "public-image-0"
                                else 0
                            )
                            kwargs["stdout"].write(json.dumps([value]))
                            return SimpleNamespace(returncode=0)
                        qemu = kind in runner.QEMU_KINDS
                        value = copy.deepcopy(fixture_value)
                        value.update(Id=selected, Image=runner.MIC_AMD64_ID)
                        value["Config"].update(
                            User=ledger["qemuUser"] if qemu else "",
                            Entrypoint=(
                                [
                                    (
                                        "/usr/bin/sha256sum"
                                        if kind == "qemu-hash"
                                        else "/usr/bin/qemu-img"
                                    )
                                ]
                                if qemu
                                else fixture_ledger["entrypoint"]
                            ),
                            Cmd=ledger["commands"][selected],
                            Labels={runner.LABEL: ledger["owner"]},
                        )
                        value["HostConfig"].update(
                            ReadonlyRootfs=kind != "convert",
                            Privileged=kind == "convert",
                        )
                        if qemu:
                            value["HostConfig"].update(
                                CapDrop=["ALL"], SecurityOpt=["no-new-privileges"]
                            )
                            value["Mounts"] = [
                                {
                                    "Source": path,
                                    "Destination": target,
                                    "RW": writable,
                                    "Propagation": "rprivate",
                                }
                                for path, target, writable in runner.qemu_mounts(
                                    kind, ledger
                                )
                            ]
                        elif kind == "help":
                            value["Mounts"] = []
                        else:
                            value["Mounts"][0]["Source"] = ledger["vhdx"]
                            value["State"]["ExitCode"] = 7 if conversion_failure else 0
                        output = json.dumps([value])
                    elif argv[:2] == ["docker", "start"]:
                        ledger = json.loads((reports / "containers.json").read_text())
                        kind = ledger["kinds"][argv[-1]]
                        if stock:
                            if kind.startswith("public-image-"):
                                conversion_started = True
                            if kind == "public-image-0":
                                kwargs["stderr"].write(
                                    "Installing/Updating: selinux-policy-2.20240226-14.azl3.noarch\n"
                                    "Installing/Updating: selinux-policy-devel-2.20240226-14.azl3.noarch\n"
                                )
                                if mode == "stock-policy-failure":
                                    kwargs["stderr"].write(
                                        "/usr/sbin/semodule: Failed!\n"
                                    )
                            if kind == "public-cargo-build":
                                destination = (
                                    owned / "work/candidate/target/azl3/release"
                                )
                                destination.mkdir(parents=True)
                                for binary in (
                                    "trident",
                                    "trident-acl-agent",
                                    "trident-installer",
                                ):
                                    (destination / binary).write_bytes(
                                        b"\x7fELF\x02" + b"\0" * 13 + b"\x3e\0"
                                    )
                        if kind == "convert":
                            conversion_started = True
                        if kind == "qemu-convert":
                            Path(ledger["vhdx"]).write_bytes(b"fixture VHDX")
                        output = {
                            "help": "baremetal-image --log-level --build-dir --image-file --output-image-format --output-image-file",
                            "qemu-version": "qemu-img version 10.1.0\n",
                            "qemu-help": "Supported formats: qcow2 vhdx\n",
                            "qemu-hash": f"{runner.QEMU_SHA256}  /usr/bin/qemu-img\n",
                            "qemu-source-info": json.dumps(
                                {"format": "qcow2", "virtual-size": 3758096384}
                            ),
                            "qemu-output-info": json.dumps(
                                {"format": "vhdx", "virtual-size": 3758096384}
                            ),
                        }.get(kind, "")
                    elif argv[:3] == ["docker", "ps", "-a"]:
                        output = "\n".join(x for x in created if x not in removed)
                    elif argv[:2] == ["docker", "rm"]:
                        removed.append(argv[-1])
                    elif argv[0] == "gpg" and "--verify" in argv:
                        output = f"[GNUPG:] VALIDSIG {runner.SIGNER} fixture"
                    elif stock and Path(argv[0]).name == "oras":
                        stage_name = (
                            "oras-version"
                            if argv[1] == "version"
                            else (
                                "oras-baremetal"
                                if "/baremetal@" in argv[2]
                                else "oras-minimal-os"
                            )
                        )
                        stage_command(stage_name, argv)
                    elif stock and argv[0] == "make" and "--version" not in argv:
                        config = owned / "work/candidate/.cargo/config"
                        config.parent.mkdir()
                        config.write_text("# existing public configuration\n")
                    elif stock and argv[0] == "python3":
                        output = "2.1.0\n"
                    elif stock and argv[:2] == ["docker", "build"]:
                        if (
                            argv[argv.index("-f") + 1]
                            == "packaging/docker/Dockerfile.azl"
                        ):
                            for binary in (
                                "trident",
                                "trident-acl-agent",
                                "trident-installer",
                            ):
                                packaged = Path(kwargs["cwd"]) / "bin" / binary
                                self.assertEqual(
                                    stat.S_IMODE(packaged.stat().st_mode), 0o755
                                )
                        if mode == "stock-build-failure":
                            return SimpleNamespace(returncode=7)
                    elif stock and argv[:2] == ["docker", "cp"]:
                        pass
                    elif stock and argv[:2] == ["docker", "pull"]:
                        pass
                    elif (
                        argv[-1] == "--version"
                        or argv[0] == "gpg"
                        or argv[:3]
                        in (["docker", "image", "ls"], ["docker", "pull", "--platform"])
                    ):
                        pass
                    else:
                        self.fail(f"Unexpected external operation: {argv}")
                    kwargs["stdout"].write(output)
                    return SimpleNamespace(returncode=0)

                class ExternalProcess:
                    returncode = 0

                    def __init__(self, argv, **kwargs):
                        if argv[0] == "findmnt" and "--mountpoint" in argv:
                            kwargs["stdout"].write(
                                json.dumps({"filesystems": [filesystem]})
                            )
                        elif argv[:2] == ["docker", "cp"]:
                            self.stdout = io.BytesIO(copy_stream(argv))
                        else:
                            raise AssertionError(f"Unexpected external Popen:{argv}")

                    def wait(self, timeout=None):
                        return self.returncode

                    def poll(self):
                        return self.returncode

                    def kill(self):
                        raise AssertionError("Fixture process must not need killing")

                def download(path):
                    path.write_bytes(b"fixture QCOW")
                    return {"bytes": runner.IMAGE_BYTES, "sha256": runner.IMAGE_SHA256}

                env = {
                    "RUNNER_TEMP": str(temporary),
                    "GITHUB_RUN_ID": "1",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": "a" * 40,
                }
                argv = [
                    "runner",
                    "--source",
                    str(Path(__file__).resolve().parents[2]),
                    "--reports",
                    str(reports),
                    "--execute-reviewed-image-preparation",
                ]
                if mode != "strict-pseudo-fs":
                    argv.append("--disposable-1es")
                if stock:
                    argv.append("--build-stock-cohort")
                if storm:
                    argv.append("--run-stock-storm")
                guest_cleanups = []

                def run_guest(runtime):
                    self.assertEqual(runtime.result["cohortStatus"], "PASS")
                    (runtime.root / "guest-fixture").write_text("private guest data")
                    runtime.result["storm"] = {
                        "profiles": {
                            "base_vm-host": {
                                "cases": {
                                    "install-os": {
                                        "status": (
                                            "FAIL"
                                            if mode == "stock-storm-failure"
                                            else "PASS"
                                        ),
                                    }
                                }
                            }
                        },
                    }
                    runtime.persist()
                    if mode == "stock-storm-failure":
                        raise RuntimeError("Storm install fixture failure")

                def cleanup_guest(runtime):
                    guest_cleanups.append(True)
                    if (
                        mode == "stock-storm-cleanup-failure"
                        and len(guest_cleanups) == 1
                    ):
                        raise RuntimeError("Guest cleanup fixture failure")
                    if not runtime.result["storm"].get("guestCleaned"):
                        self.assertTrue((runtime.root / "guest-fixture").exists())
                    runtime.result["storm"]["guestCleaned"] = True
                    runtime.persist()

                real_is_mount = Path.is_mount
                with ExitStack() as stack:
                    stack.enter_context(patch.dict(os.environ, env))
                    stack.enter_context(patch("sys.argv", argv))
                    stack.enter_context(patch.object(runner.common, "DATA_DISK", data))
                    stack.enter_context(patch.object(Path, "stat", path_stat))
                    stack.enter_context(patch.object(Path, "lstat", path_lstat))
                    stack.enter_context(
                        patch.object(
                            Path,
                            "is_mount",
                            lambda path: path == data or real_is_mount(path),
                        )
                    )
                    stack.enter_context(patch.object(os, "fstat", descriptor_stat))
                    stack.enter_context(
                        patch.object(
                            runner.shutil,
                            "disk_usage",
                            return_value=SimpleNamespace(
                                free=(
                                    14004219904
                                    if mode == "stock-low-space"
                                    else 64 * 1024**3
                                )
                            ),
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            runner.shutil, "which", return_value=str(executable)
                        )
                    )
                    stack.enter_context(
                        patch.object(runner.subprocess, "run", side_effect=process)
                    )
                    stack.enter_context(
                        patch.object(runner.subprocess, "Popen", ExternalProcess)
                    )
                    stack.enter_context(
                        patch.object(runner, "download_image", side_effect=download)
                    )
                    if stock:
                        if storm:
                            stack.enter_context(
                                patch.object(public_storm, "run", side_effect=run_guest)
                            )
                            stack.enter_context(
                                patch.object(
                                    public_storm, "cleanup", side_effect=cleanup_guest
                                )
                            )
                        for item in stage_patches:
                            stack.enter_context(item)
                        if mode in ("stock-low-space", "stock-wrong-docker-root"):
                            with self.assertRaises(SystemExit) as failure:
                                runner.main()
                            self.assertEqual(failure.exception.code, 2)
                            first = json.loads((reports / "summary.json").read_text())
                            self.assertEqual(first["status"], "BLOCKED")
                            self.assertEqual(first["dockerCapacityPath"], str(data))
                            self.assertEqual(
                                first["dockerRequiredFreeBytes"], 32 * 1024**3
                            )
                            if mode == "stock-low-space":
                                self.assertEqual(first["dockerFreeBytes"], 14004219904)
                                self.assertIn(
                                    "requires 34359738368B (32GiB)", first["reason"]
                                )
                            else:
                                self.assertIn(
                                    "not the exact job-owned DATA path", first["reason"]
                                )
                            self.assertNotIn("allocation", first)
                            self.assertEqual(created, [])
                            self.assertFalse(owned.exists())
                            self.assertFalse(
                                any(
                                    argv[:2]
                                    in (["docker", "pull"], ["docker", "build"])
                                    or Path(argv[0]).name == "oras"
                                    for argv in calls
                                )
                            )
                            with patch("sys.argv", argv + ["--cleanup-only"]):
                                runner.main()
                            saved = json.loads((reports / "summary.json").read_text())
                            self.assertEqual(saved["status"], "BLOCKED")
                            self.assertEqual(
                                saved["alwaysCleanup"], "Run-owned tooling absent"
                            )
                            self.assertTrue(
                                all(
                                    saved[phase + "Verified"]
                                    for phase in (
                                        "cleanupPostState",
                                        "cleanupAfterState",
                                        "alwaysCleanupPostState",
                                        "alwaysCleanupAfterState",
                                    )
                                )
                            )
                            continue
                        expected_error = {
                            "stock-build-failure": "Docker build completion is unverified",
                            "stock-image-failure": "Stock MIC customization failed",
                            "stock-policy-failure": "semodule failure",
                            "stock-device-failure": "Host loop/mount state changed",
                            "stock-storm-failure": "Storm install fixture failure",
                            "stock-storm-cleanup-failure": "Guest cleanup fixture failure",
                        }.get(mode)
                        if expected_error:
                            with self.assertRaisesRegex(RuntimeError, expected_error):
                                runner.main()
                        else:
                            runner.main()
                        first = json.loads((reports / "summary.json").read_text())
                        self.assertEqual(
                            first["allocation"]["setup"]["dataMount"]["status"], "PASS"
                        )
                        retained = mode in (
                            "stock-build-failure",
                            "stock-device-failure",
                            "stock-storm-cleanup-failure",
                        )
                        self.assertEqual(owned.exists(), retained)
                        self.assertEqual(
                            first["status"],
                            (
                                "FAIL"
                                if expected_error
                                else "PARTIAL" if storm else "PASS"
                            ),
                        )
                        with patch("sys.argv", argv + ["--cleanup-only"]):
                            if retained and mode != "stock-storm-cleanup-failure":
                                with self.assertRaisesRegex(
                                    RuntimeError, expected_error
                                ):
                                    runner.main()
                            else:
                                runner.main()
                        saved = json.loads((reports / "summary.json").read_text())
                        self.assertEqual(saved["status"], first["status"])
                        self.assertEqual(
                            owned.exists(),
                            retained and mode != "stock-storm-cleanup-failure",
                        )
                        if storm:
                            self.assertEqual(len(guest_cleanups), 2)
                            self.assertTrue(saved["storm"]["guestCleaned"])
                        if mode == "stock-cohort":
                            self.assertEqual(first["cohortStatus"], "PASS")
                            self.assertEqual(
                                [item["base"] for item in first["images"].values()],
                                ["minimal.vhdx", "baremetal.vhdx", "baremetal.vhdx"],
                            )
                            self.assertEqual(
                                first["installerPolicyGate"]["status"], "PASS"
                            )
                            self.assertEqual(len(created), 7)
                            self.assertEqual(removed, created)
                            self.assertEqual(len(first["images"]), 3)
                            self.assertEqual(sorted(first["inputs"]), ["baremetal", "minimal-os"])
                            self.assertEqual(
                                saved["alwaysCleanup"], "Run-owned tooling absent"
                            )
                            self.assertTrue(
                                all(
                                    saved[phase + "Verified"]
                                    for phase in (
                                        "cleanupPostState",
                                        "cleanupAfterState",
                                        "alwaysCleanupPostState",
                                        "alwaysCleanupAfterState",
                                    )
                                )
                            )
                            self.assertIn("actualRustcVersion", first)
                        elif mode == "stock-policy-failure":
                            self.assertEqual(
                                first["installerPolicyGate"]["status"], "FAIL"
                            )
                            self.assertNotIn("storm", first)
                            self.assertEqual(first["images"], {})
                            self.assertEqual(len(created), 5)
                            self.assertEqual(removed, created)
                        elif mode == "stock-build-failure":
                            self.assertEqual(created, [])
                            self.assertEqual(removed, [])
                            self.assertEqual(
                                json.loads((reports / "containers.json").read_text())[
                                    "buildPending"
                                ],
                                "public-builder-build",
                            )
                        elif mode == "stock-device-failure":
                            self.assertEqual(len(created), 5)
                            self.assertEqual(removed, created[:4])
                        continue
                    if device_failure:
                        with self.assertRaisesRegex(
                            RuntimeError, "Host loop/mount state changed"
                        ):
                            runner.main()
                        first = json.loads((reports / "summary.json").read_text())
                        self.assertEqual(first["status"], "FAIL")
                        self.assertEqual(first["preparationStatus"], "PASS")
                        self.assertEqual(first["cleanup"]["status"], "FAIL")
                        self.assertEqual(first["cleanupDeviceDelta"]["status"], "FAIL")
                        self.assertTrue(owned.exists())
                        self.assertEqual(removed, [])
                        with patch(
                            "sys.argv",
                            argv + ["--cleanup-only", "--disposable-1es"],
                        ), self.assertRaisesRegex(
                            RuntimeError, "Host loop/mount state changed"
                        ):
                            runner.main()
                        saved = json.loads((reports / "summary.json").read_text())
                        self.assertEqual(
                            saved["alwaysCleanupDeviceDelta"]["status"], "FAIL"
                        )
                        self.assertTrue(owned.exists())
                        self.assertEqual(removed, [])
                        continue
                    if conversion_failure:
                        with self.assertRaisesRegex(
                            RuntimeError, "Conversion did not exit successfully"
                        ):
                            runner.main()
                    else:
                        runner.main()
                    first = json.loads((reports / "summary.json").read_text())
                    self.assertEqual(
                        first["status"], "FAIL" if conversion_failure else "PASS"
                    )
                    self.assertEqual(
                        first["allocation"]["setup"]["dataMount"]["status"], "PASS"
                    )
                    self.assertEqual(
                        first["cleanup"],
                        "Run-owned tooling removed after retaining logs and hashes",
                    )
                    self.assertFalse(owned.exists())
                    self.assertEqual(len(created), 8)
                    self.assertEqual(removed, list(reversed(created)))
                    for field in (
                        "cleanupDeviceDelta",
                        "cleanupAfterRemovalDeviceDelta",
                    ):
                        self.assertEqual(first[field]["status"], "PASS")
                        self.assertEqual(
                            len(first[field]["recordedKernelPseudoFsAdded"]),
                            2 if mode == "approved-pseudo-fs" else 0,
                        )
                    with patch("sys.argv", argv + ["--cleanup-only"]):
                        runner.main()
                    saved = json.loads((reports / "summary.json").read_text())
                    self.assertEqual(saved["status"], first["status"])
                    self.assertEqual(saved["alwaysCleanup"], "Run-owned tooling absent")
                    for field in (
                        "alwaysCleanupDeviceDelta",
                        "alwaysCleanupAfterRemovalDeviceDelta",
                    ):
                        self.assertEqual(saved[field]["status"], "PASS")
                        self.assertEqual(
                            len(saved[field]["recordedKernelPseudoFsAdded"]),
                            2 if mode == "approved-pseudo-fs" else 0,
                        )
                    for phase in (
                        "cleanupPostState",
                        "cleanupAfterState",
                        "alwaysCleanupPostState",
                        "alwaysCleanupAfterState",
                    ):
                        self.assertTrue(saved[phase + "Verified"])
                        self.assertEqual(saved[phase], saved["before"])
                    if not conversion_failure:
                        self.assertEqual(saved["output"]["metadata"], {"version": "1"})


if __name__ == "__main__":
    unittest.main()
