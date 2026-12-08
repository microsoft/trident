from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

import qualify_source_cleanup as fixture
import source_only as runner


class OwnedCleanup(unittest.TestCase):
    @contextmanager
    def allocation(self):
        with tempfile.TemporaryDirectory() as directory:
            scope = Path(directory).resolve()
            data, reports = scope / "data", scope / "reports"
            data.mkdir()
            reports.mkdir()
            root = data / "owned"
            root.mkdir(mode=0o700)
            (root / "owner-control-sha").write_text("control")
            parent, node = data.stat(), root.stat()
            descriptor = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
            try:
                mount_id = runner.cleanup_mount_id(descriptor)
            finally:
                os.close(descriptor)
            ledger = {
                "root": str(root),
                "control": "control",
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
            (reports / "tooling-allocation.json").write_text(json.dumps(ledger))
            with patch.object(runner, "DATA_DISK", data), patch.object(
                runner, "tooling_root", return_value=root
            ), patch.object(Path, "is_mount", return_value=True), patch.dict(
                os.environ, GITHUB_SHA="control"
            ):
                yield scope, root, reports, ledger

    def events(self, reports):
        return [
            json.loads(line)
            for path in reports.glob("cleanup-traversal-*.jsonl")
            for line in path.read_text().splitlines()
        ]

    def test_real_readonly_parents_and_module_modes_remove_without_touching_canary(
        self,
    ):
        with self.allocation() as (scope, root, reports, _):
            fixture.readonly_fixture(root)
            canary = scope / "canary"
            canary.mkdir(mode=0o500)
            identity = runner.cleanup_identity(canary.stat())
            (root / "outside").symlink_to(canary, target_is_directory=True)
            runner.cleanup_tooling(reports)
            self.assertFalse(root.exists())
            self.assertEqual(runner.cleanup_identity(canary.stat()), identity)
            changes = [
                event
                for event in self.events(reports)
                if event["event"] == "owner-directory-access"
            ]
            self.assertEqual(len(changes), 2)
            self.assertTrue(
                all(stat.S_ISDIR(event["identity"][4]) for event in changes)
            )
            self.assertEqual(self.events(reports)[-1]["event"], "complete")

    def test_actual_child_replacement_refuses_chmod_and_keeps_marker(self):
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
                    runner.cleanup_tooling(reports)
            self.assertEqual(
                runner.cleanup_identity((root / "preserved").stat()), before
            )
            self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0o500)
            self.assertTrue((root / "owner-control-sha").is_file())
            runner.cleanup_tooling(reports)
            self.assertFalse(root.exists())

    def test_simulated_foreign_uid_is_rejected_before_permission_change(self):
        with self.allocation() as (_, root, reports, _):
            node = root / "foreign"
            node.mkdir(mode=0o500)
            inode = node.stat().st_ino
            original = os.fstat

            def foreign(descriptor):
                value = original(descriptor)
                if value.st_ino == inode:
                    fields = list(value)
                    fields[4] = os.getuid() + 1
                    return os.stat_result(fields)
                return value

            with patch.object(runner.os, "fstat", side_effect=foreign):
                with self.assertRaisesRegex(RuntimeError, "identity/mount changed"):
                    runner.cleanup_tooling(reports)
            self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0o500)
            self.assertEqual(self.events(reports)[-1]["event"], "error")
            runner.cleanup_tooling(reports)

    def test_simulated_same_device_different_mount_rejects_before_chmod(self):
        with self.allocation() as (_, root, reports, _):
            node = root / "mount"
            node.mkdir(mode=0o500)
            inode = node.stat().st_ino
            original = runner.cleanup_mount_id

            def mount(descriptor):
                value = original(descriptor)
                return value + 1 if os.fstat(descriptor).st_ino == inode else value

            with patch.object(runner, "cleanup_mount_id", side_effect=mount):
                with self.assertRaisesRegex(RuntimeError, "identity/mount changed"):
                    runner.cleanup_tooling(reports)
            self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0o500)
            runner.cleanup_tooling(reports)

    def test_unreadable_directory_refuses_without_path_based_chmod(self):
        with self.allocation() as (_, root, reports, _):
            node = root / "unreadable"
            node.mkdir(mode=0)
            try:
                with self.assertRaises(PermissionError):
                    runner.cleanup_tooling(reports)
                self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0)
                self.assertTrue((root / "owner-control-sha").exists())
            finally:
                node.chmod(0o700)
            runner.cleanup_tooling(reports)

    def test_readonly_regular_file_hardlink_preserves_outside_data_and_mode(self):
        with self.allocation() as (scope, root, reports, _):
            canary = scope / "canary"
            canary.write_bytes(b"preserve file data")
            canary.chmod(0o400)
            os.link(canary, root / "hardlink")
            identity = runner.cleanup_identity(canary.stat())
            runner.cleanup_tooling(reports)
            self.assertEqual(canary.read_bytes(), b"preserve file data")
            self.assertEqual(runner.cleanup_identity(canary.stat()), identity)

    def test_complete_native_fixture_flow_without_mount_or_tool_setup(self):
        with self.allocation() as (scope, root, reports, ledger):
            runner.cleanup_tooling(reports)
            output = scope / "trident-source-only-99-1"

            def allocate(phase_reports, env, setup):
                root.mkdir(mode=0o700)
                (root / "owner-control-sha").write_text("control")
                current = dict(ledger, inode=root.stat().st_ino)
                (phase_reports / "tooling-allocation.json").write_text(
                    json.dumps(current)
                )
                setup.update(root=str(root), allocation=current)
                return True

            with patch.dict(
                os.environ,
                RUNNER_TEMP=str(scope),
                GITHUB_RUN_ID="99",
                GITHUB_RUN_ATTEMPT="1",
            ), patch.object(
                sys,
                "argv",
                ["fixture", "--source", str(scope), "--reports", str(output)],
            ), patch.object(
                runner, "allocate_tooling", side_effect=allocate
            ), patch.object(
                runner,
                "capture",
                side_effect=lambda source, *args: (
                    runner.CANDIDATE if args[-1] == "HEAD" else ""
                ),
            ):
                fixture.main()
            summary = json.loads((output / "summary.json").read_text())
            self.assertTrue(summary["verified"])
            self.assertEqual(set(summary["phases"]), set(fixture.PHASES))
            self.assertTrue(
                all(phase["status"] == "PASS" for phase in summary["phases"].values())
            )
            self.assertTrue(all(state["verified"] for state in summary["checkpoints"]))
            self.assertFalse(root.exists())


if __name__ == "__main__":
    unittest.main()
