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
            "imageId": "sha256:" + "b" * 64,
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
                    str(root),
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

    def test_successful_allocation_uses_private_allowlist_and_reaches_docker_probe(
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
                self.assertEqual(env["HOME"], str(owned / "home"))
                self.assertEqual(env["TMPDIR"], str(owned / "tmp"))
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
            ), patch.object(
                runner.common, "tooling_root", return_value=owned
            ), patch.object(
                runner.common, "cleanup_tooling", return_value="fixture absent"
            ), patch.object(
                runner.subprocess, "run", side_effect=process
            ):
                with self.assertRaises(SystemExit) as error:
                    runner.main()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(len(calls), 2)
            result = json.loads((reports / "summary.json").read_text())
            self.assertEqual(result["status"], "BLOCKED")
            self.assertIn("not Linux amd64", result["reason"])

    def test_pinned_cli_preflight_precedes_download_and_rejects_missing_flag(self):
        complete = "baremetal-image --log-level --build-dir --image-file --output-image-format --output-image-file"
        for help_text in (complete, complete.replace("--output-image-file", "")):
            with self.subTest(help=help_text), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                owned = root / "owned"
                reports = root / "trident-ubuntu-input-1-1"
                tool = root / "fixture-tool"
                tool.write_text("not executed")
                container, fixture_ledger, value = self.fixture()
                calls, removed = [], []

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
                                    "Id": fixture_ledger["imageId"],
                                    "Config": {
                                        "User": "",
                                        "Entrypoint": fixture_ledger["entrypoint"],
                                    },
                                }
                            ]
                        )
                    elif argv[:2] == ["docker", "create"]:
                        output = container
                    elif argv[:2] == ["docker", "inspect"]:
                        ledger = json.loads((reports / "containers.json").read_text())
                        current = copy.deepcopy(value)
                        current["Config"]["Labels"][runner.LABEL] = ledger["owner"]
                        current["Config"]["Cmd"] = ["convert", "--help"]
                        current["HostConfig"].update(
                            ReadonlyRootfs=True, Privileged=False
                        )
                        current["Mounts"] = []
                        output = json.dumps([current])
                    elif argv[:2] == ["docker", "start"]:
                        output = help_text
                    elif argv[:3] == ["docker", "ps", "-a"]:
                        output = "" if removed else container
                    elif argv[:2] == ["docker", "rm"]:
                        removed.append(container)
                    elif argv[0] in ("losetup", "findmnt"):
                        output = "{}"
                    elif argv[0] == "gpg" and "--verify" in argv:
                        output = f"[GNUPG:] VALIDSIG {runner.SIGNER} fixture"
                    elif argv[0] not in ("bash", "gpg") and argv[:3] not in (
                        ["docker", "image", "ls"],
                        ["docker", "pull", "--platform"],
                    ):
                        self.fail(f"Unexpected prerequisite operation: {argv}")
                    kwargs["stdout"].write(output)
                    return SimpleNamespace(returncode=0)

                def download(path):
                    self.assertIn(["docker", "start", "-a", container], calls)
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
                ) as image_download:
                    with self.assertRaises(RuntimeError):
                        runner.main()
                result = json.loads((reports / "summary.json").read_text())
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(removed, [container])
                if help_text == complete:
                    image_download.assert_called_once()
                    self.assertEqual(result["nativePreflight"], "PASS")
                else:
                    image_download.assert_not_called()
                    self.assertNotIn("nativePreflight", result)

    def test_interrupted_container_receipt_recovers_only_exact_owned_id(self):
        container, ledger, value = self.fixture()
        ledger["ids"] = []
        ledger["pending"] = {
            "kind": "convert",
            "argv": runner.conversion_arguments(ledger["vhdx"], ledger["owner"]),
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
