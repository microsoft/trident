import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import common, hostguard

ROOT_MOUNT = "1 0 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
QEMU_MOUNT = "2 1 0:45 / /run/qemu rw,nosuid,nodev,relatime - tmpfs tmpfs rw,mode=755\n"
INSTALL = ["sudo", "-n", "apt-get", "-y", "install", "qemu-kvm"]


class FakeHost:
    """Records argv and answers docker/virsh queries from mutable state."""

    def __init__(self, containers=(), domains=(), pools=("default",), targets=None):
        self.containers = set(containers)
        self.domains, self.pools = set(domains), set(pools)
        self.networks, self.transient = {"default"}, set()
        self.targets = targets or {}
        self.calls = []

    def __call__(self, argv, check=True):
        self.calls.append(argv)
        command = argv[len(hostguard.VIRSH) :] if argv[:2] == ["sudo", "-n"] else argv
        if argv[:2] == ["docker", "ps"]:
            return "\n".join(sorted(self.containers))
        if argv[:2] == ["docker", "rm"]:
            self.containers.discard(argv[-1])
        elif command[:1] == ["list"]:
            return "\n".join(sorted(self.domains))
        elif command[:1] == ["pool-list"]:
            return "\n".join(sorted(self.pools))
        elif command[:1] == ["net-list"]:
            return "\n".join(sorted(self.networks))
        elif command[:1] == ["destroy"] and command[-1] in self.transient:
            self.domains.discard(command[-1])
        elif command[:1] == ["undefine"]:
            if command[-1] not in self.domains:
                raise RuntimeError("no such domain")
            self.domains.discard(command[-1])
        elif command[:1] == ["net-undefine"]:
            self.networks.discard(command[-1])
        elif command[:1] == ["pool-undefine"]:
            self.pools.discard(command[-1])
        elif command[:1] == ["pool-dumpxml"]:
            return f"<pool><target><path>{self.targets[command[-1]]}</path></target></pool>"
        return ""


class HostGuardTests(unittest.TestCase):
    def receipt_fixture(self, reports, output=hostguard.QEMU_UNIT_CREATED + "\n"):
        (reports / "packages.log").write_text(output)
        record = {
            "command": INSTALL,
            "status": "PASS",
            "exitCode": 0,
            "log": "packages.log",
            "logSha256": common.digest(reports / "packages.log"),
            "completed": "2026-12-10T05:54:15+00:00",
        }
        before = {"loops": [], "mounts": hostguard.mountinfo(ROOT_MOUNT)}
        after = {"loops": [], "mounts": hostguard.mountinfo(ROOT_MOUNT + QEMU_MOUNT)}
        return record, before, after

    def test_qemu_mount_needs_exact_package_evidence_and_no_other_delta(self):
        for mode in (
            "allowed",
            "wrong-fstype",
            "missing-nosuid",
            "missing-unit-evidence",
            "extra-mount",
            "changed-mount",
            "removed-mount",
            "loop-change",
            "existed-before-step",
            "missing-receipt",
            "not-disposable",
            "replaced-after-step",
            "duplicate-qemu-mount",
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                reports = Path(directory)
                output = (
                    "No unit created\n"
                    if mode == "missing-unit-evidence"
                    else hostguard.QEMU_UNIT_CREATED + "\n"
                )
                record, before, after = self.receipt_fixture(reports, output)
                step_before = copy.deepcopy(
                    after if mode == "existed-before-step" else before
                )
                receipt = hostguard.qemu_receipt(
                    step_before, copy.deepcopy(after), reports, record, INSTALL
                )
                mounts = after["mounts"]
                if mode == "wrong-fstype":
                    mounts["2"]["fstype"] = "ext4"
                elif mode == "missing-nosuid":
                    mounts["2"]["options"] = "rw,nodev"
                elif mode == "extra-mount":
                    mounts["3"] = {**mounts["2"], "target": "/unapproved"}
                elif mode == "changed-mount":
                    mounts["1"]["source"] = "/dev/foreign"
                elif mode == "removed-mount":
                    mounts.pop("1")
                elif mode == "loop-change":
                    after["loops"] = [{"name": "/dev/loop9"}]
                elif mode == "missing-receipt":
                    receipt = None
                elif mode == "replaced-after-step":
                    mounts["2"]["device"] = "0:99"
                elif mode == "duplicate-qemu-mount":
                    mounts["3"] = copy.deepcopy(mounts["2"])
                comparison = hostguard.compare(
                    before, after, disposable=mode != "not-disposable", qemu=receipt
                )
                self.assertEqual(
                    comparison["status"], "PASS" if mode == "allowed" else "FAIL"
                )
                if mode == "allowed":
                    self.assertEqual(
                        comparison["recordedQemuRuntimeAdded"], {"2": mounts["2"]}
                    )

    def test_debugfs_and_tracefs_are_allowed_only_on_disposable_hosts(self):
        debug = (
            "3 1 0:7 / /sys/kernel/debug rw - debugfs debugfs rw\n"
            "4 3 0:8 / /sys/kernel/debug/tracing rw - tracefs tracefs rw\n"
        )
        before = {"loops": [], "mounts": hostguard.mountinfo(ROOT_MOUNT)}
        after = {"loops": [], "mounts": hostguard.mountinfo(ROOT_MOUNT + debug)}
        self.assertEqual(
            hostguard.compare(before, after, disposable=True)["status"], "PASS"
        )
        self.assertEqual(hostguard.compare(before, after)["status"], "FAIL")

    def test_qemu_receipt_rejects_changed_bytes_or_command(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            record, before, after = self.receipt_fixture(reports)
            with self.assertRaisesRegex(RuntimeError, "receipt"):
                hostguard.qemu_receipt(before, after, reports, record, INSTALL + ["x"])
            (reports / "packages.log").write_text("Different bytes\n")
            with self.assertRaisesRegex(RuntimeError, "receipt"):
                hostguard.qemu_receipt(before, after, reports, record, INSTALL)

    def test_fresh_host_reports_every_leftover(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            (data / "trident-agent-5-1").mkdir()
            (data / "trident-docker-data-5-1").mkdir()
            (data / "unrelated").mkdir()
            fixed = data / "serial.log"
            fixed.write_text("old")
            inventory = {
                "domain": ["vm"],
                "pool": ["default", "old"],
                "network": ["default", "old-net"],
            }
            problems = hostguard.fresh_host_problems(
                inventory, {"abc"}, [fixed], data_disk=data
            )
            self.assertEqual(len(problems), 6)
            self.assertIn("trident-agent-5-1", problems[-1])
            self.assertNotIn("unrelated", problems[-1])
            clean = {"domain": [], "pool": ["default"], "network": ["default"]}
            self.assertEqual(
                hostguard.fresh_host_problems(clean, data_disk=data / "unrelated"), []
            )

    def test_reap_containers_removes_only_job_created_ones(self):
        host = FakeHost(containers={"old"})
        before = hostguard.containers(host)
        host.containers |= {"new1", "new2"}
        self.assertEqual(hostguard.reap_containers(before, host), ["new1", "new2"])
        self.assertEqual(host.containers, {"old"})
        removed = [argv[-1] for argv in host.calls if argv[:2] == ["docker", "rm"]]
        self.assertEqual(removed, ["new1", "new2"])
        stuck = FakeHost(containers={"old"})
        stuck.containers.add("new")
        stuck_rm = stuck.__call__

        def ignore_rm(argv, check=True):
            return "" if argv[:2] == ["docker", "rm"] else stuck_rm(argv, check)

        with self.assertRaisesRegex(RuntimeError, "remain"):
            hostguard.reap_containers({"old"}, ignore_rm)

    def test_reap_libvirt_removes_owned_pool_and_refuses_foreign_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            owned = Path(directory) / "job"
            (owned / "guest-storage/pool").mkdir(parents=True)
            host = FakeHost()
            before = hostguard.libvirt_inventory(host)
            host.domains |= {"trident-vm", "transient-vm"}
            host.transient.add("transient-vm")
            host.pools.add("job-pool")
            host.targets["job-pool"] = owned / "guest-storage/pool"
            host.networks.add("agent-7-net")
            result = hostguard.reap_libvirt(
                before, owned, host, network_prefix="agent-7-"
            )
            self.assertEqual(
                result,
                {
                    "domains": ["transient-vm", "trident-vm"],
                    "pools": ["job-pool"],
                    "networks": ["agent-7-net"],
                },
            )
            self.assertEqual(hostguard.libvirt_inventory(host), before)
            undefine = [argv for argv in host.calls if "undefine" in argv]
            self.assertEqual([argv[-1] for argv in undefine], ["trident-vm"])
            self.assertIn("--snapshots-metadata", undefine[0])
            host.pools.add("foreign")
            host.targets["foreign"] = Path(directory) / "elsewhere"
            with self.assertRaisesRegex(RuntimeError, "Unowned libvirt pool"):
                hostguard.reap_libvirt(before, owned, host)
            self.assertIn("foreign", host.pools)
            host.pools.discard("foreign")
            host.networks.add("someone-else")
            with self.assertRaisesRegex(RuntimeError, "Unowned libvirt networks"):
                hostguard.reap_libvirt(before, owned, host, network_prefix="agent-7-")
            self.assertIn("someone-else", host.networks)

    def test_remove_fixed_file_refuses_symlink_and_copies_first(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            link = root / "serial.log"
            link.symlink_to(root / "target")
            host = FakeHost()
            with self.assertRaisesRegex(RuntimeError, "not a root-owned regular file"):
                hostguard.remove_fixed_file(link, host)
            self.assertEqual(host.calls, [])
            link.unlink()
            link.write_text("serial")
            with self.assertRaisesRegex(RuntimeError, "root-owned"):
                hostguard.remove_fixed_file(link, host)
            real_lstat = Path.lstat

            def root_owned(path):
                value = real_lstat(path)
                return os.stat_result((*value[:4], 0, *value[5:]))

            with patch.object(Path, "lstat", root_owned):
                self.assertTrue(
                    hostguard.remove_fixed_file(link, host, keep=root / "kept")
                )
            self.assertEqual([argv[2] for argv in host.calls], ["cp", "chown", "rm"])
            self.assertIn("--no-dereference", host.calls[0])
            self.assertFalse(hostguard.remove_fixed_file(root / "absent", host))

    def test_snapshot_reads_loops_and_live_mountinfo(self):
        loops = {"loopdevices": [{"name": "/dev/loop0", "back-file": "/x"}]}
        current = hostguard.snapshot(lambda argv: json.dumps(loops))
        self.assertEqual(current["loops"], loops["loopdevices"])
        self.assertIn("/", {mount["target"] for mount in current["mounts"].values()})
        self.assertEqual(hostguard.snapshot(lambda argv: "")["loops"], [])

    def test_mountinfo_decodes_octal_and_rejects_duplicates(self):
        mounts = hostguard.mountinfo("5 1 0:9 / /mnt/a\\040b rw - tmpfs tmpfs rw\n")
        self.assertEqual(mounts["5"]["target"], "/mnt/a b")
        with self.assertRaises(ValueError):
            hostguard.mountinfo(ROOT_MOUNT + ROOT_MOUNT)
        self.assertEqual(json.loads(json.dumps(mounts)), mounts)


if __name__ == "__main__":
    unittest.main()
