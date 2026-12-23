from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from harness import common as runner

CONTROL = "c" * 40
# Leader forks a descendant that ignores SIGTERM, so only group SIGKILL stops it.
GROUP_FIXTURE = """
import os, signal, sys, time
from pathlib import Path
root, mode = Path(sys.argv[1]), sys.argv[2]
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "setpgid":
        os.setpgid(0, 0)
    (root / "descendant").write_text(str(os.getpid()))
    time.sleep(30)
    os._exit(2)
(root / "leader").write_text(str(os.getpid()))
while not (root / "descendant").exists():
    time.sleep(0.01)
if mode == "wait":
    time.sleep(30)
"""


def running(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state not in ("Z", "X")


def readonly_fixture(root):
    """Read-only parents like Go's module cache, which cleanup must open up."""
    parent = root / "tmp" / ".tmp-representative"
    (parent / "temp_dir").mkdir(parents=True)
    (parent / "temp_file").write_text("readonly parent fixture\n")
    cache = root / "gomod" / "example.invalid" / "module@v0.0.0"
    cache.mkdir(parents=True)
    (cache / "README.md").write_text("module-cache permissions\n")
    (cache / "README.md").chmod(0o444)
    parent.chmod(0o555)
    cache.chmod(0o555)


class OwnedCleanupTests(unittest.TestCase):
    @contextmanager
    def allocation(self):
        with tempfile.TemporaryDirectory() as directory:
            scope = Path(directory).resolve()
            data, reports = scope / "data", scope / "reports"
            data.mkdir()
            reports.mkdir()
            root = data / "trident-agent-7-1"
            root.mkdir(mode=0o700)
            (root / runner.MARKER).write_text(CONTROL)
            parent, node = data.stat(), root.stat()
            descriptor = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
            try:
                mount_id = runner.cleanup_mount_id(descriptor)
            finally:
                os.close(descriptor)
            ledger = {
                "root": str(root),
                "control": CONTROL,
                "device": node.st_dev,
                "inode": node.st_ino,
                "owner": node.st_uid,
                "mountDevice": parent.st_dev,
                "mountInode": parent.st_ino,
                "mountOwner": parent.st_uid,
                "mountGroup": parent.st_gid,
                "mountMode": parent.st_mode,
                "mount": {"id": mount_id},
            }
            (reports / runner.LEDGER).write_text(json.dumps(ledger))
            with patch.object(runner, "DATA_DISK", data), patch.object(
                Path, "is_mount", return_value=True
            ), patch.dict(
                os.environ,
                GITHUB_SHA=CONTROL,
                GITHUB_RUN_ID="7",
                GITHUB_RUN_ATTEMPT="1",
            ):
                yield scope, root, reports, ledger

    def events(self, reports):
        return [
            json.loads(line)
            for path in reports.glob("cleanup-traversal-*.jsonl")
            for line in path.read_text().splitlines()
        ]

    def test_readonly_parents_are_opened_and_symlink_target_is_untouched(self):
        with self.allocation() as (scope, root, reports, _):
            readonly_fixture(root)
            canary = scope / "canary"
            canary.mkdir(mode=0o500)
            identity = runner.cleanup_identity(canary.stat())
            (root / "outside").symlink_to(canary, target_is_directory=True)
            runner.cleanup_allocation(reports)
            self.assertFalse(root.exists())
            self.assertEqual(runner.cleanup_identity(canary.stat()), identity)
            changes = [
                event
                for event in self.events(reports)
                if event["event"] == "owner-directory-access"
            ]
            self.assertEqual(len(changes), 2)
            self.assertEqual(self.events(reports)[-1]["event"], "complete")

    def test_child_replaced_after_check_refuses_chmod_and_keeps_marker(self):
        with self.allocation() as (_, root, reports, _):
            node = root / "replace"
            node.mkdir(mode=0o500)
            before = runner.cleanup_identity(node.stat())
            original_open = os.open
            replaced = False

            def open_after_replacement(name, flags, *args, **kwargs):
                nonlocal replaced
                if name == "replace" and not flags & os.O_PATH and not replaced:
                    replaced = True
                    os.rename(
                        "replace",
                        "preserved",
                        src_dir_fd=kwargs["dir_fd"],
                        dst_dir_fd=kwargs["dir_fd"],
                    )
                    os.mkdir("replace", mode=0o500, dir_fd=kwargs["dir_fd"])
                return original_open(name, flags, *args, **kwargs)

            with patch.object(runner.os, "open", side_effect=open_after_replacement):
                with self.assertRaisesRegex(RuntimeError, "identity/mount changed"):
                    runner.cleanup_allocation(reports)
            self.assertEqual(
                runner.cleanup_identity((root / "preserved").stat()), before
            )
            self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0o500)
            self.assertTrue((root / runner.MARKER).is_file())
            runner.cleanup_allocation(reports)
            self.assertFalse(root.exists())

    def test_foreign_uid_or_other_mount_is_refused_before_permission_change(self):
        for case in ("foreign-uid", "other-mount"):
            with self.subTest(case=case), self.allocation() as (_, root, reports, _):
                node = root / "node"
                node.mkdir(mode=0o500)
                inode = node.stat().st_ino
                real_fstat, real_mount = os.fstat, runner.cleanup_mount_id

                def fstat(descriptor):
                    value = real_fstat(descriptor)
                    if value.st_ino != inode:
                        return value
                    fields = list(value)
                    fields[4] = os.getuid() + 1
                    return os.stat_result(fields)

                def mount(descriptor):
                    value = real_mount(descriptor)
                    return (
                        value + 1 if real_fstat(descriptor).st_ino == inode else value
                    )

                target = (
                    patch.object(runner.os, "fstat", side_effect=fstat)
                    if case == "foreign-uid"
                    else patch.object(runner, "cleanup_mount_id", side_effect=mount)
                )
                with target, self.assertRaisesRegex(
                    RuntimeError, "identity/mount changed"
                ):
                    runner.cleanup_allocation(reports)
                self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0o500)
                self.assertEqual(self.events(reports)[-1]["event"], "error")
                runner.cleanup_allocation(reports)

    def test_unreadable_directory_and_special_node_are_refused(self):
        with self.allocation() as (_, root, reports, _):
            node = root / "unreadable"
            node.mkdir(mode=0)
            try:
                with self.assertRaises(PermissionError):
                    runner.cleanup_allocation(reports)
                self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0)
            finally:
                node.chmod(0o700)
            os.mkfifo(root / "fifo")
            with self.assertRaisesRegex(RuntimeError, "special cleanup node"):
                runner.cleanup_allocation(reports)
            self.assertTrue((root / runner.MARKER).exists())
            (root / "fifo").unlink()
            runner.cleanup_allocation(reports)

    def test_hardlink_removal_preserves_outside_data_and_mode(self):
        with self.allocation() as (scope, root, reports, _):
            canary = scope / "canary"
            canary.write_bytes(b"preserve file data")
            canary.chmod(0o400)
            os.link(canary, root / "hardlink")
            identity = runner.cleanup_identity(canary.stat())
            runner.cleanup_allocation(reports)
            self.assertEqual(canary.read_bytes(), b"preserve file data")
            self.assertEqual(runner.cleanup_identity(canary.stat()), identity)

    def test_root_identity_marker_and_owner_mismatches_refuse(self):
        for case in ("marker", "control", "inode", "owner"):
            with self.subTest(case=case), self.allocation() as (
                _,
                root,
                reports,
                ledger,
            ):
                (root / "file").write_text("kept")
                if case == "marker":
                    (root / runner.MARKER).write_text("d" * 40)
                elif case == "inode":
                    (reports / runner.LEDGER).write_text(
                        json.dumps(dict(ledger, inode=ledger["inode"] + 1))
                    )
                context = (
                    patch.dict(os.environ, GITHUB_SHA="d" * 40)
                    if case == "control"
                    else (
                        patch.object(runner.os, "getuid", return_value=os.getuid() + 1)
                        if case == "owner"
                        else patch.dict(os.environ)
                    )
                )
                with context, self.assertRaisesRegex(
                    RuntimeError, "marker|unexpected job root|foreign-owned"
                ):
                    runner.cleanup_allocation(reports)
                self.assertEqual((root / "file").read_text(), "kept")

    def test_allocation_refuses_unmounted_data_disk_and_bad_run_identity(self):
        with self.allocation() as (scope, _, reports, _):
            setup = {}
            with patch.object(Path, "is_mount", return_value=False):
                self.assertFalse(runner.allocate(reports, {}, setup))
            self.assertIn("not a canonical mounted directory", setup["blocked"])
        for env in ({"GITHUB_RUN_ID": "1;x"}, {"GITHUB_SHA": "abc"}):
            with self.subTest(env=env), patch.dict(
                os.environ,
                {
                    "GITHUB_RUN_ID": "1",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": CONTROL,
                    **env,
                },
            ):
                with self.assertRaisesRegex(RuntimeError, "Run identity"):
                    runner.allocation_root()

    def test_job_environment_drops_credentials_and_uses_owned_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dropped = (
                "GH_TOKEN",
                "github_token",
                "NUGET_KEY",
                "AZURE_CREDENTIALS",
                "ADO_PAT",
                "SSH_AUTH_SOCK",
                "GIT_CONFIG_COUNT",
            )
            env = runner.job_environment(
                root, {"PATH": "/bin", **{name: "x" for name in dropped}}
            )
            self.assertEqual(set(env) & set(dropped), set())
            self.assertEqual(env["PATH"], "/bin")
            self.assertEqual(env["HOME"], str(root / "home"))
            self.assertEqual(stat.S_IMODE((root / "tmp").stat().st_mode), 0o700)

    def test_foreign_owned_child_is_refused_and_kept(self):
        with self.allocation() as (_, root, reports, _):
            node = root / "root-owned"
            node.write_text("kept")
            inode = node.stat().st_ino
            real_stat = os.stat

            def foreign(path, *args, **kwargs):
                value = real_stat(path, *args, **kwargs)
                if value.st_ino != inode:
                    return value
                fields = list(value)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)

            with patch.object(runner.os, "stat", side_effect=foreign):
                with self.assertRaisesRegex(RuntimeError, "identity/ownership changed"):
                    runner.cleanup_allocation(reports)
            self.assertEqual(node.read_text(), "kept")
            self.assertTrue((root / runner.MARKER).exists())

    def test_symlinked_root_wrong_mode_and_moved_mount_are_refused(self):
        for case in ("symlink", "mode", "mount"):
            with self.subTest(case=case), self.allocation() as (
                scope,
                root,
                reports,
                _,
            ):
                (root / "file").write_text("kept")
                if case == "symlink":
                    root.rename(scope / "real")
                    root.symlink_to(scope / "real", target_is_directory=True)
                    kept = scope / "real" / "file"
                else:
                    kept = root / "file"
                if case == "mode":
                    root.chmod(0o750)
                context = (
                    patch.object(Path, "is_mount", return_value=False)
                    if case == "mount"
                    else patch.dict(os.environ)
                )
                with context, self.assertRaisesRegex(
                    RuntimeError, "unexpected job root|unbound cleanup"
                ):
                    runner.cleanup_allocation(reports)
                self.assertEqual(kept.read_text(), "kept")

    def test_marker_fifo_or_symlink_is_refused_without_blocking(self):
        for case in ("fifo", "symlink"):
            with self.subTest(case=case), self.allocation() as (
                scope,
                root,
                reports,
                _,
            ):
                (root / "file").write_text("kept")
                (root / runner.MARKER).unlink()
                if case == "fifo":
                    os.mkfifo(root / runner.MARKER)
                else:
                    (scope / "elsewhere").write_text(CONTROL)
                    (root / runner.MARKER).symlink_to(scope / "elsewhere")
                with self.assertRaises((RuntimeError, OSError)):
                    runner.cleanup_allocation(reports)
                self.assertEqual((root / "file").read_text(), "kept")

    def test_guest_storage_is_reused_but_must_stay_private(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = runner.guest_storage(root)
            self.assertEqual(runner.guest_storage(root), first)
            first.chmod(0o755)
            with self.assertRaisesRegex(RuntimeError, "private owned"):
                runner.guest_storage(root)


class SearchGrantTests(unittest.TestCase):
    def test_open_path_grants_search_only_and_revoke_restores_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = root / "storm-private/rollback/inputs"
            inputs.mkdir(parents=True)
            chain = [root, root / "storm-private", inputs.parent, inputs]
            for path, mode in zip(chain, (0o700, 0o755, 0o700, 0o700)):
                path.chmod(mode)
            siblings = [root / "work", root / "storm-private/other"]
            for sibling in siblings:
                sibling.mkdir(mode=0o755)
            ledger = root / "grant.json"
            grant = runner.SearchGrant(ledger)
            grant.open_path(root, inputs)
            grant.open_path(root, inputs)
            self.assertEqual(
                [stat.S_IMODE(path.stat().st_mode) for path in chain],
                [0o701, 0o751, 0o701, 0o701],
            )
            self.assertEqual(
                [stat.S_IMODE(path.stat().st_mode) for path in siblings], [0o750] * 2
            )
            # A fresh object recovers the ledger, as a cleanup-only job would.
            runner.SearchGrant(ledger).revoke()
            self.assertEqual(
                [stat.S_IMODE(path.stat().st_mode) for path in chain],
                [0o700, 0o755, 0o700, 0o700],
            )
            self.assertEqual(
                [stat.S_IMODE(path.stat().st_mode) for path in siblings], [0o755] * 2
            )
            with patch.object(runner.os, "getuid", return_value=os.getuid() + 1):
                with self.assertRaisesRegex(RuntimeError, "foreign path"):
                    runner.SearchGrant(ledger).grant([root])
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)

    def test_open_path_refuses_symlinks_and_dotdot_before_any_change(self):
        with tempfile.TemporaryDirectory() as directory:
            scope = Path(directory)
            root, outside = scope / "job", scope / "outside"
            (outside / "guest").mkdir(parents=True)
            (outside / "sibling").mkdir(mode=0o755)
            root.mkdir(mode=0o700)
            (root / "work").mkdir(mode=0o755)
            (root / "link").symlink_to(outside, target_is_directory=True)
            ledger = scope / "grant.json"
            for target in (root / "link/guest", root / "../outside/guest"):
                with self.subTest(target=target):
                    with self.assertRaisesRegex(RuntimeError, "Refusing search grant"):
                        runner.SearchGrant(ledger).open_path(root, target)
                    self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
                    self.assertEqual(
                        stat.S_IMODE((root / "work").stat().st_mode), 0o755
                    )
                    self.assertEqual(
                        stat.S_IMODE((outside / "sibling").stat().st_mode), 0o755
                    )
            self.assertFalse(ledger.exists())

    def test_open_path_refuses_an_unisolatable_foreign_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "job"
            (root / "guest-storage").mkdir(parents=True)
            root.chmod(0o700)
            foreign = root / "root-owned.log"
            foreign.write_text("private")
            foreign.chmod(0o644)
            own = root / "work"
            own.mkdir(mode=0o755)
            real_lstat = Path.lstat

            def lstat(path):
                value = real_lstat(path)
                if path == foreign:
                    return os.stat_result((*value[:4], 0, *value[5:]))
                return value

            with patch.object(Path, "lstat", lstat):
                with self.assertRaisesRegex(RuntimeError, "beside foreign path"):
                    runner.SearchGrant(root.parent / "g.json").open_path(
                        root, root / "guest-storage"
                    )
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(own.stat().st_mode), 0o755)

    def test_open_path_refuses_a_hard_linked_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            scope = Path(directory)
            outside = scope / "outside.log"
            outside.write_text("outside the job")
            outside.chmod(0o644)
            root = scope / "job"
            (root / "guest-storage").mkdir(parents=True)
            root.chmod(0o700)
            os.link(outside, root / "linked.log")
            with self.assertRaisesRegex(RuntimeError, "hard link"):
                runner.SearchGrant(scope / "g.json").open_path(
                    root, root / "guest-storage"
                )
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)

    def test_cleanup_revokes_a_recorded_grant_before_traversal(self):
        with OwnedCleanupTests().allocation() as (_, root, reports, _):
            target = root / "guest-storage"
            target.mkdir(mode=0o700)
            runner.SearchGrant(reports / runner.SEARCH_LEDGER).open_path(root, target)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o701)
            runner.cleanup_allocation(reports)
            self.assertFalse(root.exists())


@unittest.skipUnless(sys.platform == "linux", "process groups and waitid")
class ProcessGroupTests(unittest.TestCase):
    def execute(self, mode, timeout=10, cancel_after=None):
        with tempfile.TemporaryDirectory() as directory:
            scope = Path(directory)
            reports = scope / "reports"
            reports.mkdir()
            argv = [sys.executable, "-I", "-c", GROUP_FIXTURE, str(scope), mode]
            if cancel_after is not None:
                threading.Timer(
                    cancel_after, os.kill, (os.getpid(), signal.SIGTERM)
                ).start()
            started = time.monotonic()
            try:
                record = runner.run(
                    scope,
                    reports,
                    "fixture",
                    argv,
                    os.environ.copy(),
                    timeout=timeout,
                    grace=1,
                )
            except runner.Cancelled as error:
                record = error
            elapsed = time.monotonic() - started
            leader = int((scope / "leader").read_text())
            descendant = int((scope / "descendant").read_text())
            # Killed processes may wait as zombies for init; only live ones count.
            self.assertFalse(running(leader))
            self.assertFalse(running(descendant))
            return record, elapsed

    def test_normal_exit_keeps_success_and_kills_term_ignoring_descendant(self):
        record, elapsed = self.execute("exit")
        self.assertEqual((record["status"], record["exitCode"]), ("PASS", 0))
        self.assertLess(elapsed, 10)

    def test_descendant_in_another_group_of_the_session_is_stopped(self):
        record, _ = self.execute("setpgid")
        self.assertEqual((record["status"], record["exitCode"]), ("PASS", 0))

    def test_timeout_escalates_to_kill_and_fails(self):
        record, elapsed = self.execute("wait", timeout=1)
        self.assertEqual(record["status"], "FAIL")
        self.assertTrue(record["timedOut"])
        self.assertEqual(record["exitCode"], -signal.SIGTERM)
        self.assertLess(elapsed, 15)

    def test_sigterm_cancels_stops_group_and_restores_handler(self):
        before = signal.getsignal(signal.SIGTERM)
        error, _ = self.execute("wait", timeout=30, cancel_after=1)
        self.assertIsInstance(error, runner.Cancelled)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_failed_membership_probe_still_kills_the_group(self):
        failed = subprocess.CompletedProcess([], 1, b"", b"")
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        with patch.object(runner.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(runner.CommandError, "membership unavailable"):
                runner.stop_group(child, grace=1)
        self.assertIn(child.returncode, (-signal.SIGTERM, -signal.SIGKILL))

    def test_grace_bounds_and_reaped_leader_never_signals_group(self):
        child = subprocess.Popen(["true"], start_new_session=True)
        for grace in (0, 601, float("nan"), True):
            with self.assertRaisesRegex(runner.CommandError, "grace"):
                runner.stop_group(child, grace)
        child.wait()
        with patch.object(runner, "group_exists", return_value=True):
            with self.assertRaisesRegex(runner.CommandError, "reaped"):
                runner.stop_group(child)
        with patch.object(
            runner.os, "killpg", side_effect=ProcessLookupError
        ) as killpg:
            self.assertEqual(runner.stop_group(child), 0)
        killpg.assert_called_once_with(child.pid, 0)


if __name__ == "__main__":
    unittest.main()
