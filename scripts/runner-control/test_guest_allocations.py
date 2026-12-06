"""Mocked Unix metadata tests; these do not exercise a Linux host."""

import json
import stat
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import guest_allocations as observer

NAMESPACE = "trident-b2-" + "0" * 32
POOL = f"/var/lib/libvirt/{NAMESPACE}"
NVRAM = f"/var/lib/{NAMESPACE}-nvram"
STORAGE_DIRECTORY = "/mnt/storage/trident-functional-47474429961-1/guest-storage"


def metadata(mode=stat.S_IFREG, inode=20, size=16 * 1024**3, blocks=8):
    return SimpleNamespace(
        st_mode=mode | 0o600,
        st_dev=7,
        st_ino=inode,
        st_size=size,
        st_blocks=blocks,
    )


class GuestAllocationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        # Supply Unix flags on Windows only for testing mocked calls.
        for name, value in (
            ("O_DIRECTORY", 65536),
            ("O_NOFOLLOW", 131072),
            ("O_NONBLOCK", 2048),
        ):
            stack.enter_context(patch.object(observer.os, name, value, create=True))
        self.directory = metadata(stat.S_IFDIR, inode=10)
        self.file = metadata()
        self.pool_path, self.nvram_path = POOL, NVRAM
        self.pool_parent_fd, self.nvram_parent_fd = 4, 3
        self.parents = {
            ("var", 1): (2, metadata(stat.S_IFDIR, inode=2)),
            ("lib", 2): (3, metadata(stat.S_IFDIR, inode=3)),
            ("libvirt", 3): (4, metadata(stat.S_IFDIR, inode=4)),
        }
        self.path_stat = MagicMock()
        self.path_stat.side_effect = lambda path: (
            self.directory if path == POOL else self.absent(path)
        )
        self.open = stack.enter_context(
            patch.object(observer.os, "open", side_effect=self.open_entry)
        )
        self.fstat = stack.enter_context(patch.object(observer.os, "fstat"))
        self.fstat.side_effect = self.fd_metadata
        self.stat = MagicMock(return_value=self.file)
        stack.enter_context(
            patch.object(observer.os, "stat", side_effect=self.stat_entry)
        )
        self.close = stack.enter_context(patch.object(observer.os, "close"))
        self.scandir = stack.enter_context(patch.object(observer.os, "scandir"))
        self.set_entries(["disk.qcow2"])
        self.statvfs = stack.enter_context(
            patch.object(
                observer.os,
                "statvfs",
                create=True,
                return_value=SimpleNamespace(
                    f_blocks=1000, f_bfree=100, f_bavail=80, f_frsize=4096
                ),
            )
        )

    def open_entry(self, name, flags, *, dir_fd=None):
        if name == "/":
            return 1
        if (name, dir_fd) in self.parents:
            return self.parents[(name, dir_fd)][0]
        if name == NAMESPACE and dir_fd == self.pool_parent_fd:
            return 100
        if name == NAMESPACE + "-nvram" and dir_fd == self.nvram_parent_fd:
            return 200
        return 101

    def fd_metadata(self, fd):
        if fd in (100, 200):
            return self.directory
        if fd == 1:
            return metadata(stat.S_IFDIR, inode=1)
        for parent_fd, value in self.parents.values():
            if fd == parent_fd:
                return value
        return self.file

    def stat_entry(self, name, *, dir_fd, follow_symlinks):
        self.assertFalse(follow_symlinks)
        if (name, dir_fd) in self.parents:
            return self.parents[(name, dir_fd)][1]
        if name == NAMESPACE and dir_fd == self.pool_parent_fd:
            return self.path_stat(self.pool_path)
        if name == NAMESPACE + "-nvram" and dir_fd == self.nvram_parent_fd:
            return self.path_stat(self.nvram_path)
        return self.stat(name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    @staticmethod
    def absent(path):
        raise FileNotFoundError(2, "No such file or directory", path)

    def set_entries(self, names):
        iterator = MagicMock()
        iterator.__enter__.return_value = iter(
            SimpleNamespace(name=name) for name in names
        )
        self.scandir.return_value = iterator

    def test_allocated_bytes_are_not_apparent_disk_capacity(self):
        result = observer.sample(NAMESPACE)
        pool = result["paths"]["libvirt"]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(pool["apparent_bytes"], 16 * 1024**3)
        self.assertEqual(pool["allocated_bytes"], 4096)
        self.assertEqual(pool["sparse_file_bytes"], 16 * 1024**3 - 4096)
        self.assertEqual(pool["files"][0]["st_dev"], 7)
        self.assertEqual(pool["files"][0]["inode"], 20)
        self.assertEqual(result["root_filesystem"]["available_bytes"], 80 * 4096)
        self.statvfs.assert_called_once_with("/")
        self.assertEqual(
            set(call.args[0] for call in self.path_stat.call_args_list), {POOL, NVRAM}
        )
        json.dumps(result)

    def test_exact_entry_limit_succeeds(self):
        self.set_entries([f"disk-{i}" for i in range(observer.MAX_ENTRIES)])
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["status"], "ok")
        self.assertEqual(pool["entries_observed"], observer.MAX_ENTRIES)
        self.assertFalse(pool["truncated"])

    def test_entry_limit_failure_is_explicit_and_bounded(self):
        self.set_entries([f"disk-{i}" for i in range(observer.MAX_ENTRIES + 10)])
        result = observer.sample(NAMESPACE)
        pool = result["paths"]["libvirt"]
        self.assertEqual(result["status"], "error")
        self.assertEqual(pool["error"]["code"], "entry_limit_exceeded")
        self.assertTrue(pool["truncated"])
        self.assertEqual(pool["entries_observed"], observer.MAX_ENTRIES + 1)
        self.assertEqual(self.stat.call_count, observer.MAX_ENTRIES * 2)
        self.assertIsNone(pool["allocated_bytes"])

    def test_file_symlink_is_not_opened(self):
        self.stat.return_value = metadata(stat.S_IFLNK)
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "symlink_rejected")
        self.open.assert_any_call(
            NAMESPACE,
            observer.os.O_RDONLY | observer.os.O_DIRECTORY | observer.os.O_NOFOLLOW,
            dir_fd=4,
        )
        self.assertFalse(
            any(call.args[0] == "disk.qcow2" for call in self.open.call_args_list)
        )

    def test_owned_directory_symlink_is_not_opened(self):
        self.directory = metadata(stat.S_IFLNK)
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "symlink_rejected")
        self.assertFalse(
            any(call.args[0] == NAMESPACE for call in self.open.call_args_list)
        )
        self.scandir.assert_not_called()

    def test_absent_paths_are_not_reported_as_zero_allocations(self):
        self.path_stat.side_effect = self.absent
        result = observer.sample(NAMESPACE)
        self.assertEqual(result["status"], "ok")
        for item in result["paths"].values():
            self.assertEqual(item["status"], "absent")
            self.assertIsNone(item["allocated_bytes"])
        self.scandir.assert_not_called()

    def test_invalid_namespace_rejected_before_io(self):
        for namespace in (
            None,
            "",
            NAMESPACE + "\n",
            NAMESPACE.upper(),
            NAMESPACE + "/../other",
            "trident-b2-" + "g" * 32,
            "trident-b2-" + "0" * 31,
        ):
            with self.subTest(namespace=namespace), self.assertRaises(ValueError):
                observer.sample(namespace)
        self.path_stat.assert_not_called()
        self.open.assert_not_called()
        self.statvfs.assert_not_called()

    def test_permission_and_io_failures_are_not_success_or_zero(self):
        for error in (
            PermissionError(13, "Permission denied"),
            OSError(5, "I/O error"),
        ):
            with self.subTest(error=error):
                self.set_entries(["disk.qcow2"])
                self.stat.side_effect = error
                pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
                self.assertEqual(pool["status"], "error")
                self.assertEqual(pool["error"]["errno"], error.errno)
                self.assertIsNone(pool["allocated_bytes"])

    def test_nvram_path_is_measured_with_the_same_flat_scope(self):
        self.path_stat.side_effect = lambda path: self.directory
        self.scandir.side_effect = lambda fd: self.fresh_entries()
        result = observer.sample(NAMESPACE)
        self.assertEqual(result["paths"]["nvram"]["allocated_bytes"], 4096)
        self.assertEqual(
            set(call.args[0] for call in self.path_stat.call_args_list), {POOL, NVRAM}
        )

    @staticmethod
    def fresh_entries():
        iterator = MagicMock()
        iterator.__enter__.return_value = iter([SimpleNamespace(name="guest.fd")])
        return iterator

    def test_non_regular_entry_is_rejected_without_recursion_or_open(self):
        self.stat.return_value = metadata(stat.S_IFDIR)
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "non_regular_entry")
        self.assertFalse(
            any(call.args[0] == "disk.qcow2" for call in self.open.call_args_list)
        )
        self.assertEqual(self.scandir.call_count, 1)

    def test_missing_file_after_directory_open_is_an_error_not_absence(self):
        self.stat.side_effect = FileNotFoundError(2, "Entry disappeared")
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["status"], "error")
        self.assertEqual(pool["error"]["errno"], 2)
        self.assertIsNone(pool["allocated_bytes"])

    def test_missing_block_metadata_is_an_error_not_apparent_size_fallback(self):
        del self.file.st_blocks
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["status"], "error")
        self.assertEqual(pool["error"]["code"], "AttributeError")
        self.assertIsNone(pool["allocated_bytes"])

    def test_directory_close_io_failure_is_explicit(self):
        self.close.side_effect = lambda fd: (
            self.raise_io_error() if fd == 100 else None
        )
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["status"], "error")
        self.assertEqual(pool["error"]["errno"], 5)
        self.assertIsNone(pool["allocated_bytes"])

    @staticmethod
    def raise_io_error():
        raise OSError(5, "I/O error")

    def test_root_statvfs_failure_is_explicit(self):
        self.statvfs.side_effect = OSError(5, "I/O error")
        result = observer.sample(NAMESPACE)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["root_filesystem"]["error"]["errno"], 5)
        self.assertNotIn("available_bytes", result["root_filesystem"])

    def test_file_replacement_between_lstat_and_open_is_rejected(self):
        self.fstat.side_effect = lambda fd: (
            metadata(inode=21) if fd == 101 else self.fd_metadata(fd)
        )
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "entry_changed")
        self.assertIsNone(pool["allocated_bytes"])
        self.close.assert_any_call(101)

    def test_file_replacement_after_open_is_rejected(self):
        self.stat.side_effect = [self.file, metadata(inode=21)]
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "entry_changed")

    def test_owned_directory_replacement_during_scan_is_rejected(self):
        self.path_stat.side_effect = [
            self.directory,
            metadata(stat.S_IFDIR, inode=11),
            FileNotFoundError(),
        ]
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "entry_changed")
        self.assertIsNone(pool["allocated_bytes"])

    def test_ancestor_symlinks_are_rejected_before_owned_directory_open(self):
        for key in self.parents:
            with self.subTest(component=key[0]):
                original = self.parents[key]
                self.parents[key] = (original[0], metadata(stat.S_IFLNK))
                self.open.reset_mock()
                pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
                self.assertEqual(pool["error"]["code"], "symlink_rejected")
                self.assertIsNone(pool["allocated_bytes"])
                self.assertFalse(
                    any(call.args[0] == NAMESPACE for call in self.open.call_args_list)
                )
                self.parents[key] = original
        self.scandir.assert_not_called()

    def test_ancestor_replacement_between_stat_and_open_is_rejected(self):
        self.fstat.side_effect = lambda fd: (
            metadata(stat.S_IFDIR, inode=44) if fd == 4 else self.fd_metadata(fd)
        )
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "entry_changed")
        self.scandir.assert_not_called()
        self.close.assert_any_call(4)

    def test_ancestor_replacement_during_scan_is_rejected(self):
        def replace_ancestor():
            self.parents[("libvirt", 3)] = (4, metadata(stat.S_IFDIR, inode=44))
            return iter([SimpleNamespace(name="disk.qcow2")])

        self.scandir.return_value.__enter__.side_effect = replace_ancestor
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["error"]["code"], "entry_changed")
        self.assertIsNone(pool["allocated_bytes"])
        self.close.assert_any_call(4)

    def test_parent_descriptors_remain_open_through_file_measurement(self):
        def inspect_file(*args, **kwargs):
            self.close.assert_not_called()
            return self.file

        self.stat.side_effect = inspect_file
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["status"], "ok")
        flags = observer.os.O_RDONLY | observer.os.O_DIRECTORY | observer.os.O_NOFOLLOW
        for name, parent_fd in (("var", 1), ("lib", 2), ("libvirt", 3), (NAMESPACE, 4)):
            self.open.assert_any_call(name, flags, dir_fd=parent_fd)
        for fd in (1, 2, 3, 4, 100):
            self.close.assert_any_call(fd)

    def test_ancestor_replacement_cannot_turn_error_into_absence(self):
        def disappear(path):
            self.parents[("libvirt", 3)] = (4, metadata(stat.S_IFDIR, inode=44))
            self.absent(path)

        self.path_stat.side_effect = disappear
        pool = observer.sample(NAMESPACE)["paths"]["libvirt"]
        self.assertEqual(pool["status"], "error")
        self.assertEqual(pool["error"]["code"], "entry_changed")

    def configure_data_tree(self):
        self.parents = {
            ("mnt", 1): (2, metadata(stat.S_IFDIR, inode=2)),
            ("storage", 2): (3, metadata(stat.S_IFDIR, inode=3)),
            (STORAGE_DIRECTORY.split("/")[3], 3): (
                4,
                metadata(stat.S_IFDIR, inode=4),
            ),
            ("guest-storage", 4): (5, metadata(stat.S_IFDIR, inode=5)),
        }
        self.pool_parent_fd = self.nvram_parent_fd = 5
        self.pool_path = f"{STORAGE_DIRECTORY}/{NAMESPACE}"
        self.nvram_path = f"{STORAGE_DIRECTORY}/{NAMESPACE}-nvram"
        self.path_stat.side_effect = lambda path: self.directory
        self.scandir.side_effect = lambda fd: self.fresh_entries()

    def test_selected_storage_paths_keep_actual_root_statvfs_and_file_device(self):
        self.configure_data_tree()
        self.file.st_dev = 99
        result = observer.sample(NAMESPACE, storage_directory=STORAGE_DIRECTORY)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["paths"]["libvirt"]["path"], self.pool_path)
        self.assertEqual(result["paths"]["nvram"]["path"], self.nvram_path)
        self.assertEqual(
            set(call.args[0] for call in self.path_stat.call_args_list),
            {self.pool_path, self.nvram_path},
        )
        self.assertEqual(result["paths"]["libvirt"]["files"][0]["st_dev"], 99)
        self.assertEqual(result["paths"]["nvram"]["files"][0]["st_dev"], 99)
        self.assertEqual(result["paths"]["libvirt"]["allocated_bytes"], 4096)
        self.statvfs.assert_called_once_with("/")
        self.assertFalse(
            any(call.args[0] == "var" for call in self.open.call_args_list)
        )
        json.dumps(result)

    def test_b3_storage_matches_run_attempt_and_preserves_physical_measurement(self):
        namespace = "trident-b3-47592455676-1-ci-base-vm-host"
        storage = "/mnt/storage/trident-e2e-47592455676-1/guest-storage"
        with (
            patch(__name__ + ".NAMESPACE", namespace),
            patch(__name__ + ".STORAGE_DIRECTORY", storage),
        ):
            self.configure_data_tree()
            self.file.st_dev = 99
            result = observer.sample(namespace, storage)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["paths"]["libvirt"]["path"], self.pool_path)
        self.assertEqual(result["paths"]["libvirt"]["files"][0]["st_dev"], 99)
        self.statvfs.assert_called_once_with("/")

    def test_b3_wrong_run_attempt_or_legacy_root_is_rejected_before_io(self):
        namespace = "trident-b3-47592455676-1-ci-base-vm-host"
        for storage in (
            None,
            "/mnt/storage/trident-e2e-47592455676-2/guest-storage",
            "/mnt/storage/trident-e2e-47592455677-1/guest-storage",
            "/mnt/storage/trident-functional-47592455676-1/guest-storage",
        ):
            with self.subTest(storage=storage), self.assertRaises(ValueError):
                observer.sample(namespace, storage)
        self.open.assert_not_called()
        self.statvfs.assert_not_called()

    def test_invalid_storage_directory_is_rejected_before_io(self):
        for base in (
            "",
            123,
            "/var/lib/libvirt",
            "/mnt/storage/other/guest-storage",
            "/mnt/storage/trident-functional-1-x/guest-storage",
            "/mnt/storage/trident-functional-1-2/other",
            STORAGE_DIRECTORY + "/",
            STORAGE_DIRECTORY + "\n",
            STORAGE_DIRECTORY + "/../guest-storage",
            STORAGE_DIRECTORY.replace("/storage/", "/storage/../storage/"),
            STORAGE_DIRECTORY.replace("/storage/", "/storage//"),
            STORAGE_DIRECTORY.replace("/mnt/", "mnt/"),
        ):
            with self.subTest(base=base), self.assertRaises(ValueError):
                observer.sample(NAMESPACE, base)
        self.open.assert_not_called()
        self.path_stat.assert_not_called()
        self.statvfs.assert_not_called()

    def test_data_tree_ancestor_symlink_is_rejected(self):
        self.configure_data_tree()
        self.parents[("guest-storage", 4)] = (5, metadata(stat.S_IFLNK))
        result = observer.sample(NAMESPACE, STORAGE_DIRECTORY)
        self.assertEqual(result["status"], "error")
        for item in result["paths"].values():
            self.assertEqual(item["error"]["code"], "symlink_rejected")
            self.assertIsNone(item["allocated_bytes"])
        self.scandir.assert_not_called()
        self.assertFalse(
            any(
                call.args[0] in (NAMESPACE, NAMESPACE + "-nvram")
                for call in self.open.call_args_list
            )
        )

    def test_data_tree_ancestor_replacement_during_scan_is_rejected(self):
        self.configure_data_tree()
        iterator = MagicMock()

        def replace_ancestor():
            self.parents[("guest-storage", 4)] = (5, metadata(stat.S_IFDIR, inode=55))
            return iter([SimpleNamespace(name="disk.qcow2")])

        iterator.__enter__.side_effect = replace_ancestor
        self.scandir.side_effect = None
        self.scandir.return_value = iterator
        result = observer.sample(NAMESPACE, STORAGE_DIRECTORY)
        self.assertEqual(result["paths"]["libvirt"]["error"]["code"], "entry_changed")
        self.assertIsNone(result["paths"]["libvirt"]["allocated_bytes"])


if __name__ == "__main__":
    unittest.main()
