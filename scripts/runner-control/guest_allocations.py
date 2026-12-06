"""Bounded, metadata-only sampling of one B2 guest's owned allocations.

Unix runtime only. Results are point-in-time observations, not an atomic
snapshot or proof that guest allocations caused filesystem exhaustion.
"""

import os
import re
import stat
import time

MAX_ENTRIES = 64
BLOCK_BYTES = 512  # POSIX st_blocks counts 512-byte blocks.
NAMESPACE_PATTERN = re.compile(
    r"trident-(?:b2-[0-9a-f]{32}|b3-[0-9]+-[0-9]+-[a-z0-9]+(?:-[a-z0-9]+)*)",
    re.ASCII,
)
STORAGE_DIRECTORY_PATTERN = re.compile(
    r"/mnt/storage/trident-(?:functional|e2e)-[0-9]+-[0-9]+/guest-storage",
    re.ASCII,
)


class _MeasurementError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _identity(metadata):
    return metadata.st_dev, metadata.st_ino, stat.S_IFMT(metadata.st_mode)


def _error_record(error):
    if isinstance(error, _MeasurementError):
        return {"code": error.code, "message": str(error)}
    return {
        "code": type(error).__name__,
        "errno": getattr(error, "errno", None),
        "message": str(error),
    }


def _require_identity(before, after):
    if _identity(before) != _identity(after):
        raise _MeasurementError(
            "entry_changed", "Entry identity changed during sampling"
        )


def _measure_file(directory_fd, name):
    before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if stat.S_ISLNK(before.st_mode):
        raise _MeasurementError("symlink_rejected", f"Symlink rejected: {name}")
    if not stat.S_ISREG(before.st_mode):
        raise _MeasurementError(
            "non_regular_entry", f"Non-regular entry rejected: {name}"
        )
    # NONBLOCK avoids a hang if a regular file is replaced with a FIFO before open.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        metadata = os.fstat(fd)
        _require_identity(before, metadata)
        if not stat.S_ISREG(metadata.st_mode):
            raise _MeasurementError(
                "non_regular_entry", f"Non-regular entry rejected: {name}"
            )
        _require_identity(
            metadata, os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        )
        return {
            "filename": name,
            "size_bytes": metadata.st_size,
            "allocated_bytes": metadata.st_blocks * BLOCK_BYTES,
            "st_dev": metadata.st_dev,
            "inode": metadata.st_ino,
        }
    finally:
        os.close(fd)


def _measure_path(path):
    result = {
        "path": path,
        "status": "error",
        "files": [],
        "entries_observed": 0,
        "entry_limit": MAX_ENTRIES,
        "truncated": False,
        "apparent_bytes": None,
        "allocated_bytes": None,
        "sparse_file_bytes": None,
    }
    descriptors = []
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptors.append(os.open("/", flags))
        components = path.strip("/").split("/")
        anchors = []
        for name in components:
            parent_fd = descriptors[-1]
            try:
                before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                for anchor_name, anchor_fd, anchor_metadata in anchors:
                    _require_identity(
                        anchor_metadata,
                        os.stat(anchor_name, dir_fd=anchor_fd, follow_symlinks=False),
                    )
                result["status"] = "absent"
                return result
            if stat.S_ISLNK(before.st_mode):
                raise _MeasurementError(
                    "symlink_rejected", "Directory component is a symlink"
                )
            if not stat.S_ISDIR(before.st_mode):
                raise _MeasurementError(
                    "not_directory", "Directory component is not a directory"
                )
            fd = os.open(name, flags, dir_fd=parent_fd)
            descriptors.append(fd)
            _require_identity(before, os.fstat(fd))
            anchors.append((name, parent_fd, before))
        fd = descriptors[-1]
        with os.scandir(fd) as entries:
            for entry in entries:
                result["entries_observed"] += 1
                if result["entries_observed"] > MAX_ENTRIES:
                    result["truncated"] = True
                    raise _MeasurementError(
                        "entry_limit_exceeded",
                        "Owned directory exceeds the entry limit",
                    )
                result["files"].append(_measure_file(fd, entry.name))
        # Retained descriptors prevent redirection; rechecking detects an ancestor
        # renamed or replaced while its original directory remained open.
        for name, parent_fd, before in anchors:
            _require_identity(
                before, os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            )
        result["files"].sort(key=lambda item: item["filename"])
        result["apparent_bytes"] = sum(item["size_bytes"] for item in result["files"])
        result["allocated_bytes"] = sum(
            item["allocated_bytes"] for item in result["files"]
        )
        # This is unallocated apparent capacity, not a claim about physical storage.
        result["sparse_file_bytes"] = sum(
            max(0, item["size_bytes"] - item["allocated_bytes"])
            for item in result["files"]
        )
        result["status"] = "ok"
    except (OSError, AttributeError, _MeasurementError) as error:
        result["error"] = _error_record(error)
    finally:
        for fd in reversed(descriptors):
            try:
                os.close(fd)
            except OSError as error:
                result["status"] = "error"
                result.setdefault("error", _error_record(error))
                result["apparent_bytes"] = None
                result["allocated_bytes"] = None
                result["sparse_file_bytes"] = None
    return result


def sample(namespace, storage_directory=None):
    """Return metadata-only JSON; reject invalid inputs before any I/O.

    None retains the legacy root paths. A selected functional storage base
    changes only the guest paths; statvfs still measures actual root pressure.
    """
    if not isinstance(namespace, str) or NAMESPACE_PATTERN.fullmatch(namespace) is None:
        raise ValueError(
            "Expected an exact B2 namespace or run-and-profile-owned B3 namespace"
        )
    if namespace.startswith("trident-b3-"):
        parts = namespace.split("-", 5)
        expected = f"/mnt/storage/trident-e2e-{parts[2]}-{parts[3]}/guest-storage"
        if storage_directory != expected:
            raise ValueError("B3 storage must match the namespace run and attempt")
    elif storage_directory is not None and (
        not isinstance(storage_directory, str)
        or not storage_directory.startswith("/mnt/storage/trident-functional-")
    ):
        raise ValueError("B2 storage must retain its functional run directory")
    if storage_directory is None:
        libvirt_path = f"/var/lib/libvirt/{namespace}"
        nvram_path = f"/var/lib/{namespace}-nvram"
    else:
        if (
            not isinstance(storage_directory, str)
            or STORAGE_DIRECTORY_PATTERN.fullmatch(storage_directory) is None
        ):
            raise ValueError(
                "Expected storage directory /mnt/storage/trident-functional-"
                "<run digits>-<attempt digits>/guest-storage"
            )
        libvirt_path = f"{storage_directory}/{namespace}"
        nvram_path = f"{storage_directory}/{namespace}-nvram"
    root = {"path": "/", "status": "error"}
    try:
        metadata = os.statvfs("/")
        root.update(
            status="ok",
            total_bytes=metadata.f_blocks * metadata.f_frsize,
            free_bytes=metadata.f_bfree * metadata.f_frsize,
            available_bytes=metadata.f_bavail * metadata.f_frsize,
        )
    except (OSError, AttributeError) as error:
        root["error"] = _error_record(error)
    paths = {
        "libvirt": _measure_path(libvirt_path),
        "nvram": _measure_path(nvram_path),
    }
    return {
        "namespace": namespace,
        "sampled_at_unix_seconds": time.time(),
        "status": (
            "ok"
            if root["status"] == "ok"
            and all(item["status"] in ("ok", "absent") for item in paths.values())
            else "error"
        ),
        "root_filesystem": root,
        "paths": paths,
    }
