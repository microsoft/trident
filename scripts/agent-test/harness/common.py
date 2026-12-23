"""Run identity, owned data-disk allocation, process-group commands and cleanup.

Everything a job writes lives under one directory it creates on the runner's data
disk. Cleanup removes only that directory, through descriptors bound to the
identity recorded at allocation, and refuses anything it cannot prove it owns.
"""

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import threading
import time

DATA_DISK = Path("/mnt/storage")
# A job needs room for images and guest disks; the root disk has about 14 GB.
MIN_FREE_BYTES = 25 * 1024**3
JOB_PREFIX = "trident-agent"
DOCKER_PREFIX = "trident-docker-data"
MARKER = "owner-control-sha"
MARKER_BYTES = 40
LEDGER = "allocation.json"
# Storm guest disks go here, never the root disk (I36).
GUEST_STORAGE = "guest-storage"
QUERY_SECONDS = 120
POLL_SECONDS = 0.2
DEFAULT_CLEANUP_GRACE = 5
MAX_CLEANUP_GRACE = 600
REAP_SECONDS = 5
PS_OUTPUT_LIMIT = 65536
CANCEL_SIGNALS = (signal.SIGTERM, signal.SIGINT)
# Substrings of environment names that may carry credentials.
CREDENTIAL_NAME_PARTS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "_KEY",
    "_PAT",
    "CONNECTION_STRING",
)
SEARCH_LEDGER = "search-grant.json"


class CommandError(RuntimeError):
    """The command's process group could not be stopped or accounted for."""


class Cancelled(Exception):
    """The job received SIGTERM or SIGINT while a supervised command ran."""


def digest(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            value.update(chunk)
    return value.hexdigest()


def run_identity():
    """Return (run, attempt, control SHA), which name and authorize owned state."""
    run, attempt, control = (
        os.environ.get(name, "")
        for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA")
    )
    if not (
        re.fullmatch(r"[0-9]+", run)
        and re.fullmatch(r"[0-9]+", attempt)
        and re.fullmatch(r"[0-9a-f]{40}", control)
    ):
        raise RuntimeError("Run identity must be numeric run/attempt and a full SHA")
    return run, attempt, control


def allocation_root(docker_tree=False):
    run, attempt, _ = run_identity()
    prefix = DOCKER_PREFIX if docker_tree else JOB_PREFIX
    return DATA_DISK / f"{prefix}-{run}-{attempt}"


def now():
    return datetime.now(timezone.utc).isoformat()


def query(reports, name, argv, env, timeout=QUERY_SECONDS):
    """Run a short probe that starts no daemons, logging its output to reports."""
    log = reports / f"{name}.log"
    record = {"command": argv, "started": now(), "log": log.name}
    with log.open("w") as stream:
        process = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
        )
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            record["timedOut"] = True
    record.update(
        completed=now(),
        exitCode=process.returncode,
        status="PASS" if process.returncode == 0 else "FAIL",
        logSha256=digest(log),
    )
    return record


def command_exited(child):
    """True once the leader exits; WNOWAIT keeps its PID (the group ID) reserved."""
    if child.returncode is not None:
        return True
    try:
        return (
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            is not None
        )
    except ChildProcessError:
        raise CommandError("Owned command wait identity unavailable") from None


def group_exists(child):
    try:
        os.killpg(child.pid, 0)
        return True
    except ProcessLookupError:
        return False


def live_groups(child):
    """Process groups in the command's session that still have live members.

    The session ID is the leader's PID, which WNOWAIT keeps reserved, so every
    listed group belongs to this command even if a descendant called setpgid.
    """
    command_exited(child)
    try:
        probe = subprocess.run(
            ["ps", "-s", str(child.pid), "-o", "pgid=,stat="],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CommandError("Owned command group membership unavailable") from None
    # The unreaped leader is always listed, so an empty or failed probe is an error.
    output = probe.stdout
    if probe.returncode != 0 or not output.strip():
        raise CommandError("Owned command group membership unavailable")
    if len(output) > PS_OUTPUT_LIMIT:
        raise CommandError("Owned command group membership unavailable")
    groups = set()
    for line in output.decode(errors="replace").splitlines():
        fields = line.split()
        if len(fields) != 2 or not fields[0].isdigit():
            raise CommandError("Owned command group membership invalid")
        if fields[1][0] not in ("Z", "X"):
            groups.add(int(fields[0]))
    return groups


def signal_groups(child, number, groups=()):
    if child.returncode is not None:
        raise CommandError("Cannot signal a reaped command group safely")
    command_exited(child)
    for group in sorted({child.pid, *groups}):
        try:
            os.killpg(group, number)
        except ProcessLookupError:
            pass


def stop_group(
    child, grace=DEFAULT_CLEANUP_GRACE, sleep=time.sleep, clock=time.monotonic
):
    """TERM the owned group, KILL after the grace period, then reap the leader."""
    if (
        isinstance(grace, bool)
        or not isinstance(grace, (int, float))
        or not math.isfinite(grace)
        or not 1 <= grace <= MAX_CLEANUP_GRACE
    ):
        raise CommandError("Cleanup grace must be finite and between 1 and 600")
    if child.returncode is not None:
        if group_exists(child):
            raise CommandError("Cannot signal a reaped command group safely")
        return child.returncode
    unavailable = False

    def live():
        nonlocal unavailable
        try:
            return live_groups(child)
        except CommandError:
            unavailable = True
            return {child.pid}

    # Every signal happens before wait() can release the leader's identity.
    groups = live()
    if groups:
        signal_groups(child, signal.SIGTERM, groups)
        start = clock()
        for _ in range(math.ceil(grace)):
            remaining = grace - (clock() - start)
            if not live() or remaining <= 0:
                break
            sleep(min(1, remaining))
        groups = live()
        if groups:
            signal_groups(child, signal.SIGKILL, groups)
    # SIGKILL is asynchronous; wait while the leader still pins the session ID.
    for _ in range(REAP_SECONDS * 10):
        if not live():
            break
        sleep(0.1)
    survivors = live()
    try:
        returncode = child.wait(timeout=REAP_SECONDS)
    except subprocess.TimeoutExpired:
        raise CommandError("Owned command could not be reaped after kill") from None
    for _ in range(REAP_SECONDS):
        if not group_exists(child):
            break
        sleep(1)
    if group_exists(child):
        raise CommandError("Command group remains after bounded cleanup")
    if unavailable:
        raise CommandError("Owned command group membership unavailable during cleanup")
    if survivors:
        raise CommandError("Command session processes survived SIGKILL")
    return returncode


def run(cwd, reports, name, argv, env, *, timeout, grace=DEFAULT_CLEANUP_GRACE):
    """Run argv in its own session with a deadline; all its groups are stopped after."""
    log = reports / f"{name}.log"
    record = {"command": argv, "cwd": str(cwd), "started": now(), "log": log.name}
    timed_out = cancelled = False
    child = returncode = None
    handlers = {}
    # Handlers and signal masks only work on the main thread.
    main = threading.current_thread() is threading.main_thread()

    def cancel(number, frame):
        raise Cancelled(signal.Signals(number).name)

    def defer(number, frame):
        # A repeated cancel must not abort the bounded group cleanup.
        nonlocal cancelled
        cancelled = True

    def mask(how):
        if main:
            signal.pthread_sigmask(how, CANCEL_SIGNALS)

    with log.open("w") as stream:
        try:
            if main:
                for number in CANCEL_SIGNALS:
                    handlers[number] = signal.signal(number, cancel)
            # Blocked so a cancel cannot land between fork and keeping the handle.
            mask(signal.SIG_BLOCK)
            try:
                child = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    preexec_fn=unblock_cancel_signals,
                )
            finally:
                mask(signal.SIG_UNBLOCK)
            deadline = time.monotonic() + timeout
            while not command_exited(child):
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(POLL_SECONDS)
        except Cancelled:
            cancelled = True
        finally:
            while True:
                try:
                    mask(signal.SIG_BLOCK)
                    break
                except Cancelled:
                    cancelled = True
            for number in handlers:
                signal.signal(number, defer)
            mask(signal.SIG_UNBLOCK)
            try:
                if child is not None:
                    returncode = stop_group(child, grace)
            finally:
                for number, handler in handlers.items():
                    signal.signal(number, handler)
    passed = returncode == 0 and not timed_out and not cancelled
    record.update(
        completed=now(),
        exitCode=returncode,
        timedOut=timed_out,
        cancelled=cancelled,
        status="PASS" if passed else "CANCELLED" if cancelled else "FAIL",
        logSha256=digest(log),
    )
    if cancelled:
        raise Cancelled(f"{name} cancelled; its process groups were stopped")
    return record


def unblock_cancel_signals():
    """Child-side: the parent blocks cancel signals around fork; the command must not."""
    signal.pthread_sigmask(signal.SIG_UNBLOCK, CANCEL_SIGNALS)


def job_environment(root, env):
    """Point HOME, TMPDIR and XDG state at the owned root; drop credentials."""
    for name in ("home", "tmp", "cache", "config", "share"):
        (root / name).mkdir(mode=0o700, exist_ok=True)
    isolated = {
        name: value
        for name, value in env.items()
        if not name.startswith("GIT_CONFIG_")
        and name != "SSH_AUTH_SOCK"
        and not any(part in name.upper() for part in CREDENTIAL_NAME_PARTS)
    }
    isolated.update(
        HOME=str(root / "home"),
        TMPDIR=str(root / "tmp"),
        XDG_CACHE_HOME=str(root / "cache"),
        XDG_CONFIG_HOME=str(root / "config"),
        XDG_DATA_HOME=str(root / "share"),
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_SYSTEM="/dev/null",
        GIT_TERMINAL_PROMPT="0",
    )
    return isolated


def cleanup_mount_id(descriptor):
    fields = Path(f"/proc/self/fdinfo/{descriptor}").read_text().splitlines()
    values = [int(line.split()[1]) for line in fields if line.startswith("mnt_id:")]
    if len(values) != 1:
        raise RuntimeError("Cannot verify descriptor mount identity")
    return values[0]


def cleanup_identity(metadata):
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_mode,
    )


def ledger_mount(allocation):
    return tuple(
        allocation[key]
        for key in (
            "mountDevice",
            "mountInode",
            "mountOwner",
            "mountGroup",
            "mountMode",
        )
    )


def allocate(reports, env, setup, *, docker_tree=False):
    """Create the job's private root on the verified data disk, or record why not."""
    if docker_tree and os.getuid() != 0:
        raise RuntimeError("Docker data allocation requires approved root helper")
    root = allocation_root(docker_tree)
    _, _, control = run_identity()
    disk = setup["dataDisk"] = {
        "exists": DATA_DISK.exists(),
        "symlink": DATA_DISK.is_symlink(),
        "mountpoint": DATA_DISK.is_mount(),
        "rootWritableByUser": os.access(DATA_DISK, os.W_OK),
    }
    if (
        not disk["exists"]
        or disk["symlink"]
        or not disk["mountpoint"]
        or DATA_DISK.resolve() != DATA_DISK
    ):
        setup["blocked"] = "Data disk is not a canonical mounted directory"
        return False
    metadata = DATA_DISK.stat()
    disk.update(
        uid=metadata.st_uid,
        mode=oct(metadata.st_mode & 0o777),
        rootDevice=Path("/").stat().st_dev,
        freeBytes=shutil.disk_usage(DATA_DISK).free,
    )
    probe = setup.setdefault("setup", {})["dataMount"] = query(
        reports,
        "data-mount",
        [
            "findmnt",
            "--json",
            "--mountpoint",
            str(DATA_DISK),
            "--output",
            "TARGET,SOURCE,FSTYPE,OPTIONS,MAJ:MIN,ID",
        ],
        env,
    )
    if probe["status"] != "PASS":
        setup["blocked"] = "Data mount identity query failed"
        return False
    try:
        filesystems = json.loads((reports / "data-mount.log").read_text()).get(
            "filesystems", []
        )
    except json.JSONDecodeError:
        setup["blocked"] = "Data mount query returned invalid JSON"
        return False
    if (
        len(filesystems) != 1
        or not {"source", "target", "fstype", "options", "maj:min", "id"}
        <= filesystems[0].keys()
    ):
        setup["blocked"] = "Expected one data filesystem with identity fields"
        return False
    filesystem = disk["findmnt"] = filesystems[0]
    device = Path(filesystem["source"])
    if (
        filesystem["target"] != str(DATA_DISK)
        or filesystem["fstype"] != "ext4"
        or "rw" not in filesystem["options"].split(",")
        or metadata.st_dev == disk["rootDevice"]
        or not device.is_block_device()
        or device.stat().st_rdev != metadata.st_dev
        or filesystem["maj:min"]
        != f"{os.major(metadata.st_dev)}:{os.minor(metadata.st_dev)}"
        or metadata.st_uid != 0
        or metadata.st_mode & 0o022
    ):
        setup["blocked"] = (
            "Data mount is not a root-owned, non-shared-writable, separate rw ext4 disk"
        )
        return False
    if disk["freeBytes"] < MIN_FREE_BYTES:
        setup["blocked"] = "Data disk has less than 25 GiB free"
        return False
    if root.exists() or root.is_symlink():
        setup["blocked"] = "Refusing existing or symlinked job root"
        return False
    uid, gid = os.getuid(), os.getgid()
    sudo = not disk["rootWritableByUser"]
    if not sudo:
        root.mkdir(mode=0o700)
    else:
        creation = setup["setup"]["allocation"] = query(
            reports,
            "allocate-job-directory",
            ["sudo", "-n", "mkdir", "--mode=0700", "--", str(root)],
            env,
        )
        if creation["status"] != "PASS":
            setup["blocked"] = "Could not atomically create the job directory"
            return False
    created = root.lstat()
    allocation = {
        "root": str(root),
        "control": control,
        "device": created.st_dev,
        "inode": created.st_ino,
        "owner": uid,
        "group": gid,
        "mountDevice": metadata.st_dev,
        "mountInode": metadata.st_ino,
        "mountOwner": metadata.st_uid,
        "mountGroup": metadata.st_gid,
        "mountMode": metadata.st_mode,
        "mount": filesystem,
    }
    if docker_tree:
        allocation["purpose"] = "job-docker-data"
    # Durable before ownership changes, so cleanup can find a partial allocation.
    write_json_atomic(reports / LEDGER, allocation)
    setup["root"] = str(root)
    if sudo:
        ownership = setup["setup"]["ownership"] = query(
            reports,
            "own-job-directory",
            [
                "sudo",
                "-n",
                "chown",
                "--no-dereference",
                f"{uid}:{gid}",
                "--",
                str(root),
            ],
            env,
        )
        if ownership["status"] != "PASS":
            setup["blocked"] = "Ownership assignment failed for the new job directory"
            return False
    owned = root.lstat()
    if (
        root.is_symlink()
        or (owned.st_dev, owned.st_ino) != (created.st_dev, created.st_ino)
        or owned.st_dev != metadata.st_dev
        or (owned.st_uid, owned.st_gid) != (uid, gid)
        or owned.st_mode & 0o777 != 0o700
        or cleanup_identity(DATA_DISK.stat()) != cleanup_identity(metadata)
        or not os.access(root, os.W_OK)
    ):
        raise RuntimeError("Job root identity, ownership or data mount changed")
    (root / MARKER).write_text(control)
    setup["allocation"] = allocation
    return True


def remove_owned_contents(root, reports, allocation, *, docker_tree=False):
    """Remove the tree through descriptors; keep the marker until the end."""
    audit = reports / f"cleanup-traversal-{time.time_ns()}.jsonl"
    counts = {"directories": 0, "files": 0, "symlinks": 0, "permissionChanges": 0}
    flags = os.O_NOFOLLOW | os.O_CLOEXEC
    if docker_tree:
        run_id, attempt, control = run_identity()
        if (
            os.getuid() != 0
            or allocation.get("purpose") != "job-docker-data"
            or root.name != f"{DOCKER_PREFIX}-{run_id}-{attempt}"
            or allocation["control"] != control
        ):
            raise RuntimeError("Docker cleanup requires exact root-only job authority")
    parent_fd = root_fd = None
    with audit.open("x") as journal:

        def record(event, **details):
            journal.write(json.dumps({"event": event, **details}) + "\n")
            journal.flush()
            os.fsync(journal.fileno())

        try:
            parent_fd = os.open(DATA_DISK, os.O_RDONLY | os.O_DIRECTORY | flags)
            parent = os.fstat(parent_fd)
            root_fd = os.open(
                root.name, os.O_RDONLY | os.O_DIRECTORY | flags, dir_fd=parent_fd
            )
            original_root = os.fstat(root_fd)
            mount_id = cleanup_mount_id(root_fd)
            original_marker = os.stat(MARKER, dir_fd=root_fd, follow_symlinks=False)
            ancestors = []
            if (
                root.parent != DATA_DISK
                or (original_root.st_dev, original_root.st_ino, original_root.st_uid)
                != (allocation["device"], allocation["inode"], allocation["owner"])
                or original_root.st_uid != os.getuid()
                or stat.S_IMODE(original_root.st_mode) != 0o700
                or cleanup_identity(parent) != ledger_mount(allocation)
                or mount_id != int(allocation["mount"]["id"])
                or cleanup_mount_id(parent_fd) != mount_id
                or not stat.S_ISREG(original_marker.st_mode)
                or original_marker.st_uid != original_root.st_uid
                or original_marker.st_dev != original_root.st_dev
            ):
                raise RuntimeError("Refusing unbound cleanup traversal")

            def guard_root():
                checks = (
                    (os.fstat(parent_fd), parent),
                    (DATA_DISK.lstat(), parent),
                    (os.fstat(root_fd), original_root),
                    (
                        os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False),
                        original_root,
                    ),
                    (
                        os.stat(MARKER, dir_fd=root_fd, follow_symlinks=False),
                        original_marker,
                    ),
                )
                if any(
                    cleanup_identity(actual) != cleanup_identity(expected)
                    for actual, expected in checks
                ):
                    raise RuntimeError("Cleanup root/parent/marker identity changed")
                for descriptor, name, expected in ancestors:
                    if cleanup_identity(
                        os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    ) != cleanup_identity(expected):
                        raise RuntimeError(f"Cleanup ancestor identity changed: {name}")

            def bound(parent_descriptor, name, expected):
                guard_root()
                current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
                if (
                    cleanup_identity(current) != cleanup_identity(expected)
                    or (not docker_tree and current.st_uid != original_root.st_uid)
                    or current.st_dev != original_root.st_dev
                ):
                    raise RuntimeError(
                        f"Cleanup node identity/ownership changed: {name}"
                    )

            def remove(parent_descriptor, name, expected, relative):
                bound(parent_descriptor, name, expected)
                whiteout = (
                    docker_tree
                    and stat.S_ISCHR(expected.st_mode)
                    and expected.st_rdev == os.makedev(0, 0)
                )
                # Docker's local-volume quota probe represents its backing filesystem.
                backing_device = (
                    docker_tree
                    and relative.parts == ("data", "volumes", "backingFsBlockDev")
                    and stat.S_ISBLK(expected.st_mode)
                    and (expected.st_uid, expected.st_gid) == (0, 0)
                    and expected.st_rdev == parent.st_dev
                )
                if not (
                    whiteout
                    or backing_device
                    or stat.S_ISDIR(expected.st_mode)
                    or stat.S_ISREG(expected.st_mode)
                    or stat.S_ISLNK(expected.st_mode)
                ):
                    raise RuntimeError(f"Refusing special cleanup node: {relative}")
                path_fd = os.open(name, os.O_PATH | flags, dir_fd=parent_descriptor)
                try:
                    if (
                        cleanup_identity(os.fstat(path_fd))
                        != cleanup_identity(expected)
                        or cleanup_mount_id(path_fd) != mount_id
                    ):
                        raise RuntimeError(
                            f"Cleanup node identity/mount changed: {relative}"
                        )
                    if not stat.S_ISDIR(expected.st_mode):
                        bound(parent_descriptor, name, expected)
                        os.unlink(name, dir_fd=parent_descriptor)
                        kind = "symlinks" if stat.S_ISLNK(expected.st_mode) else "files"
                        counts[kind] += 1
                        return
                    # Opening readably before chmod refuses inaccessible/ambiguous nodes.
                    descriptor = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | flags,
                        dir_fd=parent_descriptor,
                    )
                    try:
                        if (
                            cleanup_identity(os.fstat(descriptor))
                            != cleanup_identity(expected)
                            or cleanup_mount_id(descriptor) != mount_id
                        ):
                            raise RuntimeError(
                                f"Cleanup directory identity/mount changed: {relative}"
                            )
                        bound(parent_descriptor, name, expected)
                        mode = (
                            stat.S_IMODE(expected.st_mode) | stat.S_IWUSR | stat.S_IXUSR
                        )
                        if mode != stat.S_IMODE(expected.st_mode):
                            record(
                                "owner-directory-access",
                                path=str(relative),
                                identity=list(cleanup_identity(expected)),
                                mountId=mount_id,
                                mode=oct(mode),
                            )
                            os.fchmod(descriptor, mode)
                            expected = os.fstat(descriptor)
                            bound(parent_descriptor, name, expected)
                            counts["permissionChanges"] += 1
                        ancestors.append((parent_descriptor, name, expected))
                        try:
                            entries = [
                                (
                                    child,
                                    os.stat(
                                        child, dir_fd=descriptor, follow_symlinks=False
                                    ),
                                )
                                for child in os.listdir(descriptor)
                            ]
                            for child, metadata in entries:
                                bound(parent_descriptor, name, expected)
                                remove(descriptor, child, metadata, relative / child)
                            bound(parent_descriptor, name, expected)
                            os.rmdir(name, dir_fd=parent_descriptor)
                            counts["directories"] += 1
                        finally:
                            ancestors.pop()
                    finally:
                        os.close(descriptor)
                finally:
                    os.close(path_fd)

            guard_root()
            record(
                "start",
                root=str(root),
                identity=list(cleanup_identity(original_root)),
                mountId=mount_id,
            )
            retained = {"transaction.json", "daemon.original"} if docker_tree else set()
            entries = [
                (name, os.stat(name, dir_fd=root_fd, follow_symlinks=False))
                for name in os.listdir(root_fd)
                if name != MARKER and name not in retained
            ]
            for name, metadata in entries:
                remove(root_fd, name, metadata, Path(name))
            guard_root()
            if set(os.listdir(root_fd)) - retained != {MARKER}:
                raise RuntimeError("Unexpected concurrent cleanup root contents")
            for name in retained:
                if name in os.listdir(root_fd):
                    metadata = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0:
                        raise RuntimeError("Docker recovery metadata identity differs")
                    remove(root_fd, name, metadata, Path(name))
            record("contents-removed-marker-retained", **counts)
            os.unlink(MARKER, dir_fd=root_fd)
            record("complete", **counts)
        except (OSError, RuntimeError) as error:
            record("error", error=str(error), errorType=type(error).__name__, **counts)
            raise
        finally:
            if root_fd is not None:
                os.close(root_fd)
            if parent_fd is not None:
                os.close(parent_fd)


def cleanup_allocation(reports, prepare=None):
    """Remove this run's job root, proven against the ledger in reports."""
    root = allocation_root()
    if not root.exists() and not root.is_symlink():
        return "Job root absent"
    allocation = json.loads((reports / LEDGER).read_text())
    metadata = root.lstat()

    def mount_unchanged():
        return (
            not DATA_DISK.is_symlink()
            and DATA_DISK.is_mount()
            and cleanup_identity(DATA_DISK.stat()) == ledger_mount(allocation)
        )

    if (
        root.is_symlink()
        or root.parent != DATA_DISK
        or DATA_DISK.resolve() != DATA_DISK
        or allocation["root"] != str(root)
        or allocation["control"] != run_identity()[2]
        or (metadata.st_dev, metadata.st_ino)
        != (allocation["device"], allocation["inode"])
        or not mount_unchanged()
    ):
        raise RuntimeError("Refusing cleanup of unexpected job root")
    if metadata.st_uid == 0 and allocation["owner"] != 0:
        # The job crashed between sudo mkdir and chown; the root is still empty.
        removal = query(
            reports,
            "partial-allocation-cleanup",
            ["sudo", "-n", "rmdir", "--", str(root)],
            os.environ.copy(),
        )
        if removal["status"] != "PASS":
            raise RuntimeError("Could not remove the empty root-owned job directory")
        return "Removed the empty job directory left by incomplete ownership setup"
    if metadata.st_uid != allocation["owner"] or metadata.st_uid != os.getuid():
        raise RuntimeError("Refusing cleanup of foreign-owned job root")
    grant = reports / SEARCH_LEDGER
    if grant.exists():
        # Traversal needs the root back at exactly 0700.
        SearchGrant(grant).revoke()
    if any(root.iterdir()):
        if read_marker(root) != allocation["control"]:
            raise RuntimeError("Refusing cleanup without matching ownership marker")
        if prepare is not None:
            prepare(root)
        remove_owned_contents(root, reports, allocation)
    current = root.lstat()
    if root.is_symlink() or (current.st_dev, current.st_ino, current.st_uid) != (
        allocation["device"],
        allocation["inode"],
        allocation["owner"],
    ):
        raise RuntimeError("Job root identity changed before empty-directory removal")
    if not mount_unchanged():
        raise RuntimeError("Data mount identity changed before empty-directory removal")
    if os.access(DATA_DISK, os.W_OK):
        root.rmdir()
    else:
        removal = query(
            reports,
            "remove-job-directory",
            ["sudo", "-n", "rmdir", "--", str(root)],
            os.environ.copy(),
        )
        if removal["status"] != "PASS":
            raise RuntimeError("Could not remove the identity-verified empty job root")
    return "Job root removed after retaining logs and hashes"


def read_marker(root):
    """Read the ownership marker without following links or blocking on a FIFO."""
    descriptor = os.open(
        root / MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    )
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_dev != root.lstat().st_dev
            or info.st_size != MARKER_BYTES
        ):
            raise RuntimeError("Ownership marker is not the job's own SHA file")
        return os.read(descriptor, MARKER_BYTES + 1).decode("ascii", "replace")
    finally:
        os.close(descriptor)


def write_json_atomic(path, value):
    """Replace path with value so an interruption leaves the old or new JSON whole."""
    path = Path(path)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w") as stream:
        stream.write(json.dumps(value, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def guest_storage(root):
    """Owned directory for Storm's --storage-directory on the data disk (I36).

    Each Storm scenario in a run calls this, so an existing owned 0700
    directory is reused.
    """
    path = root / GUEST_STORAGE
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise RuntimeError(f"Guest storage is not a private owned directory: {path}")
    return path


class SearchGrant:
    """Lend search on one owned path to libvirt-qemu, then restore every mode.

    qemu:///system runs guests as libvirt-qemu, which needs search (not list)
    access down to guest disks inside the 0700 job root (I30). Each directory
    on the path gets other=x only, and other-user bits are removed from its
    siblings. Every mode is recorded in the ledger before it changes, so
    revoke() can restore it from a later process. Use reports/SEARCH_LEDGER as
    the ledger so cleanup_allocation() revokes it automatically.
    """

    def __init__(self, ledger):
        self.ledger = Path(ledger)
        self.state = (
            json.loads(self.ledger.read_text())
            if self.ledger.exists()
            else {"granted": [], "isolated": []}
        )

    def persist(self):
        write_json_atomic(self.ledger, self.state)

    def open_path(self, root, target):
        """Grant search from root down to target, isolating siblings at each level.

        The whole chain is checked first: no "..", and every element an owned
        directory rather than a symlink, so no mode changes before a refusal.
        """
        root, target = Path(root), Path(target)
        parts = target.relative_to(root).parts
        if ".." in parts:
            raise RuntimeError(f"Refusing search grant outside the job root: {target}")
        chain = [root.joinpath(*parts[:index]) for index in range(len(parts) + 1)]
        for directory in chain:
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError(
                    f"Refusing search grant on foreign path: {directory}"
                )
        for directory, keep in zip(chain, parts):
            self.isolatable_siblings(directory, keep)
        for directory, keep in zip(chain, parts):
            self.isolate_siblings(directory, keep)
        self.grant(chain)

    def grant(self, directories):
        known = {item["path"] for item in self.state["granted"]}
        for directory in map(Path, directories):
            if str(directory) in known:
                continue
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError(
                    f"Refusing search grant on foreign path: {directory}"
                )
            mode = stat.S_IMODE(info.st_mode)
            self.state["granted"].append({"path": str(directory), "mode": mode})
            self.persist()
            os.chmod(directory, mode & ~0o007 | stat.S_IXOTH)

    def isolatable_siblings(self, root, keep):
        """root's entries other than keep that still have other-user bits.

        A sibling the job cannot chmod (another owner) would stay reachable
        once root is searchable, so it refuses the grant instead.
        """
        known = {item["path"] for item in self.state["isolated"]}
        pending = []
        for entry in sorted(Path(root).iterdir()):
            if entry.name == keep or str(entry) in known:
                continue
            info = entry.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode) or not mode & 0o007:
                continue
            if info.st_uid != os.getuid():
                raise RuntimeError(
                    f"Refusing search grant beside foreign path: {entry}"
                )
            # chmod of a hard link would change the file wherever else it lives.
            if not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1:
                raise RuntimeError(f"Refusing search grant beside hard link: {entry}")
            pending.append((entry, mode))
        return pending

    def isolate_siblings(self, root, keep):
        """Drop other-user bits from root's entries except keep.

        o+x on the job root would otherwise expose known paths under
        default-mode siblings; libvirt-qemu needs none of them.
        """
        for entry, mode in self.isolatable_siblings(root, keep):
            self.state["isolated"].append({"path": str(entry), "mode": mode})
            self.persist()
            os.chmod(entry, mode & ~0o007)

    def revoke(self):
        for item in reversed(self.state["granted"]):
            path = Path(item["path"])
            if not path.exists() and not path.is_symlink():
                continue
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError(f"Search grant path changed identity: {path}")
            os.chmod(path, item["mode"])
            if stat.S_IMODE(path.lstat().st_mode) != item["mode"]:
                raise RuntimeError(f"Search grant not revoked: {path}")
        # Siblings only after the root is back to 0700, so they are never
        # reachable with their original modes while the root is searchable.
        for item in reversed(self.state["isolated"]):
            path = Path(item["path"])
            if path.exists() and not path.is_symlink():
                os.chmod(path, item["mode"])
        self.state = {"granted": [], "isolated": []}
        self.persist()
