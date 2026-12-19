"""Fresh-host checks, host-state deltas and cleanup of job-created host resources.

The runner is disposable, but its disposal was never verified, so a job checks
that it starts clean and proves it leaves no new mounts, loop devices,
containers or libvirt objects behind. Nothing here unmounts or detaches.
"""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import xml.etree.ElementTree as ET

from . import common

# Kernel pseudo-filesystems that Storm's tooling mounts on first use.
PSEUDO_MOUNTS = {
    "/sys/kernel/debug": "debugfs",
    "/sys/kernel/debug/tracing": "tracefs",
}
QEMU_MOUNT = "/run/qemu"
# Installing qemu on the Ubuntu runner enables this unit, which mounts /run/qemu.
QEMU_UNIT_CREATED = (
    "Created symlink /etc/systemd/system/multi-user.target.wants/run-qemu.mount"
    " -> /lib/systemd/system/run-qemu.mount."
)
VIRSH = ("sudo", "-n", "virsh", "-c", "qemu:///system")
UNDEFINE_FLAGS = (
    "--nvram",
    "--managed-save",
    "--snapshots-metadata",
    "--checkpoints-metadata",
)
LEFTOVER = re.compile(rf"(?:{common.JOB_PREFIX}|{common.DOCKER_PREFIX})-[0-9]+-[0-9]+")
COMMAND_SECONDS = 120


def capture(argv, check=True):
    process = subprocess.run(
        argv, capture_output=True, text=True, timeout=COMMAND_SECONDS
    )
    if check and process.returncode:
        raise RuntimeError(f"Host command failed: {argv[:6]} exit {process.returncode}")
    return process.stdout


def mountinfo(text):
    mounts = {}
    for line in text.splitlines():
        left, right = line.split(" - ", 1)
        fields, filesystem = left.split(), right.split()
        if len(fields) < 6 or len(filesystem) != 3 or fields[0] in mounts:
            raise ValueError("Invalid or duplicate mountinfo record")
        mounts[fields[0]] = {
            "parent": fields[1],
            "device": fields[2],
            "root": fields[3],
            "target": re.sub(
                r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4]
            ),
            "options": fields[5],
            "optional": fields[6:],
            "fstype": filesystem[0],
            "source": filesystem[1],
            "superOptions": filesystem[2],
        }
    if not mounts:
        raise ValueError("Empty mountinfo")
    return mounts


def snapshot(host=capture):
    loops = json.loads(
        host(["losetup", "--json", "--list", "--output", "NAME,BACK-FILE,RO,AUTOCLEAR"])
        or '{"loopdevices": []}'
    )
    return {
        "loops": loops["loopdevices"] or [],
        "mounts": mountinfo(Path("/proc/self/mountinfo").read_text()),
    }


def qemu_receipt(before, after, reports, record, expected_command):
    """Bind the /run/qemu mount to the package step that created it.

    record is the common.run() result for the install, logged in reports; the
    log must still have the recorded bytes and the command must be the approved one.
    """
    log = Path(reports) / record["log"]
    if (
        record["command"] != list(expected_command)
        or record["status"] != "PASS"
        or record["exitCode"] != 0
        or log.is_symlink()
        or common.digest(log) != record["logSha256"]
    ):
        raise RuntimeError("QEMU setup output differs from its recorded receipt")
    return {
        "before": before,
        "after": after,
        "unitEvidence": {
            "created": QEMU_UNIT_CREATED in log.read_text().splitlines(),
            "line": QEMU_UNIT_CREATED,
            "logSha256": record["logSha256"],
            "completed": record["completed"],
        },
    }


def compare(before, after, *, disposable=False, qemu=None):
    """PASS only if the only additions are evidenced pseudo-fs or /run/qemu mounts."""
    old, new = before["mounts"], after["mounts"]
    added = {key: value for key, value in new.items() if key not in old}
    removed = {key: value for key, value in old.items() if key not in new}
    changed = {
        key: {"before": old[key], "after": new[key]}
        for key in old.keys() & new.keys()
        if old[key] != new[key]
    }
    recorded, unexpected, qemu_recorded = {}, {}, {}
    qemu_mounts = [key for key, value in added.items() if value["target"] == QEMU_MOUNT]
    for key, value in added.items():
        if (
            disposable
            and qemu is not None
            and qemu_mounts == [key]
            and value["fstype"] == value["source"] == "tmpfs"
            and value["root"] == "/"
            and {"nosuid", "nodev"} <= set(value["options"].split(","))
            and value["parent"] in new
            and not any(
                mount["target"] == QEMU_MOUNT
                for mount in qemu["before"]["mounts"].values()
            )
            and key not in qemu["before"]["mounts"]
            and qemu["after"]["mounts"].get(key) == value
            and qemu["unitEvidence"]["created"]
        ):
            qemu_recorded[key] = value
            continue
        allowed = (
            disposable
            and PSEUDO_MOUNTS.get(value["target"]) == value["fstype"]
            and value["source"] == value["fstype"]
            and value["root"] == "/"
            and value["parent"] in new
        )
        (recorded if allowed else unexpected)[key] = value
    loop_changed = sorted(before["loops"], key=str) != sorted(after["loops"], key=str)
    return {
        "status": (
            "FAIL" if loop_changed or removed or changed or unexpected else "PASS"
        ),
        "loopChanged": loop_changed,
        "removed": removed,
        "changed": changed,
        "unexpectedAdded": unexpected,
        "recordedKernelPseudoFsAdded": recorded,
        "recordedQemuRuntimeAdded": qemu_recorded,
        "qemuUnitEvidence": qemu["unitEvidence"] if qemu_recorded else None,
    }


def libvirt_inventory(host=capture):
    def names(*argv):
        return sorted(
            line.strip() for line in host([*VIRSH, *argv]).splitlines() if line.strip()
        )

    return {
        "domain": names("list", "--all", "--name"),
        "pool": names("pool-list", "--all", "--name"),
        "network": names("net-list", "--all", "--name"),
    }


def fresh_host_problems(inventory, containers=(), fixed_paths=(), data_disk=None):
    """Everything that shows an earlier job left state behind; empty means fresh."""
    data_disk = common.DATA_DISK if data_disk is None else data_disk
    problems = []
    if inventory["domain"]:
        problems.append(f"libvirt domains present: {inventory['domain']}")
    if set(inventory["pool"]) - {"default"}:
        problems.append(f"libvirt pools present: {inventory['pool']}")
    if set(inventory["network"]) - {"default"}:
        problems.append(f"libvirt networks present: {inventory['network']}")
    if containers:
        problems.append(f"containers present: {sorted(containers)}")
    for path in map(Path, fixed_paths):
        if path.exists() or path.is_symlink():
            problems.append(f"fixed path exists: {path}")
    if data_disk.is_dir():
        leftovers = sorted(
            p.name for p in data_disk.iterdir() if LEFTOVER.fullmatch(p.name)
        )
        if leftovers:
            problems.append(f"job roots from earlier runs: {leftovers}")
    return problems


def containers(host=capture):
    return set(host(["docker", "ps", "-aq", "--no-trunc"]).split())


def reap_containers(before, host=capture):
    """Remove containers created since before, such as Storm's docker run --rm
    Image Customizer containers that survive a killed run."""
    created = sorted(containers(host) - set(before))
    for container in created:
        host(["docker", "rm", "-f", container], check=False)
    if containers(host) != set(before):
        raise RuntimeError("Job-created containers remain after cleanup")
    return created


def reap_libvirt(before, owned_root, host=capture, network_prefix=None):
    """Remove libvirt objects created since before.

    Pools must have targets under owned_root, and networks must be named with
    network_prefix; anything else created during the job fails cleanup.
    """
    owned = Path(owned_root).resolve()
    current = libvirt_inventory(host)
    created = {
        kind: sorted(set(current[kind]) - set(before[kind]))
        for kind in ("domain", "pool", "network")
    }
    foreign = [
        name
        for name in created["network"]
        if not network_prefix or not name.startswith(network_prefix)
    ]
    if foreign:
        raise RuntimeError(
            f"Unowned libvirt networks appeared during the job: {foreign}"
        )
    for domain in created["domain"]:
        host([*VIRSH, "destroy", domain], check=False)
        # A transient domain is gone once destroyed.
        if domain in libvirt_inventory(host)["domain"]:
            host([*VIRSH, "undefine", *UNDEFINE_FLAGS, domain])
    for pool in created["pool"]:
        target = ET.fromstring(host([*VIRSH, "pool-dumpxml", pool])).findtext(
            "target/path"
        )
        if not target or owned not in Path(target).resolve().parents:
            raise RuntimeError(f"Unowned libvirt pool appeared during the job: {pool}")
        host([*VIRSH, "pool-destroy", pool], check=False)
        host([*VIRSH, "pool-undefine", pool])
    for network in created["network"]:
        host([*VIRSH, "net-destroy", network], check=False)
        host([*VIRSH, "net-undefine", network])
    after = libvirt_inventory(host)
    if after != before:
        raise RuntimeError(f"Libvirt inventory differs after cleanup: {after}")
    return {kind + "s": names for kind, names in created.items()}


def remove_fixed_file(path, host=capture, keep=None):
    """Remove a fixed root-owned regular file a tool writes (for example /tmp/*.log).

    keep, if given, first receives a copy owned by the job user, so it can be
    published.
    """
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return False
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
        raise RuntimeError(f"Fixed path is not a root-owned regular file: {path}")
    if keep is not None:
        host(["sudo", "-n", "cp", "--no-dereference", "--", str(path), str(keep)])
        host(["sudo", "-n", "chown", f"{os.getuid()}:{os.getgid()}", "--", str(keep)])
    host(["sudo", "-n", "rm", "-f", "--", str(path)])
    return True
