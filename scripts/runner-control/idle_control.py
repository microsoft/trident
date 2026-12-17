"""Foreground Linux idle control; reuse one reports directory for segments 0..10.

Example (all eleven segments in ONE job on the same worker, serial invocations):
  python idle_control.py --reports reports --snapshot
  python idle_control.py --reports reports --segment 0 --seconds 300
Repeat segments 1..10, uploading reports after each invocation, then snapshot.
Uploads do not count toward the 3300 seconds of measured segment residence.
This observes host continuity, not workflow pool placement or runner-job identity.
Listener continuity is enforced; worker identity changes are explicitly recorded.
For one foreground step, use a fresh reports directory and --single-step:
  python idle_control.py --reports reports --single-step
Snapshots/uploads may surround that invocation, never interrupt its residence.
Telemetry still runs at most 60 seconds apart; this is not silent inactivity.
--runner-unit overrides cgroup
discovery when needed. Error counts describe bounded log tails, not complete logs
or cumulative events; zero counts do not establish absence of runner errors.
Each sample also makes one unauthenticated TCP connection to github.com:443.
Version metadata is a candidate only; deployed version is not confirmed here.
Renewal expiry accepts ISO, or numeric DateTimeOffset with an explicit offset
when the same bounded log tail declares invariant/en-US culture. Otherwise null.
Cgroup-v2 counters cover only the listener's observed group, not host headroom,
other groups or ancestors. Missing/limited metrics do not establish zero events.
Groups can be recreated at the same observed path; counters are per sample.
--observe-command runs the remaining argv directly (no shell evaluation), with
15-second foreground sampling and a --seconds deadline (default/max 3600).
Take --snapshot before setup. Observation records continuity failures without
rebasing or stopping the command; subsequent snapshots/idle controls stay strict.
Command output inherits the caller's streams; argv/output are not stored here.
The foreground child owns a session/group (Python 3.10-compatible). Cancellation
keeps its leader unreaped until group escalation, preventing PID/group-ID reuse.
--guest-state reads namespace and optional owned storageDirectory from a bounded
run-owned summary, then samples its reviewed helper. Missing state remains pending;
input contents and raw helper error messages are never exported.
filesystem describes report storage; root_filesystem always describes /.
--scheduled-events opts into bounded scheduled-event metadata on every sample.
--command-cleanup-grace selects 1..600 seconds (default 5) for the observed
command process group only, never functional VM/resource verification.
"""

import argparse
from datetime import datetime
import errno
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid

SCHEMA = 1
SEGMENT_COUNT = 11
DEFAULT_SECONDS = 300
SINGLE_STEP_SECONDS = SEGMENT_COUNT * DEFAULT_SECONDS
MAX_SAMPLE_SLEEP = 60
COMMAND_TIMEOUT = 5
TEXT_LIMIT = 65536
PROCESS_LIMIT = 64
CONNECT_TIMEOUT = 3
PROBE_PROCESS_TIMEOUT = 4
LOG_FILE_LIMIT = 2
LOG_BYTE_LIMIT = 65536
LOG_DIRECTORY_LIMIT = 512
CGROUP_BYTE_LIMIT = 4096
CGROUP_DEPTH_LIMIT = 64
OBSERVATION_SAMPLE_SECONDS = 15
OBSERVATION_LIMIT_SECONDS = 3600
COMMAND_REAP_SECONDS = 5
DEFAULT_COMMAND_CLEANUP_GRACE = 5
MAX_COMMAND_CLEANUP_GRACE = 600
GUEST_STATE_BYTE_LIMIT = 128 * 1024
GUEST_STORAGE_DIRECTORY_PATTERN = re.compile(
    r"/mnt/storage/trident-(?:functional|e2e)-[0-9]+-[0-9]+/guest-storage",
    re.ASCII,
)
GUEST_ERROR_CODES = {
    "entry_changed", "symlink_rejected", "non_regular_entry",
    "not_directory", "entry_limit_exceeded", "FileNotFoundError",
    "PermissionError", "NotADirectoryError", "IsADirectoryError",
    "BlockingIOError", "TimeoutError", "OSError", "AttributeError",
}
CGROUP_METRICS = {
    "memory.current": None,
    "memory.high": None,
    "memory.max": None,
    "memory.events": ("low", "high", "max", "oom", "oom_kill", "oom_group_kill"),
    "pids.current": None,
    "pids.max": None,
    "pids.events": ("max",),
}
CGROUP_MAX_METRICS = ("memory.high", "memory.max", "pids.max")
UNIT_PATTERN = re.compile(r"[A-Za-z0-9_.@:\\-]+\.service")
ISO_TIMESTAMP = (
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}" r"(?:\.\d{1,7})?(?:Z|[+-]\d{2}:\d{2})"
)
TIMESTAMP_PATTERN = re.compile(rf"^\[?({ISO_TIMESTAMP})(?=\s|\])")
RUNNER_VERSION_HEADER = re.compile(
    rf"^\[({ISO_TIMESTAMP}) INFO Runner\] "
    r"(?:Version: (\d{1,3}\.\d{1,3}\.\d{1,3})|"
    r"Runner version: '(\d{1,3}\.\d{1,3}\.\d{1,3})')\s*$"
)
RUNNER_CULTURE_HEADER = re.compile(
    rf"^\[({ISO_TIMESTAMP}) INFO Runner\] Culture: (en-US)?\s*$"
)
VALID_TILL_PATTERN = re.compile(
    rf"\bvalid till\s*[:=]?\s*['\"]?({ISO_TIMESTAMP})(?=$|[\s'\",;\]])",
    re.IGNORECASE,
)
# Tagged v2.338.2 interpolates DateTimeOffset without an ISO format specifier.
# Accept only numeric invariant/en-US forms with an explicit offset, not guesses
# at arbitrary localized dates or timezone-free timestamps.
RUNNER_VALID_TILL_PATTERN = re.compile(
    r"\bvalid till\s+"
    r"(\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}:\d{2}"
    r"(?: [AP]M)? [+-]\d{2}:\d{2})(?=$|[\s'\",;\]])"
)
RUN_SERVICE_RENEWAL = re.compile(
    r"\bSuccessfully renew job "
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}, job is valid till\b"
)
CLASSIC_RENEWAL = re.compile(
    r"\bSuccessfully renew job request [0-9]{1,20}, job is valid till\b"
)
ERROR_PATTERN = re.compile(
    r"\b(?:err|error|warn|warning|exception|failed|failure|[A-Za-z]+Exception)\b",
    re.IGNORECASE,
)
CATEGORY_PATTERNS = {
    "renewal": re.compile(
        r"\b(?:renew|renewal|renewing|renewed|RenewJob|RenewAgentRequest)\b",
        re.IGNORECASE,
    ),
    "session": re.compile(
        r"\b(?:session|TaskAgentSessionExpiredException|"
        r"TaskAgentSessionConflictException)\b",
        re.IGNORECASE,
    ),
    "lease": re.compile(r"\blease\b", re.IGNORECASE),
    "auth": re.compile(
        r"\b(?:auth|authentication|authorization|unauthorized|forbidden|"
        r"credentials?|401|403)\b",
        re.IGNORECASE,
    ),
    "heartbeat": re.compile(r"\bheartbeat\b", re.IGNORECASE),
}
FIXED_EVENT_PATTERNS = {
    "renewal_success": re.compile(r"\bSuccessfully renew job\b", re.IGNORECASE),
    "renewal_failed": re.compile(r"\bFailed to renew job\b", re.IGNORECASE),
    "null_reference_exception": re.compile(r"\bNullReferenceException\b"),
    "renewal_retry_exhausted": re.compile(
        r"\bLock renewal has run out of retry\b", re.IGNORECASE
    ),
    "cancel_request": re.compile(r"\bCancelRequest\b"),
    "abandoned": re.compile(r"\bAbandoned\b"),
    "worker_dispatch_failed": re.compile(r"\bWorkerDispatch failed\b", re.IGNORECASE),
}
SERVICE_PROPERTIES = (
    "ActiveState",
    "SubState",
    "MainPID",
    "NRestarts",
    "ExecMainStartTimestampMonotonic",
    "MemoryMax",
    "MemoryHigh",
    "TasksMax",
    "KillMode",
    "RuntimeMaxUSec",
    "WatchdogUSec",
)


class ControlError(RuntimeError):
    pass


def atomic_json(path, value):
    """Same-directory replacement leaves either the previous or new checkpoint."""
    staging = path.with_name(path.name + ".pending")
    with staging.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    staging.replace(path)


def read_text(path):
    try:
        with Path(path).open(encoding="utf-8") as stream:
            text = stream.read(TEXT_LIMIT + 1)
        return {"text": text[:TEXT_LIMIT], "truncated": len(text) > TEXT_LIMIT}
    except OSError as error:
        return {"error": type(error).__name__}


def read_command(arguments):
    try:
        result = subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"error": type(error).__name__}
    if result.returncode:
        # Do not publish stderr or command arguments in diagnostic artifacts.
        return {"returncode": result.returncode}
    return {
        "text": result.stdout[:TEXT_LIMIT],
        "truncated": len(result.stdout) > TEXT_LIMIT,
    }


def read_guest_state(path):
    parts = os.path.abspath(os.fspath(path)).split("/")
    directory = descriptor = None
    try:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        directory = os.open("/", directory_flags)
        for component in parts[1:-1]:
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=directory,
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ControlError("guest state is not a regular file")
        data = b""
        while len(data) <= GUEST_STATE_BYTE_LIMIT:
            chunk = os.read(descriptor, GUEST_STATE_BYTE_LIMIT + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return data
    finally:
        try:
            if descriptor is not None:
                os.close(descriptor)
        finally:
            if directory is not None:
                os.close(directory)


def sample_guest_state(path):
    result = {"namespace": None}
    try:
        data = read_guest_state(path)
    except FileNotFoundError:
        return {**result, "status": "pending_state"}
    except ControlError:
        return {**result, "status": "state_not_regular"}
    except OSError as error:
        return {
            **result,
            "status": (
                "state_symlink_rejected" if error.errno == errno.ELOOP
                else "state_read_error"
            ),
            "error_class": type(error).__name__,
        }
    if len(data) > GUEST_STATE_BYTE_LIMIT:
        return {**result, "status": "state_truncated"}
    try:
        summary = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return {**result, "status": "state_invalid_json"}
    import guest_allocations

    namespace = summary.get("namespace") if isinstance(summary, dict) else None
    if (
        not isinstance(namespace, str)
        or guest_allocations.NAMESPACE_PATTERN.fullmatch(namespace) is None
    ):
        return {**result, "status": "state_invalid_namespace"}
    storage_directory = summary.get("storageDirectory")
    if storage_directory is not None and (
        not isinstance(storage_directory, str)
        or GUEST_STORAGE_DIRECTORY_PATTERN.fullmatch(storage_directory) is None
    ):
        return {"namespace": namespace, "status": "state_invalid_storage_directory"}
    try:
        result = (
            guest_allocations.sample(namespace)
            if storage_directory is None
            else guest_allocations.sample(namespace, storage_directory=storage_directory)
        )
    except (OSError, ValueError, AttributeError, TypeError) as error:
        return {
            "namespace": namespace, "status": "helper_error",
            "error_class": type(error).__name__,
        }
    # The reviewed helper reports useful errno/codes, but OS exception text can
    # include arbitrary paths. Retain only enumerated error metadata.
    for item in [result.get("root_filesystem", {}), *result.get("paths", {}).values()]:
        error = item.get("error")
        if error:
            item["error"] = {
                "code": (
                    error.get("code") if error.get("code") in GUEST_ERROR_CODES
                    else "measurement_error"
                ),
                "errno": error.get("errno") if isinstance(error.get("errno"), int) else None,
            }
    return result


def process_identity(pid):
    stat = read_text(f"/proc/{pid}/stat")
    if "text" not in stat or stat["truncated"]:
        raise ControlError("runner process stat unavailable")
    text = stat["text"]
    opening, closing = text.find("("), text.rfind(")")
    fields = text[closing + 1 :].split()
    if opening < 0 or closing <= opening or len(fields) < 20:
        raise ControlError("runner process stat invalid")
    cgroup = read_text(f"/proc/{pid}/cgroup")
    if "text" not in cgroup or cgroup["truncated"]:
        raise ControlError("runner process cgroup unavailable")
    return {
        "pid": pid,
        "name": text[opening + 1 : closing],
        "parent_pid": int(fields[1]),
        "starttime_ticks": int(fields[19]),
        "cgroup": cgroup["text"].splitlines(),
    }


def runner_processes(pid):
    """Follow only this invocation's ancestry, never unrelated runner processes."""
    result = {"listener": None, "worker": None}
    visited = set()
    try:
        for _ in range(64):
            if pid <= 0:
                break
            if pid in visited:
                raise ControlError("runner process ancestry cycle")
            visited.add(pid)
            identity = process_identity(pid)
            name = identity["name"]
            if name == "Runner.Worker" and result["worker"] is None:
                result["worker"] = identity
            if name == "Runner.Listener":
                result["listener"] = identity
                break
            pid = identity["parent_pid"]
        if result["listener"] is None:
            raise ControlError("runner listener not found in invocation ancestry")
    except (ControlError, ValueError) as error:
        result["error"] = (
            str(error) if isinstance(error, ControlError) else "invalid process fields"
        )
    return result


def discover_runner_unit(listener):
    candidates = set()
    if listener:
        for cgroup in listener.get("cgroup", []):
            for component in cgroup.split("/")[-64:]:
                if UNIT_PATTERN.fullmatch(component):
                    candidates.add(component)
    if len(candidates) != 1:
        raise ControlError("runner unit discovery unavailable; supply --runner-unit")
    return candidates.pop()


def cgroup_error(error):
    status = (
        "missing"
        if isinstance(error, FileNotFoundError)
        else "permission_denied"
        if isinstance(error, PermissionError)
        else "inaccessible"
    )
    return {"status": status, "error_class": type(error).__name__}


def parse_cgroup_metric(name, data):
    if name not in CGROUP_METRICS:
        raise ControlError("cgroup metric not allowed")
    if len(data) > CGROUP_BYTE_LIMIT:
        return {"status": "truncated"}
    try:
        text = data.decode("ascii").strip()
    except UnicodeDecodeError:
        return {"status": "invalid"}

    def counter(value):
        if not re.fullmatch(r"[0-9]{1,20}", value):
            raise ValueError
        parsed = int(value)
        if parsed > (1 << 64) - 1:
            raise ValueError
        return parsed

    keys = CGROUP_METRICS[name]
    try:
        if keys is None:
            value = "max" if name in CGROUP_MAX_METRICS and text == "max" else counter(text)
            return {"status": "ok", "value": value}
        counts = {}
        for line in text.splitlines():
            fields = line.split()
            if not fields or fields[0] not in keys:
                continue
            if len(fields) != 2 or fields[0] in counts:
                raise ValueError
            counts[fields[0]] = counter(fields[1])
        missing = [key for key in keys if key not in counts]
        return {
            "status": "partial" if missing else "ok",
            "counts": counts,
            "missing_keys": missing,
        }
    except ValueError:
        return {"status": "invalid"}


def open_cgroup_directory(components):
    # Descriptor-relative traversal rejects symlinks at every ancestor, including
    # the mount root, and cannot be redirected by a concurrent path replacement.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", flags)
    try:
        for component in ("sys", "fs", "cgroup", *components):
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except OSError:
        os.close(descriptor)
        raise


def read_cgroup_metric(directory, name):
    if name not in CGROUP_METRICS:
        raise ControlError("cgroup metric not allowed")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    descriptor = os.open(name, flags, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return {"status": "not_regular"}
        data = b""
        while len(data) <= CGROUP_BYTE_LIMIT:
            chunk = os.read(descriptor, CGROUP_BYTE_LIMIT + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return parse_cgroup_metric(name, data)
    finally:
        os.close(descriptor)


def listener_cgroup_metrics(listener):
    result = {"status": "unavailable", "scope": "exact_listener_cgroup_v2", "metrics": {}}
    records = listener.get("cgroup", []) if listener else []
    unified = [record[3:] for record in records if record.startswith("0::")]
    if len(unified) != 1:
        return result
    path = unified[0]
    components = path[1:].split("/") if path != "/" else []
    if (
        not path.startswith("/")
        or len(path) > CGROUP_BYTE_LIMIT
        or len(components) > CGROUP_DEPTH_LIMIT
        or any(
            component in ("", ".", "..")
            or "\\" in component
            or any(ord(character) < 32 or ord(character) == 127 for character in component)
            for component in components
        )
    ):
        return {**result, "status": "invalid_observed_path"}
    result["observed_cgroup"] = path
    try:
        directory = open_cgroup_directory(components)
    except OSError as error:
        return {**result, **cgroup_error(error)}
    try:
        for name in CGROUP_METRICS:
            try:
                metric = read_cgroup_metric(directory, name)
            except OSError as error:
                metric = cgroup_error(error)
            result["metrics"][name] = metric
    finally:
        os.close(directory)
    result["status"] = (
        "ok"
        if all(metric["status"] == "ok" for metric in result["metrics"].values())
        else "partial"
    )
    return result


def connectivity_probe():
    start = time.monotonic()
    error_class = None
    try:
        with socket.create_connection(("github.com", 443), timeout=CONNECT_TIMEOUT):
            pass
    except OSError as error:
        error_class = type(error).__name__
    return {
        "success": error_class is None,
        "error_class": error_class,
        "duration_seconds": max(0, time.monotonic() - start),
    }


def bounded_connectivity_probe():
    # A foreground child deadline bounds DNS resolution as well as TCP connect.
    start = time.monotonic()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                "--connectivity-only",
            ],
            capture_output=True,
            text=True,
            timeout=PROBE_PROCESS_TIMEOUT,
            check=False,
        )
        if result.returncode or len(result.stdout) > 1024:
            raise ControlError("probe process failed")
        probe = json.loads(result.stdout)
        if not isinstance(probe, dict):
            raise ControlError("probe output invalid")
        allowed_errors = {
            None,
            "OSError",
            "TimeoutError",
            "gaierror",
            "herror",
            "ConnectionRefusedError",
            "ConnectionResetError",
            "ConnectionAbortedError",
        }
        if (
            type(probe.get("success")) is not bool
            or probe.get("error_class") not in allowed_errors
        ):
            raise ControlError("probe output invalid")
        return {
            "success": probe["success"],
            "error_class": probe["error_class"],
            "duration_seconds": max(0, time.monotonic() - start),
        }
    except (OSError, subprocess.TimeoutExpired, ControlError, ValueError, TypeError):
        return {
            "success": False,
            "error_class": "ProbeUnavailable",
            "duration_seconds": max(0, time.monotonic() - start),
        }


def parsed_timestamp(value):
    try:
        return (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            .isoformat()
            .replace("+00:00", "Z")
        )
    except ValueError:
        return None


def later_renewal(previous, candidate):
    if candidate is None:
        return previous
    if previous is None or datetime.fromisoformat(
        candidate["timestamp"].replace("Z", "+00:00")
    ) > datetime.fromisoformat(previous["timestamp"].replace("Z", "+00:00")):
        return candidate
    return previous


def renewal_valid_till(line, numeric_culture_confirmed=False):
    match = VALID_TILL_PATTERN.search(line)
    if match:
        return parsed_timestamp(match[1])
    match = (
        RUNNER_VALID_TILL_PATTERN.search(line) if numeric_culture_confirmed else None
    )
    if match:
        value = match[1]
        pattern = (
            "%m/%d/%Y %I:%M:%S %p %z"
            if "M " in value
            else "%m/%d/%Y %H:%M:%S %z"
        )
        try:
            return datetime.strptime(value, pattern).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    return None


def error_counts(data):
    """Only enumerated categories, validated ISO timestamps and counts escape."""
    counts = {category: 0 for category in CATEGORY_PATTERNS | FIXED_EVENT_PATTERNS}
    timestamp_counts = {}
    last_success = None
    version_headers = set()
    numeric_culture_confirmed = False
    for line in data[:LOG_BYTE_LIMIT].decode("utf-8", errors="replace").splitlines():
        culture = RUNNER_CULTURE_HEADER.fullmatch(line)
        if culture and parsed_timestamp(culture[1]):
            numeric_culture_confirmed = True
        header = RUNNER_VERSION_HEADER.fullmatch(line)
        if header and parsed_timestamp(header[1]):
            version_headers.add(header[2] or header[3])
        categories = [
            category
            for category, pattern in FIXED_EVENT_PATTERNS.items()
            if pattern.search(line)
        ]
        if ERROR_PATTERN.search(line):
            categories += [
                category
                for category, pattern in CATEGORY_PATTERNS.items()
                if pattern.search(line)
            ]
        if not categories:
            continue
        timestamp = None
        match = TIMESTAMP_PATTERN.match(line)
        if match:
            timestamp = parsed_timestamp(match[1])
        if "renewal_success" in categories and timestamp:
            last_success = later_renewal(
                last_success,
                {
                    "timestamp": timestamp,
                    "valid_till": renewal_valid_till(line, numeric_culture_confirmed),
                    "path": (
                        "run_service"
                        if RUN_SERVICE_RENEWAL.search(line)
                        else "classic"
                        if CLASSIC_RENEWAL.search(line)
                        else "unknown"
                    ),
                },
            )
        for category in categories:
            counts[category] += 1
            if timestamp:
                bucket = timestamp_counts.setdefault(timestamp, {})
                bucket[category] = bucket.get(category, 0) + 1
    return {
        "category_counts": counts,
        "timestamp_counts": timestamp_counts,
        "last_successful_renewal": last_success,
        "runner_version_headers": sorted(version_headers),
    }


def read_log_tail(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ControlError("log is not a regular file")
        offset = max(0, metadata.st_size - LOG_BYTE_LIMIT)
        os.lseek(descriptor, offset, os.SEEK_SET)
        data = os.read(descriptor, LOG_BYTE_LIMIT)
        if offset:
            # Exclude the partial first line rather than misclassifying a fragment.
            _, separator, data = data.partition(b"\n")
            if not separator:
                data = b""
        return data
    finally:
        os.close(descriptor)


def runner_error_counts(listener):
    result = {
        "status": "ok",
        "scope": "bounded_tail_per_sample_not_cumulative",
        "source_count": 0,
        "directory_limited": False,
        "sources": [],
        "last_successful_renewal": None,
    }
    try:
        if not listener:
            raise ControlError("listener unavailable")
        executable = Path(os.readlink(f"/proc/{listener['pid']}/exe"))
        directory = executable.parent.parent / "_diag"
        newest = []
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= LOG_DIRECTORY_LIMIT:
                    result["directory_limited"] = True
                    result["status"] = "partial"
                    break
                if not re.fullmatch(r"(?:Runner|Worker)_[^/\\]+\.log", entry.name):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                newest.append(
                    (entry.stat(follow_symlinks=False).st_mtime_ns, entry.path)
                )
                newest.sort(key=lambda item: item[0], reverse=True)
                del newest[LOG_FILE_LIMIT:]
        if not newest:
            result["status"] = "no_files"
        for _, path in newest:
            try:
                source = {"status": "ok", **error_counts(read_log_tail(path))}
                result["last_successful_renewal"] = later_renewal(
                    result["last_successful_renewal"], source["last_successful_renewal"]
                )
            except (OSError, ControlError) as error:
                source = {"status": "inaccessible", "error_class": type(error).__name__}
                result["status"] = "partial"
            result["sources"].append(source)
        result["source_count"] = len(newest)
    except (OSError, ControlError, KeyError) as error:
        result["status"] = "inaccessible"
        result["error_class"] = type(error).__name__
    return result


def runner_version(listener, log_capture=None):
    """Record declared application metadata, never infer deployment from a path."""
    result = {
        "status": "unconfirmed",
        "metadata_source": "listener_deps_json",
        "exact_deployed_version_confirmed": False,
    }
    versions = {
        version
        for source in (log_capture or {}).get("sources", [])
        for version in source.get("runner_version_headers", [])
        if re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,3}", version)
    }
    if len(versions) == 1:
        return {
            **result,
            "status": "metadata_candidate",
            "metadata_source": "bounded_listener_log_header",
            "declared_version": versions.pop(),
        }
    if len(versions) > 1:
        return {**result, "status": "ambiguous_log_headers"}
    try:
        if not listener:
            raise ControlError("listener unavailable")
        executable = Path(os.readlink(f"/proc/{listener['pid']}/exe"))
        metadata = read_text(executable.parent / "Runner.Listener.deps.json")
        if "text" not in metadata or metadata.get("truncated"):
            result["status"] = "inaccessible_or_bounded"
            return result
        libraries = json.loads(metadata["text"]).get("libraries", {})
        versions = set()
        for library in libraries:
            match = re.fullmatch(
                r"Runner\.Listener/(\d{1,3}\.\d{1,3}\.\d{1,3})", library
            )
            if match:
                versions.add(match[1])
        if len(versions) == 1:
            result["status"] = "metadata_candidate"
            result["declared_version"] = versions.pop()
    except (
        OSError,
        ControlError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
    ) as error:
        result["status"] = "inaccessible_or_invalid"
        result["error_class"] = type(error).__name__
    return result


def collect(reports, unit, original_listener=None):
    boot = read_text("/proc/sys/kernel/random/boot_id")
    uptime = read_text("/proc/uptime")
    sample = {
        "wall_time_unix": time.time(),
        "monotonic_seconds": time.monotonic(),
        "pid": os.getpid(),
        "boot_id": boot.get("text", "").strip(),
        "boot_id_read": boot,
        "uptime": uptime,
        "meminfo": read_text("/proc/meminfo"),
        "pressure": {
            resource: read_text(f"/proc/pressure/{resource}")
            for resource in ("cpu", "memory", "io")
        },
        "runner_processes": runner_processes(os.getpid()),
    }
    diagnostic_listener = sample["runner_processes"].get("listener")
    if original_listener is not None:
        try:
            original_present = (
                process_identity(original_listener["pid"]) == original_listener
            )
        except (ControlError, OSError, KeyError, ValueError):
            original_present = False
        diagnostic_listener = original_listener if original_present else None
        sample["original_listener_status"] = (
            "identity_verified" if original_present else "unavailable_or_changed"
        )
    sample["error_event_capture"] = runner_error_counts(diagnostic_listener)
    sample["listener_cgroup"] = listener_cgroup_metrics(
        original_listener or diagnostic_listener
    )
    sample["runner_version"] = runner_version(
        diagnostic_listener, sample["error_event_capture"]
    )
    sample["connectivity"] = bounded_connectivity_probe()
    try:
        filesystem = os.statvfs(reports)
        sample["filesystem"] = {
            "device": os.stat(reports).st_dev,
            "free_bytes": filesystem.f_bfree * filesystem.f_frsize,
            "available_bytes": filesystem.f_bavail * filesystem.f_frsize,
            "free_inodes": filesystem.f_ffree,
        }
    except OSError as error:
        sample["filesystem"] = {"error": type(error).__name__}
    try:
        root = os.statvfs("/")
        sample["root_filesystem"] = {
            "status": "ok",
            "device": os.stat("/").st_dev,
            "total_bytes": root.f_blocks * root.f_frsize,
            "free_bytes": root.f_bfree * root.f_frsize,
            "available_bytes": root.f_bavail * root.f_frsize,
            "free_inodes": root.f_ffree,
        }
    except OSError as error:
        sample["root_filesystem"] = {
            "status": "inaccessible", "error_class": type(error).__name__
        }
    processes = read_command(["ps", "-eo", "comm="])
    if "text" in processes:
        names = processes.pop("text").splitlines()
        processes["names"] = names[:PROCESS_LIMIT]
        processes["truncated"] |= len(names) > PROCESS_LIMIT
    sample["processes"] = processes
    service = read_command(
        [
            "systemctl",
            "show",
            "--no-pager",
            "--property=" + ",".join(SERVICE_PROPERTIES),
            "--",
            unit,
        ]
    )
    if "text" in service:
        properties = {}
        for line in service.pop("text").splitlines():
            key, separator, value = line.partition("=")
            if separator and key in SERVICE_PROPERTIES:
                properties[key] = value
        service["properties"] = properties
    sample["runner_service"] = service
    return sample


def verify_identity(state, sample):
    boot = sample.get("boot_id")
    monotonic = sample.get("monotonic_seconds")
    wall = sample.get("wall_time_unix")
    if not boot:
        raise ControlError("kernel boot ID unavailable")
    if (
        not isinstance(monotonic, (int, float))
        or not math.isfinite(monotonic)
        or monotonic < 0
        or not isinstance(wall, (int, float))
        or not math.isfinite(wall)
    ):
        raise ControlError("invalid clock sample")
    try:
        uptime = float(sample["uptime"]["text"].split()[0])
    except (KeyError, ValueError, IndexError, TypeError):
        raise ControlError("uptime unavailable") from None
    if not math.isfinite(uptime) or uptime < 0:
        raise ControlError("invalid uptime")
    processes = sample.get("runner_processes", {})
    if processes.get("error") or not processes.get("listener"):
        raise ControlError("runner listener identity unavailable")
    if not processes.get("worker"):
        raise ControlError("runner worker identity unavailable")
    if state:
        if boot != state["original"]["boot_id"]:
            raise ControlError("kernel boot ID changed")
        if monotonic < state["last_sample"]["monotonic_seconds"]:
            raise ControlError("monotonic clock moved backwards")
        if processes["listener"] != state["original"]["listener"]:
            raise ControlError("runner listener identity changed")
        original_restarts = state["original"].get("service_nrestarts")
        current_restarts = (
            sample.get("runner_service", {}).get("properties", {}).get("NRestarts")
        )
        if (
            original_restarts is not None
            and current_restarts is not None
            and current_restarts != original_restarts
        ):
            raise ControlError("runner service NRestarts changed")
        for name in ("MainPID", "ExecMainStartTimestampMonotonic"):
            original_value = state["original"].get("service_properties", {}).get(name)
            current_value = (
                sample.get("runner_service", {}).get("properties", {}).get(name)
            )
            if (
                original_value is not None
                and current_value is not None
                and original_value != current_value
            ):
                raise ControlError(f"runner service {name} changed")


def identity_comparison(original, sample):
    processes = sample.get("runner_processes", {})
    service = sample.get("runner_service", {}).get("properties", {})
    pairs = {
        "boot_id": (original.get("boot_id"), sample.get("boot_id")),
        "listener": (original.get("listener"), processes.get("listener")),
        "worker": (original.get("worker"), processes.get("worker")),
    }
    pairs.update(
        {
            name: (original.get("service_properties", {}).get(name), service.get(name))
            for name in ("MainPID", "ExecMainStartTimestampMonotonic", "NRestarts")
        }
    )
    return {
        name: (
            "baseline_unavailable"
            if previous is None
            else "unavailable"
            if current is None
            else "unchanged"
            if previous == current
            else "changed"
        )
        for name, (previous, current) in pairs.items()
    }


def signal_owned_command(child, number):
    if child.returncode is not None:
        raise ControlError("cannot signal a reaped command group safely")
    command_exited(child)
    try:
        os.killpg(child.pid, number)
    except ProcessLookupError:
        pass


def command_exited(child):
    if child.returncode is not None:
        return True
    try:
        return os.waitid(
            os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
        ) is not None
    except ChildProcessError:
        raise ControlError("owned command wait identity unavailable") from None


def command_group_exists(child):
    try:
        os.killpg(child.pid, 0)
        return True
    except ProcessLookupError:
        return False


def command_group_has_live_members(child):
    command_exited(child)
    result = read_command(
        ["ps", "-s", str(child.pid), "-o", "pgid=,stat="]
    )
    if "text" not in result or result.get("truncated"):
        raise ControlError("owned command group membership unavailable")
    for line in result["text"].splitlines():
        fields = line.split()
        if len(fields) != 2 or not fields[0].isdigit():
            raise ControlError("owned command group membership invalid")
        if int(fields[0]) == child.pid and fields[1][0] not in ("Z", "X"):
            return True
    return False


def validate_cleanup_grace(grace):
    if (
        isinstance(grace, bool)
        or not isinstance(grace, (int, float))
        or not math.isfinite(grace)
        or not 1 <= grace <= MAX_COMMAND_CLEANUP_GRACE
    ):
        raise ControlError("command cleanup grace must be finite and between 1 and 600")


def stop_owned_command(
    child, sleep=time.sleep, clock=time.monotonic,
    grace=DEFAULT_COMMAND_CLEANUP_GRACE,
):
    validate_cleanup_grace(grace)
    if child.returncode is not None:
        if command_group_exists(child):
            raise ControlError("cannot signal a reaped command group safely")
        return child.returncode
    membership_unavailable = False

    def live_members():
        nonlocal membership_unavailable
        try:
            return command_group_has_live_members(child)
        except ControlError:
            membership_unavailable = True
            return True

    # WNOWAIT reserves the leader PID even if it exits before its descendants.
    # All terminating signals happen before wait() can release that identity.
    if live_members():
        signal_owned_command(child, signal.SIGTERM)
        start = clock()
        for _ in range(math.ceil(grace)):
            if not live_members():
                break
            remaining = grace - (clock() - start)
            if remaining <= 0:
                break
            sleep(min(1, remaining))
        if live_members():
            signal_owned_command(child, signal.SIGKILL)
    try:
        returncode = child.wait(timeout=COMMAND_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        raise ControlError(
            "owned command could not be reaped after kill deadline"
        ) from None
    for _ in range(COMMAND_REAP_SECONDS):
        if not command_group_exists(child):
            if membership_unavailable:
                raise ControlError("owned command group membership unavailable during cleanup")
            return returncode
        sleep(1)
    if command_group_exists(child):
        raise ControlError("command group remains after bounded cleanup")
    if membership_unavailable:
        raise ControlError("owned command group membership unavailable during cleanup")
    return returncode


class Control:
    def __init__(
        self,
        reports,
        unit=None,
        collector=collect,
        clock=time.monotonic,
        sleep=time.sleep,
        emit=print,
        guest_state=None,
        scheduled_events=False,
        command_cleanup_grace=DEFAULT_COMMAND_CLEANUP_GRACE,
    ):
        validate_cleanup_grace(command_cleanup_grace)
        self.reports = Path(reports)
        self.collector = collector
        self.clock = clock
        self.sleep = sleep
        self.emit = emit
        self.guest_state = guest_state
        self.scheduled_events = scheduled_events
        self.command_cleanup_grace = command_cleanup_grace
        self.reports.mkdir(parents=True, exist_ok=True)
        self.state_path = self.reports / "state.json"
        self.state = None
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.unit = unit or self.state["runner_unit"]
            if (
                self.state["schema"] != SCHEMA
                or self.state["runner_unit"] != self.unit
                or self.state["reports_path"] != str(self.reports.resolve())
            ):
                raise ControlError("checkpoint schema, reports path or unit changed")
        else:
            self.unit = unit or discover_runner_unit(
                runner_processes(os.getpid()).get("listener")
            )
        self.invocation = uuid.uuid4().hex
        self.sample_index = 0

    def checkpoint(self, action, elapsed=None, *, observe=False):
        if observe and self.state and self.collector is collect:
            sample = self.collector(
                self.reports,
                self.unit,
                original_listener=self.state["original"]["listener"],
            )
        else:
            sample = self.collector(self.reports, self.unit)
        if self.guest_state is not None:
            sample["guest_allocations"] = sample_guest_state(self.guest_state)
        if self.scheduled_events:
            import host_metadata

            sample["scheduled_events"] = host_metadata.scheduled_events()
        sample.update(
            {
                "schema": SCHEMA,
                "invocation": self.invocation,
                "sample_index": self.sample_index,
                "action": action,
                "runner_unit": self.unit,
                "segment_elapsed_seconds": elapsed,
            }
        )
        failure = None
        try:
            verify_identity(self.state, sample)
        except ControlError as error:
            failure = error
            sample["continuity_error"] = str(error)
        if self.state:
            sample["original_identity_comparison"] = identity_comparison(
                self.state["original"], sample
            )
        if not failure or observe:
            sample["last_successful_renewal_observed"] = later_renewal(
                self.state.get("last_successful_renewal") if self.state else None,
                sample.get("error_event_capture", {}).get("last_successful_renewal"),
            )
        if self.state and not failure:
            sample["since_original_seconds"] = (
                sample["monotonic_seconds"]
                - self.state["original"]["monotonic_seconds"]
            )
            sample["wall_delta_seconds"] = (
                sample["wall_time_unix"] - self.state["last_sample"]["wall_time_unix"]
            )
            sample["worker_identity_changed"] = (
                sample["runner_processes"]["worker"]
                != self.state["last_sample"]["runner_processes"]["worker"]
            )
        atomic_json(
            self.reports / f"sample-{self.invocation}-{self.sample_index:04d}.json",
            sample,
        )
        self.sample_index += 1
        self.emit(json.dumps(sample, sort_keys=True, allow_nan=False), flush=True)
        if failure:
            if observe and self.state:
                self.state["last_observation"] = sample
                self.state["last_successful_renewal"] = sample[
                    "last_successful_renewal_observed"
                ]
                atomic_json(self.state_path, self.state)
                return sample
            raise failure
        if self.state is None:
            self.state = {
                "schema": SCHEMA,
                "runner_unit": self.unit,
                "reports_path": str(self.reports.resolve()),
                "original": {
                    key: sample[key]
                    for key in ("boot_id", "monotonic_seconds", "wall_time_unix", "pid")
                },
                "completed_segments": [],
                "measured_idle_seconds": 0,
                "in_progress": None,
            }
            self.state["original"]["listener"] = sample["runner_processes"]["listener"]
            self.state["original"]["worker"] = sample["runner_processes"]["worker"]
            self.state["original"]["uptime"] = sample["uptime"]
            self.state["original"]["service_nrestarts"] = (
                sample.get("runner_service", {}).get("properties", {}).get("NRestarts")
            )
            self.state["original"]["service_properties"] = {
                name: sample.get("runner_service", {}).get("properties", {}).get(name)
                for name in ("MainPID", "ExecMainStartTimestampMonotonic", "NRestarts")
            }
        self.state["last_sample"] = sample
        if observe:
            self.state["last_observation"] = sample
        self.state["last_successful_renewal"] = sample[
            "last_successful_renewal_observed"
        ]
        atomic_json(self.state_path, self.state)
        return sample

    def snapshot(self):
        return self.checkpoint("snapshot")

    def _record_command(self):
        atomic_json(
            self.reports / f"command-{self.invocation}.json",
            self.state["command_observation"],
        )
        atomic_json(self.state_path, self.state)

    def observe_command(self, arguments, seconds=OBSERVATION_LIMIT_SECONDS):
        if not arguments:
            raise ControlError("--observe-command requires command argv")
        if not math.isfinite(seconds) or not 1 <= seconds <= OBSERVATION_LIMIT_SECONDS:
            raise ControlError("observation seconds must be finite and between 1 and 3600")
        if self.state and self.state["in_progress"] is not None:
            raise ControlError("previous idle segment interrupted; cannot observe command")
        self.checkpoint("command-entry", observe=True)
        start = self.clock()
        if not math.isfinite(start):
            raise ControlError("invalid observation monotonic clock")
        child = None
        interrupted = False
        cleanup_attempted = False

        def on_sigterm(number, frame):
            nonlocal interrupted
            interrupted = True
            if child is not None and child.returncode is None:
                signal_owned_command(child, number)

        previous_handler = signal.signal(signal.SIGTERM, on_sigterm)
        try:
            # Session creation owns the group; we still monitor and reap it here.
            child = subprocess.Popen(arguments, shell=False, start_new_session=True)
            self.state["command_observation"] = {
                "status": "running",
                "start_monotonic_seconds": start,
                "requested_seconds": seconds,
                "sample_interval_seconds": OBSERVATION_SAMPLE_SECONDS,
                "cleanup_grace_seconds": self.command_cleanup_grace,
                "cleanup_scope": "observed_command_process_group",
            }
            self._record_command()
            previous = start
            sample_started = start
            status = "completed"
            for _ in range(math.ceil(seconds / OBSERVATION_SAMPLE_SECONDS) + 2):
                if interrupted:
                    status = "interrupted"
                    break
                if command_exited(child):
                    break
                now = self.clock()
                if not math.isfinite(now) or now < previous:
                    raise ControlError("invalid observation monotonic clock")
                remaining = seconds - (now - start)
                if remaining <= 0:
                    status = "timed_out"
                    break
                self.sleep(
                    min(
                        remaining,
                        max(0, sample_started + OBSERVATION_SAMPLE_SECONDS - now),
                    )
                )
                now = self.clock()
                if not math.isfinite(now) or now <= previous:
                    raise ControlError("observation monotonic clock failed to advance")
                previous = now
                sample_started = now
                self.checkpoint("command-observe", now - start, observe=True)
            else:
                raise ControlError("command deadline not reached within bounded samples")
            cleanup_attempted = True
            returncode = stop_owned_command(
                child, self.sleep, self.clock, self.command_cleanup_grace
            )
            self.checkpoint("command-exit", self.clock() - start, observe=True)
            exit_code = (
                128 + signal.SIGTERM
                if status == "interrupted"
                else 124
                if status == "timed_out"
                else 128 - returncode
                if returncode < 0
                else returncode
            )
            self.state["command_observation"].update(
                {
                    "status": status,
                    "returncode": returncode,
                    "exit_code": exit_code,
                    "elapsed_seconds": self.clock() - start,
                    "group_cleanup": "verified_gone",
                }
            )
            self._record_command()
            self.emit(
                json.dumps(
                    {"event": "command_complete", **self.state["command_observation"]}
                ),
                flush=True,
            )
            return exit_code
        except BaseException as failure:
            if child is not None:
                try:
                    if cleanup_attempted:
                        returncode = child.returncode
                        reap_status = "unavailable_after_bounded_cleanup"
                    else:
                        returncode = stop_owned_command(
                            child, self.sleep, self.clock, self.command_cleanup_grace
                        )
                        reap_status = "reaped"
                except (ControlError, OSError):
                    returncode = child.returncode
                    reap_status = "unavailable_after_bounded_cleanup"
                self.state["command_observation"].update(
                    {
                        "status": "monitor_failed",
                        # Class only in the published summary; the message goes to the
                        # separately scanned stderr stream so it can never suppress the summary.
                        "monitor_error_class": type(failure).__name__,
                        "returncode": returncode,
                        "reap_status": reap_status,
                        "group_cleanup": (
                            "verified_gone"
                            if reap_status == "reaped"
                            else "unavailable_after_bounded_cleanup"
                        ),
                    }
                )
                self._record_command()
                print(f"OBSERVER_MONITOR_ERROR {type(failure).__name__}: {failure}"[:500],
                      file=sys.stderr, flush=True)
            raise
        finally:
            signal.signal(signal.SIGTERM, previous_handler)

    def segment(self, index, seconds):
        self._reside(index, seconds, single_step=False)

    def single_step(self, seconds=SINGLE_STEP_SECONDS):
        self._reside(0, seconds, single_step=True)

    def _reside(self, index, seconds, *, single_step):
        if not 0 <= index < SEGMENT_COUNT:
            raise ControlError("segment must be 0..10")
        minimum = SINGLE_STEP_SECONDS if single_step else DEFAULT_SECONDS
        if not math.isfinite(seconds) or not minimum <= seconds <= 3600:
            raise ControlError(f"seconds must be finite and between {minimum} and 3600")
        mode = "single-step" if single_step else "segmented"
        if self.state:
            if self.state["in_progress"] is not None:
                raise ControlError("previous segment interrupted; use fresh reports")
            if self.state.get("mode", "segmented") != mode and (
                self.state.get("mode") or self.state["completed_segments"]
            ):
                raise ControlError("control mode changed; use fresh reports")
            if single_step and self.state.get("control_complete"):
                raise ControlError("single step must run once; use fresh reports")
            if index != len(self.state["completed_segments"]):
                raise ControlError("segments must run once in order")
        elif index != 0:
            raise ControlError("first segment must be 0")

        action = "single-step" if single_step else f"segment-{index}"
        previous_sample_started = self.clock() if single_step else None
        first_sample = self.checkpoint(action, 0)
        start = self.clock()
        self.state["mode"] = mode
        self.state["in_progress"] = {
            "segment": index,
            "start_monotonic_seconds": start,
            "requested_seconds": seconds,
        }
        atomic_json(self.state_path, self.state)
        previous = start
        # A finite bound also terminates frozen/slow/mock clocks without spinning.
        max_iterations = math.ceil(seconds / MAX_SAMPLE_SLEEP) + 2
        elapsed = 0
        for _ in range(max_iterations):
            remaining = seconds - elapsed
            if remaining <= 0:
                break
            wait = min(MAX_SAMPLE_SLEEP, remaining)
            if single_step:
                # Include foreground collection time in the sampling interval.
                wait = min(
                    wait,
                    max(
                        0,
                        previous_sample_started + MAX_SAMPLE_SLEEP - self.clock(),
                    ),
                )
            self.sleep(wait)
            now = self.clock()
            if not math.isfinite(now) or now <= previous:
                raise ControlError("monotonic clock failed to advance")
            previous = now
            elapsed = now - start
            previous_sample_started = now
            self.checkpoint(action, elapsed)
        else:
            raise ControlError("segment deadline not reached within bounded samples")
        if single_step and (
            self.state["last_sample"]["monotonic_seconds"]
            - first_sample["monotonic_seconds"]
            < SINGLE_STEP_SECONDS
        ):
            raise ControlError("single-step monotonic span below 3300 seconds")
        if not single_step and index == SEGMENT_COUNT - 1 and (
            self.state["last_sample"]["monotonic_seconds"]
            - self.state["original"]["monotonic_seconds"]
            < SEGMENT_COUNT * DEFAULT_SECONDS
        ):
            raise ControlError("final monotonic span below 3300 seconds")
        self.state["completed_segments"].append(
            {"segment": index, "requested_seconds": seconds, "elapsed_seconds": elapsed}
        )
        self.state["measured_idle_seconds"] += elapsed
        self.state["in_progress"] = None
        self.state["control_complete"] = (
            len(self.state["completed_segments"]) == (1 if single_step else SEGMENT_COUNT)
            and self.state["measured_idle_seconds"] >= SEGMENT_COUNT * DEFAULT_SECONDS
        )
        atomic_json(self.state_path, self.state)
        self.emit(
            json.dumps(
                {
                    "event": "single_step_complete" if single_step else "segment_complete",
                    "segment": index,
                    "measured_idle_seconds": self.state["measured_idle_seconds"],
                    "control_complete": self.state["control_complete"],
                }
            ),
            flush=True,
        )


def main():
    if sys.argv[1:] == ["--connectivity-only"]:
        print(json.dumps(connectivity_probe()), flush=True)
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", required=True, type=Path)
    parser.add_argument("--runner-unit")
    parser.add_argument("--guest-state", type=Path)
    parser.add_argument("--scheduled-events", action="store_true")
    parser.add_argument(
        "--command-cleanup-grace", type=float,
        default=DEFAULT_COMMAND_CLEANUP_GRACE,
    )
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--snapshot", action="store_true")
    actions.add_argument("--segment", type=int)
    actions.add_argument("--single-step", action="store_true")
    actions.add_argument("--observe-command", nargs=argparse.REMAINDER)
    parser.add_argument("--seconds", type=float)
    arguments = sys.argv[1:]
    remainder = None
    if "--observe-command" in arguments:
        index = arguments.index("--observe-command")
        # argparse otherwise treats a child's standalone -- as its own delimiter.
        remainder = arguments[index + 1 :]
        arguments = arguments[:index] + ["--observe-command"]
    args = parser.parse_args(arguments)
    if remainder is not None:
        args.observe_command = remainder
    if not sys.platform.startswith("linux"):
        parser.error("runtime requires Linux; mocked tests are platform-independent")
    if args.runner_unit and not UNIT_PATTERN.fullmatch(args.runner_unit):
        parser.error("--runner-unit must be an explicit systemd service unit name")
    try:
        control = Control(
            args.reports,
            args.runner_unit,
            guest_state=args.guest_state,
            scheduled_events=args.scheduled_events,
            command_cleanup_grace=args.command_cleanup_grace,
        )
        if args.snapshot:
            control.snapshot()
        elif args.observe_command is not None:
            return control.observe_command(
                args.observe_command,
                OBSERVATION_LIMIT_SECONDS if args.seconds is None else args.seconds,
            )
        elif args.single_step:
            control.single_step(
                SINGLE_STEP_SECONDS if args.seconds is None else args.seconds
            )
        else:
            control.segment(
                args.segment, DEFAULT_SECONDS if args.seconds is None else args.seconds
            )
    except (ControlError, OSError, ValueError, KeyError) as error:
        print(
            json.dumps(
                {
                    "event": "control_failed",
                    "error": type(error).__name__,
                    "reason": str(error) if isinstance(error, ControlError) else None,
                }
            ),
            flush=True,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
