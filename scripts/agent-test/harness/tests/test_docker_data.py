from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness import docker_data as runner


class DockerStorageTests(unittest.TestCase):
    @contextmanager
    def fixture(self, mode="normal", existing=True):
        with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
            scope = Path(name).resolve()
            data, reports, config_dir = (
                scope / "data",
                scope / "reports",
                scope / "etc-docker",
            )
            for path in (data, reports, config_dir):
                path.mkdir()
            config = config_dir / "daemon.json"
            original = b'{"log-driver":"json-file","features":{"buildkit":true}}\n'
            if existing:
                config.write_bytes(original)
            real_stat, real_lstat, real_fstat = os.stat, os.lstat, os.fstat
            device = data.stat().st_dev
            block = scope / "block"
            block.touch()
            identities = {}

            def metadata(value):
                changes = {"st_uid": 0, "st_gid": 0}
                if value.st_ino in identities:
                    changes.update(identities[value.st_ino])
                return SimpleNamespace(
                    **{
                        key: changes.get(key, getattr(value, key))
                        for key in dir(value)
                        if key.startswith("st_")
                    }
                )

            def path_stat(path, *args, **kwargs):
                value = real_stat(path, *args, **kwargs)
                result = metadata(value)
                if path == Path("/"):
                    result.st_dev = device + 1
                if path == block:
                    result.st_mode, result.st_rdev = stat.S_IFBLK | 0o600, device
                return result

            stack.enter_context(
                patch.dict(
                    os.environ,
                    GITHUB_RUN_ID="1",
                    GITHUB_RUN_ATTEMPT="1",
                    GITHUB_SHA="a" * 40,
                )
            )
            stack.enter_context(patch.object(runner.common, "DATA_DISK", data))
            stack.enter_context(patch.object(runner, "CONFIG", config))
            stack.enter_context(patch.object(os, "stat", side_effect=path_stat))
            stack.enter_context(patch.object(Path, "stat", path_stat))
            stack.enter_context(
                patch.object(
                    Path, "lstat", lambda path: path_stat(path, follow_symlinks=False)
                )
            )
            stack.enter_context(
                patch.object(
                    os,
                    "lstat",
                    side_effect=lambda *a, **k: metadata(real_lstat(*a, **k)),
                )
            )
            stack.enter_context(
                patch.object(
                    os, "fstat", side_effect=lambda fd: metadata(real_fstat(fd))
                )
            )
            stack.enter_context(patch.object(os, "getuid", return_value=0))
            stack.enter_context(patch.object(os, "getgid", return_value=0))
            stack.enter_context(
                patch.object(Path, "is_mount", lambda path: path == data)
            )
            stack.enter_context(
                patch.object(
                    runner.common.shutil,
                    "disk_usage",
                    return_value=SimpleNamespace(
                        free=(30 if mode == "low-space" else 64) * 1024**3
                    ),
                )
            )
            descriptor = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
            mount = runner.common.cleanup_mount_id(descriptor)
            os.close(descriptor)
            fs = {
                "target": str(data),
                "source": str(block),
                "fstype": "ext4",
                "options": "rw",
                "maj:min": f"{os.major(device)}:{os.minor(device)}",
                "id": mount,
            }

            class Findmnt:
                returncode = 0

                def __init__(self, argv, **kwargs):
                    if argv[0] != "findmnt":
                        raise AssertionError(argv)
                    kwargs["stdout"].write(json.dumps({"filesystems": [fs]}))

                def wait(self, timeout=None):
                    return 0

            calls, roots = [], []
            started = False
            info_failed = False

            def process(argv, **kwargs):
                nonlocal started, info_failed
                calls.append(argv)
                if argv[:2] == ["systemctl", "stop"]:
                    started = False
                elif argv[:2] == ["systemctl", "start"]:
                    started = True
                    if (
                        mode == "start-failure"
                        and config.exists()
                        and "data-root" in json.loads(config.read_text())
                    ):
                        return SimpleNamespace(
                            returncode=1, stdout="", stderr="start failed"
                        )
                elif argv[:2] == ["systemctl", "reset-failed"]:
                    self.assertFalse(started)
                elif argv[:2] == ["systemctl", "is-active"]:
                    self.assertFalse(started)
                    return SimpleNamespace(returncode=3, stdout="", stderr="")
                elif argv[:2] == ["docker", "info"]:
                    self.assertTrue(started)
                    if mode == "early-info-failure" and not info_failed:
                        info_failed = True
                        return SimpleNamespace(
                            returncode=7, stdout="", stderr="first info failed"
                        )
                    selected = (
                        json.loads(config.read_text()).get(
                            "data-root", "/var/lib/docker"
                        )
                        if config.exists()
                        else "/var/lib/docker"
                    )
                    roots.append(selected)
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"DockerRootDir": selected}),
                        stderr="",
                    )
                elif argv[:2] == ["docker", "build"] and mode == "build-failure":
                    return SimpleNamespace(
                        returncode=7, stdout="", stderr="stock build failed"
                    )
                else:
                    self.fail(f"Unapproved external effect: {argv}")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            stack.enter_context(patch.object(runner.subprocess, "Popen", Findmnt))
            stack.enter_context(
                patch.object(runner.subprocess, "run", side_effect=process)
            )
            yield scope, data, reports, config, original, identities, calls, roots

    def test_complete_real_allocator_config_transaction_and_restore_after_build_failure(
        self,
    ):
        for existing, mode in (
            (True, "normal"),
            (False, "normal"),
            (True, "start-failure"),
            (True, "build-failure"),
            (True, "low-space"),
            (False, "early-info-failure"),
        ):
            with self.subTest(existing=existing, mode=mode), self.fixture(
                mode, existing
            ) as fixture:
                _, data, reports, config, original, identities, calls, roots = fixture
                transaction = runner.Transaction(reports)
                if mode in ("start-failure", "low-space", "early-info-failure"):
                    with self.assertRaisesRegex(
                        RuntimeError, "command failed|below32GiB"
                    ):
                        transaction.prepare()
                else:
                    transaction.prepare()
                    merged = json.loads(config.read_text())
                    self.assertEqual(
                        merged["data-root"], str(transaction.root / "data")
                    )
                    if existing:
                        self.assertEqual(merged["features"], {"buildkit": True})
                        self.assertEqual(merged["log-driver"], "json-file")
                    payload = transaction.root / "data" / "mixed-owner"
                    payload.write_bytes(b"synthetic Docker image payload")
                    identities[payload.stat().st_ino] = {"st_uid": 12345}
                    if mode == "build-failure":
                        with self.assertRaisesRegex(RuntimeError, "command failed"):
                            try:
                                transaction.command(
                                    ["docker", "build", "stock-fixture"]
                                )
                            finally:
                                runner.Transaction(reports).restore()
                if mode != "build-failure":
                    runner.Transaction(reports).restore()
                self.assertFalse(transaction.root.exists())
                self.assertEqual(roots[-1], "/var/lib/docker")
                self.assertEqual(
                    config.read_bytes() if existing else None,
                    original if existing else None,
                )
                self.assertEqual(calls[0][:2], ["systemctl", "stop"])
                self.assertTrue(
                    all(call[0] in ("systemctl", "docker") for call in calls)
                )
                summary = json.loads((reports / "summary.json").read_text())
                self.assertEqual(summary["restoreStatus"], "PASS")
                self.assertIn("FD traversal", summary["cleanup"])
                self.assertTrue((reports / "before.mountinfo").exists())
                self.assertTrue((reports / "restored.mountinfo").exists())

    def test_start_resets_rate_limit_and_restore_recovers_prior_job_by_own_identity(
        self,
    ):
        reset = ["systemctl", "reset-failed", "docker.service", "docker.socket"]
        for case in ("recover", "control-mismatch", "allocation-mismatch", "absent"):
            with self.subTest(case=case), self.fixture() as fixture:
                _, data, reports, config, original, _, calls, roots = fixture
                transaction = runner.Transaction(reports)
                if case != "absent":
                    transaction.prepare()
                fresh = reports.parent / "next-job-reports"
                fresh.mkdir()
                if case in ("control-mismatch", "allocation-mismatch"):
                    state_path = transaction.root / "transaction.json"
                    saved = state_path.read_text()
                    if case == "allocation-mismatch":
                        state = json.loads(saved)
                        state["allocation"]["control"] = "c" * 40
                        state_path.write_text(json.dumps(state))
                    sha = "b" * 40 if case == "control-mismatch" else "a" * 40
                    before = len(calls)
                    with patch.dict(os.environ, GITHUB_SHA=sha):
                        with self.assertRaisesRegex(
                            RuntimeError, "allocation identity changed"
                        ):
                            runner.Transaction(fresh).restore()
                    self.assertEqual(len(calls), before)
                    self.assertTrue(transaction.root.exists())
                    state_path.write_text(saved)
                    runner.Transaction(reports).restore()
                    continue
                before = len(calls)
                runner.Transaction(fresh).restore()
                summary = json.loads((fresh / "summary.json").read_text())
                self.assertEqual(summary["restoreStatus"], "PASS")
                self.assertFalse(transaction.root.exists())
                if case == "absent":
                    self.assertEqual(summary["status"], "ABSENT")
                    self.assertEqual(len(calls), before)
                    continue
                self.assertTrue(summary["recoveredFromPriorJob"])
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual(roots[-1], "/var/lib/docker")
                starts = [
                    index
                    for index, call in enumerate(calls)
                    if call[:2] == ["systemctl", "start"]
                ]
                self.assertEqual(len(starts), 3)
                for index in starts:
                    self.assertEqual(calls[index - 1], reset)

    def test_fd_cleanup_rejects_socket_nonwhiteout_device_and_leftover_mount(self):
        for mode in ("socket", "device", "fifo", "overlay", "whiteout"):
            with self.subTest(
                mode=mode
            ), self.fixture() as fixture, ExitStack() as stack:
                _, _, reports, config, original, identities, calls, roots = fixture
                transaction = runner.Transaction(reports)
                transaction.prepare()
                node = transaction.root / "data" / "node"
                if mode == "socket":
                    bound = stack.enter_context(socket.socket(socket.AF_UNIX))
                    bound.bind(str(node))
                elif mode == "fifo":
                    os.mkfifo(node)
                else:
                    node.write_bytes(b"fixture")
                inode = node.lstat().st_ino
                if mode in ("device", "whiteout"):
                    identities[inode] = {
                        "st_mode": stat.S_IFCHR | 0o600,
                        "st_rdev": (
                            os.makedev(1, 3) if mode == "device" else os.makedev(0, 0)
                        ),
                    }
                if mode == "overlay":
                    original_mount = runner.common.cleanup_mount_id

                    def mount_id(fd):
                        value = original_mount(fd)
                        return value + 1 if os.fstat(fd).st_ino == inode else value

                    stack.enter_context(
                        patch.object(
                            runner.common, "cleanup_mount_id", side_effect=mount_id
                        )
                    )
                if mode == "whiteout":
                    runner.Transaction(reports).restore()
                    self.assertFalse(transaction.root.exists())
                else:
                    with self.assertRaisesRegex(
                        RuntimeError, "special cleanup node|identity/mount changed"
                    ):
                        runner.Transaction(reports).restore()
                    self.assertTrue(transaction.root.exists())
                    self.assertTrue(transaction.state_path.exists())
                    self.assertTrue((transaction.root / "daemon.original").exists())
                    self.assertEqual(config.read_bytes(), original)
                    self.assertEqual(roots[-1], "/var/lib/docker")
                    events = [
                        json.loads(line)
                        for path in reports.glob("cleanup-traversal-*.jsonl")
                        for line in path.read_text().splitlines()
                    ]
                    self.assertEqual(events[-1]["event"], "error")

    def test_fd_cleanup_only_accepts_exact_docker_backing_filesystem_device(self):
        for mode in (
            "allowed",
            "wrong-path",
            "outside-data",
            "wrong-name",
            "wrong-rdev",
            "wrong-uid",
            "wrong-gid",
            "default",
        ):
            with self.subTest(mode=mode), self.fixture() as fixture:
                _, data, reports, config, original, identities, _, roots = fixture
                transaction = runner.Transaction(reports)
                transaction.prepare()
                relative = {
                    "wrong-path": ("data", "other", "backingFsBlockDev"),
                    "outside-data": ("volumes", "backingFsBlockDev"),
                    "wrong-name": ("data", "volumes", "otherBlockDev"),
                }.get(mode, ("data", "volumes", "backingFsBlockDev"))
                node = transaction.root.joinpath(*relative)
                node.parent.mkdir(parents=True, exist_ok=True)
                node.write_bytes(b"synthetic backing device metadata")
                identities[node.stat().st_ino] = {
                    "st_mode": stat.S_IFBLK | 0o600,
                    "st_rdev": data.stat().st_dev + (mode == "wrong-rdev"),
                    "st_uid": 12345 if mode == "wrong-uid" else 0,
                    "st_gid": 12345 if mode == "wrong-gid" else 0,
                }
                if mode == "allowed":
                    runner.Transaction(reports).restore()
                    self.assertFalse(transaction.root.exists())
                elif mode == "default":
                    with self.assertRaisesRegex(RuntimeError, "special cleanup node"):
                        runner.common.remove_owned_contents(
                            transaction.root, reports, transaction.state["allocation"]
                        )
                else:
                    with self.assertRaisesRegex(RuntimeError, "special cleanup node"):
                        runner.Transaction(reports).restore()
                    self.assertTrue(node.exists())
                    self.assertTrue(transaction.state_path.exists())
                    self.assertTrue((transaction.root / "owner-control-sha").exists())
                if mode != "default":
                    self.assertEqual(config.read_bytes(), original)
                    self.assertEqual(roots[-1], "/var/lib/docker")

    def test_restore_refuses_unrelated_config_change_without_overwriting(self):
        with self.fixture() as fixture:
            _, _, reports, config, _, _, _, _ = fixture
            transaction = runner.Transaction(reports)
            transaction.prepare()
            config.write_text('{"foreign":true}')
            with self.assertRaisesRegex(RuntimeError, "outside job"):
                runner.Transaction(reports).restore()
            self.assertEqual(config.read_text(), '{"foreign":true}')
            self.assertTrue(transaction.root.exists())

    def test_default_cleanup_does_not_accept_docker_owner_mode(self):
        with self.fixture() as fixture:
            _, _, reports, _, _, identities, _, _ = fixture
            transaction = runner.Transaction(reports)
            transaction.prepare()
            node = transaction.root / "data" / "mixed"
            node.write_bytes(b"fixture")
            identities[node.stat().st_ino] = {"st_uid": 12345}
            with self.assertRaisesRegex(RuntimeError, "ownership changed"):
                runner.common.remove_owned_contents(
                    transaction.root, reports, transaction.state["allocation"]
                )


if __name__ == "__main__":
    unittest.main()
