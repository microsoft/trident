import copy
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ubuntu_input as runner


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
            self.assertEqual(len(calls), 10)
            allocation.assert_not_called()
            result = json.loads((reports / "summary.json").read_text())
            self.assertEqual(result["status"], "BLOCKED")
            self.assertIn("not Linux amd64", result["reason"])

    def test_pinned_cli_preflight_precedes_download_and_rejects_missing_flag(self):
        complete = "baremetal-image --log-level --build-dir --image-file --output-image-format --output-image-file"
        for help_text in (
            complete,
            complete.replace("--output-image-file", ""),
            "qemu-failure",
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
                    elif argv[0] in ("losetup", "findmnt"):
                        output = "{}"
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
                    with self.assertRaises(RuntimeError):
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
            elif argv[0] in ("losetup", "findmnt"):
                output = "{}"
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
                "beforeDevices": {"loops": {}, "mounts": {}},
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


if __name__ == "__main__":
    unittest.main()
