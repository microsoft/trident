"""Run existing candidate checks, optionally using isolated pinned test tooling."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import time

CANDIDATE = "2b1873e351324f4f99584cd0718f7a600de787a8"
TOOLCHAIN = "1.93.1"
TOOL_VERSIONS = {"cargo-deny": "0.16.2", "cargo-about": "0.9.2"}
DATA_DISK = Path("/mnt/storage")
MIN_FREE_BYTES = 25 * 1024**3
SECURITY_FILES = (
    "/sys/fs/selinux/enforce",
    "/sys/kernel/security/lsm",
    "/sys/module/apparmor/parameters/enabled",
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def security_state():
    result = {}
    for name in SECURITY_FILES:
        path = Path(name)
        try:
            result[name] = {"value": path.read_text().strip()}
        except FileNotFoundError:
            result[name] = {"state": "absent"}
        except PermissionError:
            result[name] = {"state": "not-readable"}
    return result


def capture(source, *args, env=None):
    return subprocess.check_output(
        args, cwd=source, env=env, text=True, stderr=subprocess.STDOUT
    ).strip()


def run(source, reports, name, args, env):
    log = reports / f"{name}.log"
    started = datetime.now(timezone.utc).isoformat()
    with log.open("w") as stream:
        process = subprocess.Popen(
            args,
            cwd=source,
            env=env,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
        )
        timed_out = False
        try:
            process.wait(timeout=1200)
        except subprocess.TimeoutExpired:
            timed_out = True
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
    return {
        "command": args,
        "cwd": str(source),
        "started": started,
        "completed": datetime.now(timezone.utc).isoformat(),
        "exitCode": process.returncode,
        "status": "PASS" if process.returncode == 0 and not timed_out else "FAIL",
        "timedOut": timed_out,
        "log": log.name,
        "logSha256": digest(log),
    }


def tooling_root():
    if not all(
        re.fullmatch(r"[0-9]+", os.environ[name])
        for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
    ):
        raise RuntimeError("Run identity must contain ASCII digits only")
    return (
        DATA_DISK
        / f"trident-source-tools-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )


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


def remove_owned_contents(root, reports, allocation, *, docker_tree=False):
    """Keep the marker until descriptor-bound removal proof is durable."""
    audit = reports / f"cleanup-traversal-{time.time_ns()}.jsonl"
    counts = {"directories": 0, "files": 0, "symlinks": 0, "permissionChanges": 0}
    flags = os.O_NOFOLLOW | os.O_CLOEXEC
    if docker_tree and (
        os.getuid() != 0
        or allocation.get("purpose") != "job-docker-data"
        or root.name
        != f"trident-docker-data-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        or allocation["control"] != os.environ["GITHUB_SHA"]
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
            marker = "owner-control-sha"
            original_marker = os.stat(marker, dir_fd=root_fd, follow_symlinks=False)
            ancestors = []
            if (
                root.parent != DATA_DISK
                or (original_root.st_dev, original_root.st_ino, original_root.st_uid)
                != (allocation["device"], allocation["inode"], allocation["owner"])
                or original_root.st_uid != os.getuid()
                or stat.S_IMODE(original_root.st_mode) != 0o700
                or (
                    parent.st_dev,
                    parent.st_ino,
                    parent.st_uid,
                    parent.st_gid,
                    parent.st_mode,
                )
                != (
                    allocation["mountDevice"],
                    allocation["mountInode"],
                    allocation["mountOwner"],
                    allocation["mountGroup"],
                    allocation["mountMode"],
                )
                or mount_id != int(allocation["mount"]["id"])
                or cleanup_mount_id(parent_fd) != mount_id
                or not stat.S_ISREG(original_marker.st_mode)
                or original_marker.st_uid != original_root.st_uid
                or original_marker.st_dev != original_root.st_dev
            ):
                raise RuntimeError("Refusing unbound cleanup traversal")

            def guard_root():
                if (
                    cleanup_identity(os.fstat(parent_fd)) != cleanup_identity(parent)
                    or cleanup_identity(DATA_DISK.lstat()) != cleanup_identity(parent)
                    or cleanup_identity(os.fstat(root_fd))
                    != cleanup_identity(original_root)
                    or cleanup_identity(
                        os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
                    )
                    != cleanup_identity(original_root)
                    or cleanup_identity(
                        os.stat(marker, dir_fd=root_fd, follow_symlinks=False)
                    )
                    != cleanup_identity(original_marker)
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
                if (
                    not whiteout
                    and not backing_device
                    and not any(
                        test(expected.st_mode)
                        for test in (stat.S_ISDIR, stat.S_ISREG, stat.S_ISLNK)
                    )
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
                    if stat.S_ISDIR(expected.st_mode):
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
                                stat.S_IMODE(expected.st_mode)
                                | stat.S_IWUSR
                                | stat.S_IXUSR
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
                                            child,
                                            dir_fd=descriptor,
                                            follow_symlinks=False,
                                        ),
                                    )
                                    for child in os.listdir(descriptor)
                                ]
                                for child, metadata in entries:
                                    bound(parent_descriptor, name, expected)
                                    remove(
                                        descriptor, child, metadata, relative / child
                                    )
                                bound(parent_descriptor, name, expected)
                                os.rmdir(name, dir_fd=parent_descriptor)
                                counts["directories"] += 1
                            finally:
                                ancestors.pop()
                        finally:
                            os.close(descriptor)
                    else:
                        bound(parent_descriptor, name, expected)
                        os.unlink(name, dir_fd=parent_descriptor)
                        counts[
                            "symlinks" if stat.S_ISLNK(expected.st_mode) else "files"
                        ] += 1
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
                if name != marker and name not in retained
            ]
            for name, metadata in entries:
                remove(root_fd, name, metadata, Path(name))
            guard_root()
            if set(os.listdir(root_fd)) - retained != {marker}:
                raise RuntimeError("Unexpected concurrent cleanup root contents")
            for name in retained:
                if name in os.listdir(root_fd):
                    metadata = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0:
                        raise RuntimeError("Docker recovery metadata identity differs")
                    remove(root_fd, name, metadata, Path(name))
            record("contents-removed-marker-retained", **counts)
            os.unlink(marker, dir_fd=root_fd)
            record("complete", **counts)
        except (OSError, RuntimeError) as error:
            record("error", error=str(error), errorType=type(error).__name__, **counts)
            raise
        finally:
            if root_fd is not None:
                os.close(root_fd)
            if parent_fd is not None:
                os.close(parent_fd)


def cleanup_tooling(reports, prepare=None):
    root = tooling_root()
    if not root.exists() and not root.is_symlink():
        return "Run-owned tooling absent"
    allocation = json.loads((reports / "tooling-allocation.json").read_text())
    metadata = root.lstat()
    mount = DATA_DISK.stat()
    if (
        root.is_symlink()
        or root.parent != DATA_DISK
        or DATA_DISK.is_symlink()
        or DATA_DISK.resolve() != DATA_DISK
        or allocation["root"] != str(root)
        or allocation["control"] != os.environ["GITHUB_SHA"]
        or (metadata.st_dev, metadata.st_ino)
        != (allocation["device"], allocation["inode"])
        or (mount.st_dev, mount.st_ino)
        != (allocation["mountDevice"], allocation["mountInode"])
        or not DATA_DISK.is_mount()
        or (mount.st_uid, mount.st_gid, mount.st_mode)
        != (allocation["mountOwner"], allocation["mountGroup"], allocation["mountMode"])
    ):
        raise RuntimeError("Refusing cleanup of unexpected tooling root")
    if metadata.st_uid == 0 and allocation["owner"] != 0:
        removal = run(
            DATA_DISK,
            reports,
            "partial-allocation-cleanup",
            ["sudo", "-n", "rmdir", "--", str(root)],
            os.environ.copy(),
        )
        if removal["status"] != "PASS":
            raise RuntimeError(
                "Could not remove newly allocated empty root-owned directory"
            )
        return "Removed only the newly allocated empty directory after incomplete ownership setup"
    if metadata.st_uid != allocation["owner"] or metadata.st_uid != os.getuid():
        raise RuntimeError("Refusing cleanup of foreign-owned tooling root")
    if any(root.iterdir()):
        marker = root / "owner-control-sha"
        if marker.read_text() != os.environ["GITHUB_SHA"]:
            raise RuntimeError(
                "Refusing cleanup without matching control ownership marker"
            )
        if prepare is not None:
            prepare(root)
        remove_owned_contents(root, reports, allocation)
    current = root.lstat()
    if root.is_symlink() or (current.st_dev, current.st_ino, current.st_uid) != (
        allocation["device"],
        allocation["inode"],
        allocation["owner"],
    ):
        raise RuntimeError(
            "Tooling root identity changed before empty-directory removal"
        )
    parent = DATA_DISK.stat()
    if (
        DATA_DISK.is_symlink()
        or not DATA_DISK.is_mount()
        or (parent.st_dev, parent.st_ino, parent.st_uid, parent.st_gid, parent.st_mode)
        != (
            allocation["mountDevice"],
            allocation["mountInode"],
            allocation["mountOwner"],
            allocation["mountGroup"],
            allocation["mountMode"],
        )
    ):
        raise RuntimeError("Data mount identity changed before empty-directory removal")
    if os.access(DATA_DISK, os.W_OK):
        root.rmdir()
    else:
        removal = run(
            DATA_DISK,
            reports,
            "remove-job-directory",
            ["sudo", "-n", "rmdir", "--", str(root)],
            os.environ.copy(),
        )
        if removal["status"] != "PASS":
            raise RuntimeError(
                "Could not remove the identity-verified empty job directory"
            )
    return "Run-owned tooling removed after retaining logs and hashes"


def allocate_tooling(reports, env, setup, *, docker_tree=False):
    root = tooling_root()
    if docker_tree:
        if os.getuid() != 0:
            raise RuntimeError("Docker data allocation requires approved root helper")
        root = DATA_DISK / (
            f"trident-docker-data-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        )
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
        setup["blocked"] = (
            "Existing /mnt/storage is not a canonical mounted directory; no mount or root-disk fallback"
        )
        return False
    metadata = DATA_DISK.stat()
    disk.update(
        {
            "uid": metadata.st_uid,
            "gid": metadata.st_gid,
            "mode": oct(metadata.st_mode & 0o777),
            "device": metadata.st_dev,
            "inode": metadata.st_ino,
            "rootDevice": Path("/").stat().st_dev,
            "freeBytes": shutil.disk_usage(DATA_DISK).free,
        }
    )
    probe = run(
        DATA_DISK,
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
    setup["setup"]["dataMount"] = probe
    if probe["status"] != "PASS":
        setup["blocked"] = "Existing data mount identity query failed"
        return False
    try:
        filesystems = json.loads((reports / "data-mount.log").read_text()).get(
            "filesystems", []
        )
    except json.JSONDecodeError:
        setup["blocked"] = (
            "Existing data mount query returned invalid JSON; raw output retained"
        )
        return False
    if len(filesystems) != 1:
        setup["blocked"] = "Expected exactly one existing data filesystem"
        return False
    disk["findmnt"] = filesystem = filesystems[0]
    if (
        not {"source", "target", "fstype", "options", "maj:min", "id"}
        <= filesystem.keys()
    ):
        setup["blocked"] = (
            "Existing data mount query omitted required identity fields; raw output retained"
        )
        return False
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
            "Data mount does not match verified root-owned, non-shared-writable, separate rw ext4 block-device contract"
        )
        return False
    if disk["freeBytes"] < MIN_FREE_BYTES:
        setup["blocked"] = "Data disk has less than 25 GiB free; no storage changes"
        return False
    if root.exists() or root.is_symlink():
        setup["blocked"] = "Refusing existing or symlinked run workspace"
        return False
    uid, gid = os.getuid(), os.getgid()
    if disk["rootWritableByUser"]:
        root.mkdir(mode=0o700)
    else:
        if not shutil.which("sudo"):
            setup["blocked"] = (
                "Existing noninteractive sudo is required only to allocate the new job directory"
            )
            return False
        creation = run(
            DATA_DISK,
            reports,
            "allocate-job-directory",
            ["sudo", "-n", "mkdir", "--mode=0700", "--", str(root)],
            env,
        )
        setup["setup"]["allocation"] = creation
        if creation["status"] != "PASS":
            setup["blocked"] = (
                "Could not atomically create the new job directory; no permission repair"
            )
            return False
    created = root.lstat()
    allocation = {
        "root": str(root),
        "control": os.environ["GITHUB_SHA"],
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
    (reports / "tooling-allocation.json").write_text(
        json.dumps(allocation, indent=2) + "\n"
    )
    setup["root"] = str(root)
    if not disk["rootWritableByUser"]:
        ownership = run(
            DATA_DISK,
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
        setup["setup"]["ownership"] = ownership
        if ownership["status"] != "PASS":
            setup["blocked"] = (
                "Ownership assignment failed for only the newly allocated directory"
            )
            return False
    owned = root.lstat()
    disk_after = DATA_DISK.stat()
    if (
        root.is_symlink()
        or (owned.st_dev, owned.st_ino) != (created.st_dev, created.st_ino)
        or owned.st_dev != metadata.st_dev
        or owned.st_uid != uid
        or owned.st_gid != gid
        or owned.st_mode & 0o777 != 0o700
        or (
            disk_after.st_dev,
            disk_after.st_ino,
            disk_after.st_uid,
            disk_after.st_gid,
            disk_after.st_mode,
        )
        != (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_uid,
            metadata.st_gid,
            metadata.st_mode,
        )
        or not os.access(root, os.W_OK)
    ):
        raise RuntimeError(
            "New job workspace identity/ownership or shared mount metadata changed"
        )
    (root / "owner-control-sha").write_text(os.environ["GITHUB_SHA"])
    setup["allocation"] = allocation
    return True


def isolated_environment(root, env):
    for name in (
        "cargo",
        "rustup",
        "tmp",
        "build",
        "work",
        "home",
        "cache",
        "config",
        "share",
    ):
        (root / name).mkdir(exist_ok=True)
    isolated = {
        name: value
        for name, value in env.items()
        if not name.startswith(("CARGO_", "RUSTUP_", "RUSTC_", "GIT_CONFIG_"))
        and name not in ("RUSTC", "RUSTDOC", "RUSTFLAGS", "RUSTDOCFLAGS")
        and not name.endswith(("TOKEN", "PASSWORD", "SECRET"))
    }
    isolated.update(
        {
            "CARGO_HOME": str(root / "cargo"),
            "RUSTUP_HOME": str(root / "rustup"),
            "HOME": str(root / "home"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "share"),
            "RUSTUP_TOOLCHAIN": TOOLCHAIN,
            "RUSTUP_DIST_SERVER": "https://static.rust-lang.org",
            "TMPDIR": str(root / "tmp"),
            "TMP": str(root / "tmp"),
            "TEMP": str(root / "tmp"),
            "CARGO_BUILD_JOBS": "2",
            "CARGO_INCREMENTAL": "0",
            "CARGO_PROFILE_RELEASE_OPT_LEVEL": "0",
            "CARGO_TARGET_DIR": str(root / "build" / "checks"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return isolated


def provision_tools(source, reports, env, result, tool_versions=None):
    versions = TOOL_VERSIONS if tool_versions is None else tool_versions
    setup = result["isolatedTooling"] = {
        "rust": TOOLCHAIN,
        "tools": versions,
        "provenance": "upstream Rust, NOT official ADO ms-prod-1.93",
        "sources": ["https://static.rust-lang.org", "https://crates.io"],
        "setup": {},
        "ready": False,
    }
    rustup = shutil.which("rustup")
    if (
        not rustup
        or not shutil.which("cc")
        or not shutil.which("make")
        or not shutil.which("bash")
        or not shutil.which("findmnt")
    ):
        setup["blocked"] = (
            "Existing rustup, cc, make, bash and findmnt are required; no system repair"
        )
        return env
    root = tooling_root()
    if any(
        (parent / ".cargo" / name).exists()
        for parent in (root / "work").parents
        for name in ("config", "config.toml")
    ):
        setup["blocked"] = (
            "Unexpected ancestor Cargo config above isolated install workspace"
        )
        return env
    if not allocate_tooling(reports, env, setup):
        return env
    isolated = isolated_environment(root, env)
    setup["environment"] = {
        name: isolated[name]
        for name in (
            "CARGO_HOME",
            "RUSTUP_HOME",
            "RUSTUP_TOOLCHAIN",
            "RUSTUP_DIST_SERVER",
            "HOME",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "TMPDIR",
            "CARGO_TARGET_DIR",
            "CARGO_BUILD_JOBS",
        )
    }
    setup["setup"]["compiler"] = run(
        root / "work", reports, "native-compiler-version", ["cc", "--version"], isolated
    )
    if setup["setup"]["compiler"]["status"] != "PASS":
        setup["blocked"] = "Existing native compiler probe failed"
        return isolated
    setup["setup"]["rust"] = run(
        root / "work",
        reports,
        "isolated-rust-install",
        [
            rustup,
            "toolchain",
            "install",
            TOOLCHAIN,
            "--profile",
            "minimal",
            "--no-self-update",
        ],
        isolated,
    )
    if setup["setup"]["rust"]["status"] != "PASS":
        setup["blocked"] = "Isolated pinned Rust installation failed"
        return isolated
    setup["setup"]["cargoPath"] = run(
        root / "work",
        reports,
        "isolated-cargo-path",
        [rustup, "which", "--toolchain", TOOLCHAIN, "cargo"],
        isolated,
    )
    if setup["setup"]["cargoPath"]["status"] != "PASS":
        setup["blocked"] = "Isolated cargo path lookup failed"
        return isolated
    cargo = Path((reports / "isolated-cargo-path.log").read_text().strip()).resolve(
        strict=True
    )
    if root / "rustup" not in cargo.parents or cargo.name != "cargo":
        raise RuntimeError("Cargo executable escaped isolated Rust home")
    isolated["PATH"] = os.pathsep.join(
        (str(root / "cargo" / "bin"), str(cargo.parent), env["PATH"])
    )
    for tool in ("cargo", "rustc"):
        path = cargo.parent / tool
        setup["setup"][tool] = run(
            root / "work",
            reports,
            f"isolated-{tool}-version",
            [str(path), "-Vv"],
            isolated,
        )
        setup.setdefault("binarySha256", {})[tool] = digest(path)
    if any(setup["setup"][tool]["status"] != "PASS" for tool in ("cargo", "rustc")):
        setup["blocked"] = "Isolated compiler/toolchain version probe failed"
        return isolated
    public = root / "cargo" / "config.toml"
    public.write_text(
        "[net]\ngit-fetch-with-cli = true\n[registry]\nglobal-credential-providers = []\n"
    )
    setup["publicConfigSha256"] = digest(public)
    for tool, version in versions.items():
        command = [
            str(cargo),
            "--config",
            str(public),
            "install",
            "--locked",
            "--version",
            version,
            "--root",
            str(root / "cargo"),
            "--target-dir",
            str(root / "build" / tool),
        ]
        if tool == "cargo-about":
            command.extend(("--features", "cli"))
        command.append(tool)
        setup["setup"][tool] = run(
            root / "work", reports, f"install-{tool}", command, isolated
        )
        if setup["setup"][tool]["status"] == "PASS":
            setup["binarySha256"][tool] = digest(root / "cargo" / "bin" / tool)
        for path in (root / "cargo" / "registry").glob(
            f"src/*/{tool}-{version}/Cargo.lock"
        ):
            setup.setdefault("packageLockSha256", {})[tool] = digest(path)
        for path in (root / "cargo" / "registry").glob(
            f"cache/*/{tool}-{version}.crate"
        ):
            setup.setdefault("packageArchiveSha256", {})[tool] = digest(path)
    setup["ready"] = True
    return isolated


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--provision-tools", action="store_true")
    parser.add_argument("--cleanup-tools", action="store_true")
    args = parser.parse_args()
    if args.cleanup_tools:
        summary = args.reports / "summary.json"
        saved = json.loads(summary.read_text()) if summary.is_file() else {}
        try:
            outcome = cleanup_tooling(args.reports)
        except (OSError, RuntimeError) as error:
            saved["alwaysStepToolingCleanup"] = {"status": "FAIL", "error": str(error)}
            summary.write_text(json.dumps(saved, indent=2) + "\n")
            raise
        if summary.is_file():
            saved["alwaysStepToolingCleanup"] = outcome
            summary.write_text(json.dumps(saved, indent=2) + "\n")
        print(outcome)
        return
    source = args.source.resolve(strict=True)
    reports = args.reports
    expected_reports = Path(os.environ["RUNNER_TEMP"]) / (
        f"trident-source-only-{os.environ['GITHUB_RUN_ID']}-"
        f"{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    if reports != expected_reports or reports.is_symlink():
        raise RuntimeError("Reports must be the exact new run-owned directory")
    reports.mkdir()
    result = {
        "candidate": CANDIDATE,
        "control": os.environ["GITHUB_SHA"],
        "scope": (
            "source-only-job-local-tooling"
            if args.provision_tools
            else "source-only-no-platform-or-package-installation"
        ),
        "checks": {
            name: {"status": "NOT-RUN"} for name in ("shell", "licenses", "notice")
        },
        "newRuntimeResources": 0,
    }

    def save():
        result["totals"] = dict(
            Counter(check["status"] for check in result["checks"].values())
        )
        (reports / "summary.json").write_text(json.dumps(result, indent=2) + "\n")

    save()
    if os.environ["SOURCE_CANDIDATE"] != CANDIDATE:
        raise RuntimeError(
            "Workflow candidate does not match immutable runner contract"
        )
    result["actualCandidate"] = capture(source, "git", "rev-parse", "HEAD")
    result["sourceBefore"] = capture(
        source, "git", "status", "--porcelain=v1", "--untracked-files=all"
    )
    if result["actualCandidate"] != CANDIDATE or result["sourceBefore"]:
        save()
        raise RuntimeError("Candidate must match exactly and start clean")
    if any(
        (source.parent / ".cargo" / name).exists() for name in ("config", "config.toml")
    ):
        raise RuntimeError("Unexpected ancestor Cargo configuration")
    result["securityBefore"] = security_state()
    result["ignoredCargoConfigBefore"] = {
        name: {"exists": (source / ".cargo" / name).exists()}
        for name in ("config", "credentials", "credentials.toml")
    }
    result["inputSha256"] = {
        name: digest(source / name)
        for name in (
            "Makefile",
            "Cargo.toml",
            "Cargo.lock",
            "deny.toml",
            "NOTICE",
            ".cargo/config.toml",
            "packaging/notice/about.toml",
            "packaging/notice/render_notice.py",
            "scripts/cloud-agent/configure-cargo.sh",
        )
    }
    result["shellInputs"] = {
        str(path.relative_to(source)): digest(path)
        for path in sorted(source.rglob("*.sh"))
        if ".git" not in path.relative_to(source).parts
    }
    save()
    env = os.environ.copy()
    if shutil.which("make") and shutil.which("bash"):
        result["checks"]["shell"] = run(
            source, reports, "shell", ["make", "check-sh"], env
        )
    else:
        result["checks"]["shell"] = {
            "status": "BLOCKED",
            "reason": "Existing make and bash are required; nothing installed",
        }
    save()
    global_paths = (
        Path.home() / ".rustup" / "settings.toml",
        Path.home() / ".cargo" / "config",
        Path.home() / ".cargo" / "config.toml",
    )
    result["globalConfigBefore"] = {
        str(path): digest(path) if path.is_file() else None for path in global_paths
    }
    if args.provision_tools:
        env = provision_tools(source, reports, env, result)
        save()
    cargo_ready = False
    result["tools"] = {}
    if not shutil.which("make") or not shutil.which("bash"):
        result["cargoPrerequisite"] = (
            "Existing make and bash are required for public Cargo setup; nothing installed"
        )
    elif args.provision_tools:
        if result["isolatedTooling"]["ready"]:
            env["TRIDENT_CARGO_FEED_MODE"] = "public"
            setup = run(
                source,
                reports,
                "public-cargo-config",
                ["bash", "scripts/cloud-agent/configure-cargo.sh"],
                env,
            )
            result["publicCargoConfig"] = setup
            cargo_ready = setup["status"] == "PASS"
        else:
            result["cargoPrerequisite"] = result["isolatedTooling"]["blocked"]
    elif shutil.which("rustup") and shutil.which("cargo"):
        probe = run(
            source,
            reports,
            "installed-toolchains",
            ["rustup", "toolchain", "list"],
            env,
        )
        installed = (reports / "installed-toolchains.log").read_text()
        result["toolchainProbe"] = probe
        if probe["status"] == "PASS" and any(
            line.split()[0].startswith(TOOLCHAIN + "-")
            for line in installed.splitlines()
            if line.split()
        ):
            env["RUSTUP_TOOLCHAIN"] = TOOLCHAIN
            for tool in ("cargo", "rustc"):
                result["tools"][tool] = run(
                    source, reports, f"{tool}-version", [tool, "--version"], env
                )
            if all(row["status"] == "PASS" for row in result["tools"].values()):
                env["TRIDENT_CARGO_FEED_MODE"] = "public"
                setup = run(
                    source,
                    reports,
                    "public-cargo-config",
                    ["bash", "scripts/cloud-agent/configure-cargo.sh"],
                    env,
                )
                result["publicCargoConfig"] = setup
                cargo_ready = setup["status"] == "PASS"
            else:
                result["cargoPrerequisite"] = (
                    "Existing cargo/rustc version probe failed"
                )
        else:
            result["cargoPrerequisite"] = f"Existing Rust {TOOLCHAIN} is missing"
    else:
        result["cargoPrerequisite"] = "Existing cargo or rustup is missing"
    save()
    for name, tool, version, command in (
        (
            "licenses",
            "cargo-deny",
            "0.16.2",
            ["cargo", "deny", "--all-features", "--workspace", "check", "licenses"],
        ),
        ("notice", "cargo-about", "0.9.2", ["make", "validate-notice"]),
    ):
        reason = None
        if not cargo_ready:
            reason = result.get(
                "cargoPrerequisite", "Public Cargo configuration failed"
            )
        elif (
            args.provision_tools
            and result["isolatedTooling"]["setup"][tool]["status"] != "PASS"
        ):
            reason = f"Isolated {tool} {version} setup failed; see retained install log"
        elif not shutil.which(tool, path=env.get("PATH")):
            reason = f"Existing {tool} {version} is missing; nothing installed"
        else:
            executable = shutil.which(tool, path=env.get("PATH"))
            probe = run(
                source, reports, f"{name}-version", [executable, "--version"], env
            )
            actual = (reports / f"{name}-version.log").read_text().strip()
            result["tools"][tool] = {"version": actual, "probe": probe}
            if probe["status"] != "PASS" or version not in actual.split():
                reason = f"Existing {tool} version is not {version}"
        if reason:
            result["checks"][name] = {
                "status": "BLOCKED",
                "command": command,
                "reason": reason,
            }
        else:
            result["checks"][name] = run(source, reports, name, command, env)
        save()
    for name in ("target/notice.json", "target/NOTICE.generated"):
        path = source / name
        if path.is_file():
            destination = reports / path.name
            shutil.copyfile(path, destination)
            result.setdefault("generatedEvidence", {})[destination.name] = digest(
                destination
            )
    result["sourceAfter"] = capture(
        source, "git", "status", "--porcelain=v1", "--untracked-files=all"
    )
    result["securityAfter"] = security_state()
    result["inputSha256After"] = {
        name: digest(source / name) for name in result["inputSha256"]
    }
    config = source / ".cargo" / "config"
    result["ignoredCargoConfigAfter"] = {
        "exists": config.exists(),
        "sha256": digest(config) if config.is_file() else None,
        "scope": "generated-public-job-local-config-not-tracked-source",
    }
    if "publicCargoConfig" in result and config.is_file():
        shutil.copyfile(config, reports / "generated-public-cargo-config.txt")
    result["sourceUnchanged"] = (
        capture(source, "git", "rev-parse", "HEAD") == CANDIDATE
        and not result["sourceAfter"]
        and result["inputSha256"] == result["inputSha256After"]
    )
    result["securityUnchanged"] = result["securityBefore"] == result["securityAfter"]
    result["globalConfigAfter"] = {
        str(path): digest(path) if path.is_file() else None for path in global_paths
    }
    result["globalConfigUnchanged"] = (
        result["globalConfigBefore"] == result["globalConfigAfter"]
    )
    save()
    if args.provision_tools and "root" in result["isolatedTooling"]:
        try:
            result["isolatedTooling"]["cleanup"] = cleanup_tooling(reports)
        except (OSError, RuntimeError) as error:
            result["isolatedTooling"]["cleanup"] = {
                "status": "FAIL",
                "error": str(error),
            }
            save()
            raise
    result["cleanup"] = (
        "No guests, Docker, pools, mounts, policy modules or infrastructure created; "
        "generated evidence retained, ordinary disposable runner recycling only"
    )
    save()
    print(json.dumps(result, indent=2))
    if (
        not result["sourceUnchanged"]
        or not result["securityUnchanged"]
        or not result["globalConfigUnchanged"]
    ):
        raise SystemExit(1)
    raise SystemExit(0 if result["totals"] == {"PASS": 3} else 1)


if __name__ == "__main__":
    main()
