"""Compare retained host state without detaching or unmounting anything."""

import re

PSEUDO_MOUNTS = {
    "/sys/kernel/debug": "debugfs",
    "/sys/kernel/debug/tracing": "tracefs",
}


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


def compare(before, after, *, disposable_1es=False, qemu_setup=None):
    old, new = before["mounts"], after["mounts"]
    added = {key: value for key, value in new.items() if key not in old}
    removed = {key: value for key, value in old.items() if key not in new}
    changed = {
        key: {"before": old[key], "after": new[key]}
        for key in old.keys() & new.keys()
        if old[key] != new[key]
    }
    recorded, unexpected, qemu_recorded = {}, {}, {}
    qemu_mounts = {
        key: value for key, value in added.items() if value["target"] == "/run/qemu"
    }
    for key, value in added.items():
        qemu_allowed = (
            disposable_1es
            and qemu_setup is not None
            and len(qemu_mounts) == 1
            and value["target"] == "/run/qemu"
            and value["fstype"] == value["source"] == "tmpfs"
            and value["root"] == "/"
            and {"nosuid", "nodev"} <= set(value["options"].split(","))
            and value["parent"] in new
            and not any(
                mount["target"] == "/run/qemu"
                for mount in qemu_setup["before"]["mounts"].values()
            )
            and key not in qemu_setup["before"]["mounts"]
            and qemu_setup["after"]["mounts"].get(key) == value
            and qemu_setup["unitEvidence"]["created"]
        )
        if qemu_allowed:
            qemu_recorded[key] = value
            continue
        allowed = (
            disposable_1es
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
        "qemuUnitEvidence": qemu_setup["unitEvidence"] if qemu_recorded else None,
        "qualification": (
            "Exact kernel pseudo-fs additions are evidence on the approved disposable "
            "1ES pool, not attribution, sandboxing or proof of eventual VM disposal"
        ),
    }
