"""`regress`: prove a unit test fails on the parent commit and passes on HEAD.

The parent run uses a temporary `git worktree` under target/trident-test.
Inline Rust tests live next to the code they test, so a new test usually does
not exist on the parent. `--carry` copies named files from the current tree
into the parent worktree, for tests kept in their own files.
"""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from trident_test import gitops, schema
from trident_test.common import (
    EXIT_HARNESS,
    EXIT_OK,
    EXIT_TEST_FAILURE,
    SCHEMA_VERSION,
    HarnessError,
    Paths,
    UsageError,
    utc_now,
    write_json,
)

_RESULT = re.compile(r"test result: \w+\. (\d+) passed; (\d+) failed")
CARGO_CONFIG = Path(".cargo") / "config"


def outcome(exit_code: int, output: str) -> str:
    """passed | failed | not-found | build-failed for one `cargo test` run."""
    passed = failed = 0
    for m in _RESULT.finditer(output):
        passed += int(m.group(1))
        failed += int(m.group(2))
    if failed:
        return "failed"
    if exit_code != 0:
        # Cargo failed without a failing test (build, doctest harness, ...).
        return "build-failed"
    return "passed" if passed else "not-found"


def verdict(parent: str, head: str) -> str:
    if parent == "failed" and head == "passed":
        return "passed"
    if "not-found" in (parent, head) or "build-failed" in (parent, head):
        return "error"
    return "failed"


def _cargo_test(
    cwd: Path, test: str, package: Optional[str], log: Path, env: Dict[str, str]
) -> str:
    cmd = ["cargo", "test", "--locked"]
    if package:
        cmd += ["-p", package]
    cmd += ["--", test]
    with open(log, "wb") as f:
        f.write(f"==> ({cwd}) {' '.join(cmd)}\n".encode())
        f.flush()
        proc = subprocess.run(
            cmd, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT, check=False
        )
    return outcome(proc.returncode, log.read_text(errors="replace"))


def run_regress(
    paths: Paths,
    test: str,
    package: Optional[str],
    parent_ref: Optional[str],
    carry: List[str],
    base: str,
    echo=print,
) -> int:
    repo = paths.repo
    try:
        head = gitops.rev_parse(repo)
        dirty = gitops.is_dirty(repo)
        parent = (
            gitops.rev_parse(repo, parent_ref)
            if parent_ref
            else gitops.merge_base(repo, base, "HEAD")
        )
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None
    if parent == head:
        raise UsageError(
            "the parent commit is HEAD; pass --parent or commit the change"
        )
    for rel in carry:
        if not (repo / rel).is_file():
            raise UsageError(f"--carry {rel}: not a file in the working tree")

    env = dict(os.environ)
    env.setdefault("CARGO_TARGET_DIR", str(repo / "target"))
    paths.logs.mkdir(parents=True, exist_ok=True)
    worktree = paths.out / f"regress-{parent[:12]}"
    started, t0 = utc_now(), time.monotonic()

    if worktree.exists():
        _remove_worktree(repo, worktree)
    try:
        gitops.git(repo, "worktree", "add", "--detach", str(worktree), parent)
        if (repo / CARGO_CONFIG).is_file():
            shutil.copy2(repo / CARGO_CONFIG, worktree / CARGO_CONFIG)
        for rel in carry:
            (worktree / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo / rel, worktree / rel)
        echo(f"==> parent {parent[:12]}: cargo test {test}")
        parent_outcome = _cargo_test(
            worktree, test, package, paths.logs / "regress-parent.log", env
        )
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None
    finally:
        _remove_worktree(repo, worktree)

    echo(f"==> HEAD {head[:12]}: cargo test {test}")
    head_outcome = _cargo_test(
        repo, test, package, paths.logs / "regress-head.log", env
    )
    status = verdict(parent_outcome, head_outcome)
    try:
        if gitops.rev_parse(repo) != head or gitops.is_dirty(repo) != dirty:
            # The tree changed while the tests ran; the result proves nothing.
            dirty = True
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None

    result = {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "regression",
        "test": test,
        "commit": head,
        "dirty": dirty,
        "parentCommit": parent,
        "carried": carry,
        "parent": parent_outcome,
        "head": head_outcome,
        "status": status,
        "startedAt": started,
        "durationSeconds": round(time.monotonic() - t0, 1),
    }
    if package:
        result["package"] = package
    errors = schema.validate_named(result, "regression")
    if errors:
        raise HarnessError(
            "regression result does not match the schema: " + "; ".join(errors)
        )
    write_json(paths.results / "regression.json", result)
    echo(f"regress: parent {parent_outcome}, HEAD {head_outcome} -> {status}")
    if status == "error":
        echo("  the test did not run on both commits; check the filter or use --carry")
    return {"passed": EXIT_OK, "failed": EXIT_TEST_FAILURE}.get(status, EXIT_HARNESS)


def _remove_worktree(repo: Path, worktree: Path) -> None:
    try:
        gitops.git(repo, "worktree", "remove", "--force", str(worktree))
    except gitops.GitError:
        shutil.rmtree(worktree, ignore_errors=True)
        try:
            gitops.git(repo, "worktree", "prune")
        except gitops.GitError:
            pass
