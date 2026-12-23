"""`run t0|t1`: run the local tier checks from tiers.yaml and record results."""

import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from trident_test import gitops, schema
from trident_test.common import (
    EXIT_HARNESS,
    EXIT_OK,
    EXIT_TEST_FAILURE,
    SCHEMA_VERSION,
    HarnessError,
    Paths,
    UsageError,
    load_json,
    load_yaml,
    utc_now,
    write_json,
)

LOCAL_TIERS = ("t0", "t1")
KILL_GRACE_SECONDS = 30
DEFAULT_TIMEOUT_MINUTES = 60
FAILURE_TAIL_LINES = 40
GIB = 1024**3


def load_tiers(path: Path) -> Dict[str, Any]:
    data = load_yaml(path)
    if not isinstance(data, dict) or not isinstance(data.get("tiers"), dict):
        raise UsageError(f"{path}: expected a 'tiers' mapping")
    tools = data.get("tools", {})
    for tier, spec in data["tiers"].items():
        names = [c.get("name") for c in spec.get("checks", [])]
        if len(names) != len(set(names)) or not all(names):
            raise UsageError(f"{path}: tier {tier}: check names must be unique")
        for check in spec["checks"]:
            if not check.get("command"):
                raise UsageError(f"{path}: {tier}/{check['name']}: missing command")
            for tool in check.get("requires", []):
                if tool not in tools:
                    raise UsageError(
                        f"{path}: {tier}/{check['name']}: unknown tool {tool!r}"
                    )
    return data


def tool_env(paths: Paths) -> Dict[str, str]:
    env = dict(os.environ)
    env["TRIDENT_TEST_TOOLS"] = str(paths.tools)
    env["PATH"] = f"{paths.tools / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    return env


def cargo_target_dir(paths: Paths) -> Path:
    target = Path(os.environ.get("CARGO_TARGET_DIR", "target"))
    return target if target.is_absolute() else paths.repo / target


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def preflight(
    checks: List[Dict[str, Any]], cfg: Dict[str, Any], paths: Paths, env: Dict[str, str]
) -> List[str]:
    """Problems that would stop the tier part-way; empty when it can start.

    Disk: each check declares roughly how much its Cargo cache directory grows
    to (`diskGiB`, `cacheDir` under the Cargo target dir). What already exists
    there counts toward it, so warm reruns need less free space.
    """
    problems: List[str] = []
    target = cargo_target_dir(paths)
    if target.resolve() != (paths.repo / "target").resolve():
        problems.append(
            f"CARGO_TARGET_DIR={target} is not <repo>/target; Makefile targets "
            "hardcode target/debug. Unset it and symlink target to the data disk, "
            "as scripts/cloud-agent/setup.sh does"
        )
    by_cache: Dict[str, int] = {}
    for i, check in enumerate(checks):
        key = check.get("cacheDir") or f"#{i}"
        by_cache[key] = max(by_cache.get(key, 0), int(check.get("diskGiB", 0) * GIB))
    need = 0
    for key, size in by_cache.items():
        if size and not key.startswith("#") and (target / key).is_dir():
            size = max(0, size - _dir_size(target / key))
        need += size
    probe = target
    while not probe.exists():
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if need > free:
        problems.append(
            f"needs about {need / GIB:.0f} GiB free under {target}, "
            f"only {free / GIB:.0f} GiB available"
        )

    with open(os.devnull, "wb") as devnull:
        for name in sorted({t for c in checks for t in c.get("requires", [])}):
            tool = cfg["tools"][name]
            if tool.get("install"):
                continue
            code, _ = _shell(tool["check"], paths.repo, env, devnull, 120)
            if code != 0:
                hint = f" ({tool['hint']})" if tool.get("hint") else ""
                problems.append(f"required tool {name} is not installed{hint}")
    return problems


def _interrupt(signum, _frame) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


@contextmanager
def _signals_interrupt():
    """Turns SIGTERM/SIGHUP into KeyboardInterrupt so check groups get killed.

    Checks run in their own session, so a signal sent to our process group
    (as agent shells do on timeout) would otherwise orphan them.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {
        s: signal.signal(s, _interrupt) for s in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _shell(
    cmd: str, cwd: Path, env: Dict[str, str], log, timeout: float
) -> Tuple[int, bool]:
    """Runs `cmd` in its own process group. Returns (exit code, timed out)."""
    with _signals_interrupt():
        proc = subprocess.Popen(
            ["bash", "-c", cmd],
            cwd=cwd,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            return proc.wait(timeout=timeout), False
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            return proc.returncode if proc.returncode is not None else -1, True
        except KeyboardInterrupt:
            _kill_group(proc)
            raise


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGTERM the whole group, wait for the leader, then SIGKILL any leftovers."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def ensure_tools(
    names: List[str], cfg: Dict[str, Any], paths: Paths, log
) -> Optional[str]:
    """Installs missing tools. Returns an error message, or None when all are present."""
    env = tool_env(paths)
    paths.tools.mkdir(parents=True, exist_ok=True)
    outside_repo = Path(tempfile.gettempdir())
    for name in names:
        tool = cfg["tools"][name]
        code, _ = _shell(tool["check"], paths.repo, env, log, 120)
        if code == 0:
            continue
        if not tool.get("install"):
            hint = f" ({tool['hint']})" if tool.get("hint") else ""
            return f"required tool {name} is not installed{hint}"
        log.write(f"\n==> installing {name}: {tool['install']}\n".encode())
        log.flush()
        code, timed_out = _shell(tool["install"], outside_repo, env, log, 3600)
        if code != 0 or timed_out:
            return f"installing {name} failed"
        code, _ = _shell(tool["check"], paths.repo, env, log, 120)
        if code != 0:
            return f"{name} still unavailable after install"
    return None


_CARGO_RESULT = re.compile(
    r"test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored"
)
_NEXTEST = re.compile(
    r"Summary \[.*?\]\s+(\d+) tests? run: (\d+) passed(?:.*?(\d+) failed)?"
)
_UNITTEST = re.compile(r"^Ran (\d+) tests?", re.M)


def summarize(kind: Optional[str], text: str) -> str:
    if kind == "cargo-test":
        totals = [0, 0, 0]
        for m in _CARGO_RESULT.finditer(text):
            for i in range(3):
                totals[i] += int(m.group(i + 1))
        return f"{totals[0]} passed, {totals[1]} failed, {totals[2]} ignored"
    if kind == "go-test":
        ok = len(re.findall(r"^ok\s", text, re.M))
        failed = len(re.findall(r"^FAIL\t", text, re.M))
        return f"{ok} packages ok, {failed} failed"
    if kind == "nextest":
        m = None
        for m in _NEXTEST.finditer(text):
            pass
        if m:
            return f"{m.group(2)} passed, {m.group(3) or 0} failed"
        return ""
    if kind == "unittest":
        m = _UNITTEST.search(text)
        failed = re.search(r"FAILED \((.*)\)", text)
        if m:
            return f"{m.group(1)} tests" + (
                f", FAILED ({failed.group(1)})" if failed else ", OK"
            )
    return ""


def coverage_gate(gate: Dict[str, Any], repo: Path) -> Tuple[bool, str]:
    path = repo / gate["file"]
    try:
        percent = float(load_json(path)["data"][0]["totals"]["lines"]["percent"])
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        raise HarnessError(f"cannot read coverage from {path}: {e}") from None
    minimum = float(gate["minimumLinePercent"])
    ok = percent >= minimum
    return ok, f"line coverage {percent:.1f}% {'>=' if ok else '<'} {minimum:g}%"


def _tail(path: Path, lines: int) -> str:
    with open(path, "rb") as f:
        data = f.read()[-64 * 1024 :]
    return "\n".join(data.decode(errors="replace").splitlines()[-lines:])


def _echo(text: str) -> None:
    print(text, flush=True)


def run_tier(
    paths: Paths,
    tier: str,
    only: Optional[List[str]] = None,
    fail_fast: bool = False,
    echo: Callable[[str], None] = _echo,
    skip_preflight: bool = False,
) -> int:
    if tier not in LOCAL_TIERS:
        raise UsageError(
            f"run supports {', '.join(LOCAL_TIERS)}; E2E tiers are not run on agent runners"
        )
    cfg = load_tiers(paths.tiers)
    spec = cfg["tiers"].get(tier)
    if not spec:
        raise UsageError(f"{paths.tiers}: no tier {tier}")
    checks = spec["checks"]
    if only:
        unknown = sorted(set(only) - {c["name"] for c in checks})
        if unknown:
            raise UsageError(f"unknown check(s) for {tier}: {', '.join(unknown)}")
        checks = [c for c in checks if c["name"] in only]

    try:
        commit = gitops.rev_parse(paths.repo)
        dirty = gitops.is_dirty(paths.repo)
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None

    # An aborted or failed-to-start attempt must not leave an older pass behind.
    (paths.results / f"{tier}.json").unlink(missing_ok=True)
    paths.logs.mkdir(parents=True, exist_ok=True)
    env = tool_env(paths)
    if not skip_preflight:
        problems = preflight(checks, cfg, paths, env)
        if problems:
            raise HarnessError(
                f"{tier} preflight failed (use --skip-preflight to override):\n  "
                + "\n  ".join(problems)
            )
    started_at, t_start = utc_now(), time.monotonic()
    results: List[Dict[str, Any]] = []

    setup_log = paths.logs / f"{tier}-setup.log"
    with open(setup_log, "wb") as log:
        for cmd in spec.get("setup", []):
            code, timed_out = _shell(cmd, paths.repo, env, log, 600)
            if code != 0 or timed_out:
                raise HarnessError(f"{tier} setup `{cmd}` failed; see {setup_log}")

    for check in checks:
        name = check["name"]
        log_path = paths.logs / f"{tier}-{name}.log"
        echo(f"==> {tier}/{name}: {check['command']}")
        t0 = time.monotonic()
        output_start = 0
        entry: Dict[str, Any] = {
            "name": name,
            "command": check["command"],
            "log": str(log_path.relative_to(paths.out)),
        }
        with open(log_path, "wb") as log:
            error = ensure_tools(check.get("requires", []), cfg, paths, log)
            if error:
                entry.update(status="error", summary=error)
            else:
                log.write(f"\n==> {check['command']}\n".encode())
                log.flush()
                output_start = log.tell()
                timeout = 60 * check.get("timeoutMinutes", DEFAULT_TIMEOUT_MINUTES)
                code, timed_out = _shell(
                    check["command"], paths.repo, env, log, timeout
                )
                if timed_out:
                    entry.update(
                        status="failed", summary=f"timed out after {timeout / 60:g} min"
                    )
                elif code == 127:
                    entry.update(status="error", summary="command not found (exit 127)")
                else:
                    entry["status"] = "passed" if code == 0 else "failed"
                    entry["exitCode"] = code
        if "summary" not in entry:
            with open(log_path, "rb") as f:
                f.seek(output_start)
                output = f.read().decode(errors="replace")
            entry["summary"] = summarize(check.get("summary"), output)
        if entry["status"] == "passed" and check.get("gate"):
            try:
                ok, detail = coverage_gate(check["gate"], paths.repo)
                entry["status"] = "passed" if ok else "failed"
            except HarnessError as e:
                ok, detail = False, str(e)
                entry["status"] = "error"
            entry["summary"] = "; ".join(s for s in (entry["summary"], detail) if s)
        entry["durationSeconds"] = round(time.monotonic() - t0, 1)
        results.append(entry)

        echo(
            f"    {entry['status']} ({entry['durationSeconds']:.0f}s) {entry['summary']}"
        )
        if entry["status"] != "passed":
            echo(
                f"    log: {log_path}\n" + _indent(_tail(log_path, FAILURE_TAIL_LINES))
            )
            if fail_fast:
                break

    try:
        if (
            gitops.rev_parse(paths.repo) != commit
            or gitops.is_dirty(paths.repo) != dirty
        ):
            # HEAD or the tree changed during the run, so it did not test one
            # commit; recording it as dirty keeps report from counting it.
            echo(f"{tier}: HEAD or working tree changed during the run")
            dirty = True
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None

    statuses = {r["status"] for r in results}
    status = (
        "failed"
        if "failed" in statuses
        else "error" if "error" in statuses else "passed"
    )
    if fail_fast and len(results) < len(checks) and status == "passed":
        status = "error"
    result = {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "local",
        "tier": tier,
        "commit": commit,
        "dirty": dirty,
        "partial": bool(only) or len(results) < len(spec["checks"]),
        "startedAt": started_at,
        "durationSeconds": round(time.monotonic() - t_start, 1),
        "status": status,
        "checks": results,
    }
    errors = schema.validate_named(result, "results")
    if errors:
        raise HarnessError("results do not match the schema: " + "; ".join(errors))
    out = paths.results / f"{tier}.json"
    write_json(out, result)
    passed = sum(r["status"] == "passed" for r in results)
    echo(f"{tier}: {status} ({passed}/{len(results)} checks) -> {out}")
    if status == "passed":
        return EXIT_OK
    return EXIT_TEST_FAILURE if status == "failed" else EXIT_HARNESS


def _indent(text: str) -> str:
    return "\n".join("      " + line for line in text.splitlines())
