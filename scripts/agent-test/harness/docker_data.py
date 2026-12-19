"""Per-job Docker data-root on the data disk, restored before it is deleted.

The runner's root disk has about 14 GB free and image builds need 32 GB, so a
job points Docker's data-root at its own directory on the data disk. The
original daemon.json bytes and mode, or its absence, are restored exactly.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess

from . import common

CONFIG = Path("/etc/docker/daemon.json")
MIN_FREE = 32 * 1024**3
MAX_CONFIG = 128 * 1024
COMMAND_SECONDS = 120


def digest(value):
    return hashlib.sha256(value).hexdigest()


def snapshot():
    if not CONFIG.exists() and not CONFIG.is_symlink():
        return None
    metadata = CONFIG.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or metadata.st_size > MAX_CONFIG
        or CONFIG.resolve(strict=True) != CONFIG
    ):
        raise RuntimeError("Docker configuration is not a bounded canonical root file")
    return {
        "sha256": digest(CONFIG.read_bytes()),
        "identity": list(common.cleanup_identity(metadata)),
    }


def replace_config(content, expected, mode):
    if snapshot() != expected:
        raise RuntimeError("Docker configuration changed concurrently")
    if CONFIG.parent.resolve(strict=True) != CONFIG.parent:
        raise RuntimeError("Docker configuration parent is not canonical")
    metadata = CONFIG.parent.stat()
    if metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise RuntimeError("Docker configuration parent is not root-controlled")
    run, attempt, _ = common.run_identity()
    # Unique per write, so a file left by an interrupted run cannot block a retry.
    temporary = CONFIG.parent / f".trident-{run}-{attempt}-{secrets.token_hex(8)}"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if snapshot() != expected:
            raise RuntimeError("Docker configuration changed before atomic replacement")
        os.replace(temporary, CONFIG)
    finally:
        if temporary.exists():
            temporary.unlink()


class Transaction:
    def __init__(self, reports):
        self.reports = reports
        self.root = common.allocation_root(docker_tree=True)
        self.state_path = self.root / "transaction.json"
        self.result = {"commands": [], "status": "RUNNING"}
        self.state = {}
        self.restoring = False

    def persist(self):
        # Atomic: a torn transaction.json would make restore() impossible.
        # Restore never rewrites it: the durable copy is all it needs, and a
        # full data disk must not stop Docker from being restored.
        if self.state and not self.restoring:
            common.write_json_atomic(self.state_path, self.state)
        common.write_json_atomic(self.reports / "summary.json", self.result)

    def previous_summary(self):
        """The report summary, if a readable one exists; it is never authority."""
        try:
            value = json.loads((self.reports / "summary.json").read_text())
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def command(self, argv, allowed=(0,)):
        record = {"argv": argv}
        self.result["commands"].append(record)
        try:
            process = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=COMMAND_SECONDS,
                env={
                    "PATH": os.environ["PATH"],
                    "HOME": "/root",
                    "LC_ALL": "C",
                    "DOCKER_HOST": "unix:///var/run/docker.sock",
                    "DOCKER_CONFIG": str(self.root / "client"),
                },
            )
            # Daemon configuration bytes and credentials never enter the report.
            record["exitCode"] = process.returncode
            record["stdoutSha256"] = digest(process.stdout.encode())
            record["stderrSha256"] = digest(process.stderr.encode())
            if process.returncode not in allowed:
                raise RuntimeError(
                    f"Docker storage command failed: {argv}, exit{process.returncode}"
                )
            return process.stdout
        finally:
            self.persist()

    def mounts(self, name):
        raw = Path("/proc/self/mountinfo").read_bytes()
        (self.reports / (name + ".mountinfo")).write_bytes(raw)
        self.result[name + "MountinfoSha256"] = digest(raw)
        self.persist()

    def stop(self):
        self.command(["systemctl", "stop", "docker.service", "docker.socket"])
        for unit in ("docker.service", "docker.socket"):
            self.command(["systemctl", "is-active", "--quiet", unit], allowed=(3,))

    def start_info(self):
        # A job restarts Docker several times within a minute; reset-failed also
        # clears systemd's start-rate counter so StartLimitBurst cannot refuse it.
        self.command(["systemctl", "reset-failed", "docker.service", "docker.socket"])
        self.command(["systemctl", "start", "docker.service"])
        info = json.loads(self.command(["docker", "info", "--format", "{{json .}}"]))
        return info["DockerRootDir"]

    def prepare(self):
        if os.getuid() != 0:
            raise RuntimeError(
                "Docker storage transaction requires approved root helper"
            )
        setup = {"setup": {}}
        if not common.allocate(
            self.reports, os.environ.copy(), setup, docker_tree=True
        ):
            self.result["allocation"] = setup
            raise RuntimeError("Docker data allocation failed")
        self.state = {
            "control": os.environ["GITHUB_SHA"],
            "allocation": setup["allocation"],
            "phase": "allocated",
        }
        self.persist()
        self.mounts("before")
        self.stop()
        original = snapshot()
        original_bytes = CONFIG.read_bytes() if original else None
        if original and digest(original_bytes) != original["sha256"]:
            raise RuntimeError("Docker config changed while backing it up")
        config = json.loads(original_bytes) if original else {}
        if not isinstance(config, dict):
            raise RuntimeError("Docker daemon configuration is not a JSON object")
        if original_bytes is not None:
            (self.root / "daemon.original").write_bytes(original_bytes)
        self.state.update(original=original, phase="original-saved")
        self.result["originalConfigSha256"] = original["sha256"] if original else None
        self.persist()
        self.state["beforeRoot"] = self.start_info()
        self.result["beforeDockerRootDir"] = self.state["beforeRoot"]
        self.persist()
        self.stop()
        data = self.root / "data"
        data.mkdir(mode=0o700)
        config["data-root"] = str(data)
        content = (json.dumps(config, indent=2) + "\n").encode()
        self.state.update(
            mergedSha256=digest(content), dataRoot=str(data), phase="replace-pending"
        )
        self.result["jobConfigSha256"] = digest(content)
        self.persist()
        mode = stat.S_IMODE(original["identity"][4]) if original else 0o644
        replace_config(content, original, mode)
        self.state["phase"] = "configured"
        self.persist()
        actual = self.start_info()
        self.result["jobDockerRootDir"] = actual
        if actual != str(data) or data.stat().st_dev != common.DATA_DISK.stat().st_dev:
            raise RuntimeError("Docker did not select the exact owned DATA directory")
        free = shutil.disk_usage(data).free
        self.result.update(freeBytes=free, requiredFreeBytes=MIN_FREE)
        if free < MIN_FREE:
            raise RuntimeError("Owned Docker DATA filesystem is below32GiB free")
        self.mounts("configured")
        self.state["phase"] = "ready"
        self.result["status"] = "PASS"
        self.persist()

    def restore(self):
        self.restoring = True
        if os.getuid() != 0:
            raise RuntimeError("Docker restoration requires approved root helper")
        if not self.root.exists() and not self.root.is_symlink():
            previous = self.previous_summary()
            if previous is not None:
                self.result = previous
            else:
                self.result["status"] = "ABSENT"
            self.result.update(restoreStatus="PASS", cleanup="Owned Docker root absent")
            self.persist()
            return
        metadata = self.root.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o700
            or self.root.resolve(strict=True) != self.root
        ):
            raise RuntimeError(
                "Docker transaction root identity is not private root-owned DATA"
            )
        self.state = json.loads(self.state_path.read_text())
        allocation = self.state["allocation"]
        if (
            self.state["control"] != os.environ["GITHUB_SHA"]
            or allocation.get("control") != os.environ["GITHUB_SHA"]
            or (metadata.st_dev, metadata.st_ino, metadata.st_uid)
            != (allocation["device"], allocation["inode"], allocation["owner"])
            or allocation["purpose"] != "job-docker-data"
            or allocation["root"] != str(self.root)
        ):
            raise RuntimeError("Docker transaction allocation identity changed")
        previous = self.previous_summary()
        if previous is None:
            # Recovery from a prior job: authority comes only from the root's own
            # transaction.json identity checked above, never from a report file.
            previous = {
                "commands": [],
                "status": "RECOVERY",
                "recoveredFromPriorJob": True,
            }
        self.result = previous
        self.result["restoreStatus"] = "RUNNING"
        self.mounts("before-restore")
        self.stop()
        if "original" in self.state:
            original = self.state["original"]
            current = snapshot()
            original_hash = original["sha256"] if original else None
            current_hash = current["sha256"] if current else None
            if (
                current is not None
                and "mergedSha256" in self.state
                and current_hash == self.state["mergedSha256"]
            ):
                if original:
                    content = (self.root / "daemon.original").read_bytes()
                    if digest(content) != original_hash:
                        raise RuntimeError("Original Docker config backup hash differs")
                    replace_config(
                        content, current, stat.S_IMODE(original["identity"][4])
                    )
                else:
                    if snapshot() != current:
                        raise RuntimeError("Job Docker config changed before removal")
                    CONFIG.unlink()
            elif current_hash != original_hash:
                raise RuntimeError(
                    "Docker config changed outside job; refuse overwrite"
                )
        restored = self.start_info()
        self.result["afterDockerRootDir"] = restored
        if "beforeRoot" in self.state and restored != self.state["beforeRoot"]:
            raise RuntimeError(
                "DockerRootDir differs after restoring original configuration"
            )
        self.mounts("restored")
        self.state["phase"] = "restored"
        self.result["restoreStatus"] = "PASS"
        self.persist()
        common.remove_owned_contents(
            self.root, self.reports, allocation, docker_tree=True
        )
        if common.cleanup_identity(self.root.lstat()) != common.cleanup_identity(
            metadata
        ):
            raise RuntimeError(
                "Docker root identity changed before final empty removal"
            )
        self.root.rmdir()
        self.state = {}
        self.result["cleanup"] = "Exact owned Docker DATA removed through FD traversal"
        self.persist()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("prepare", "restore"), required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--control", required=True)
    args = parser.parse_args()
    if (
        not all(re.fullmatch(r"[0-9]+", value) for value in (args.run, args.attempt))
        or not re.fullmatch(r"[0-9a-f]{40}", args.control)
        or args.reports.resolve() != args.reports
        or args.reports.is_symlink()
        or args.reports.name != f"agent-docker-data-{args.run}-{args.attempt}"
    ):
        raise RuntimeError("Docker storage run/report identity is not canonical")
    os.environ.update(
        GITHUB_RUN_ID=args.run, GITHUB_RUN_ATTEMPT=args.attempt, GITHUB_SHA=args.control
    )
    args.reports.mkdir(mode=0o755, exist_ok=True)
    transaction = Transaction(args.reports)
    try:
        getattr(transaction, args.action)()
    except Exception as error:
        transaction.result.update(status="FAIL", error=repr(error))
        transaction.persist()
        raise


if __name__ == "__main__":
    main()
