"""Qualify only disposable data allocation/cleanup, without installing tools."""

import argparse
import json
import os
from pathlib import Path
from unittest.mock import patch

import source_only as runner

PHASES = ("normal", "rejections", "retry")


def parent_identity():
    metadata = runner.DATA_DISK.stat()
    return [
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_mode,
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--cleanup-only", action="store_true")
    args = parser.parse_args()
    expected = Path(os.environ["RUNNER_TEMP"]) / (
        f"trident-source-only-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    if args.reports != expected or args.reports.is_symlink():
        raise RuntimeError("Unexpected fixture report path")
    summary_path = args.reports / "summary.json"
    if args.cleanup_only:
        if not summary_path.exists():
            if runner.tooling_root().exists():
                raise RuntimeError("Cleanup requires a durable fixture ledger")
            return
        summary = json.loads(summary_path.read_text())
    else:
        args.reports.mkdir()
        summary = {
            "candidate": runner.CANDIDATE,
            "control": os.environ["GITHUB_SHA"],
            "scope": "native-allocation-cleanup-fixture-only",
            "sourceChecks": "NOT-RUN: prior run47893787388 retains all3PASS",
            "priorCleanup": "47893787388 remains unverified; this fixture does not access its terminal runner",
            "phases": {},
        }

    def save():
        summary_path.write_text(json.dumps(summary, indent=2) + "\n")

    if args.cleanup_only:
        phase = summary.get("activePhase")
        if phase not in PHASES:
            raise RuntimeError("Unknown fixture cleanup phase")
        try:
            summary["alwaysCleanup"] = runner.cleanup_tooling(args.reports / phase)
        except (OSError, RuntimeError) as error:
            summary["alwaysCleanup"] = {"status": "FAIL", "error": str(error)}
            save()
            raise
        save()
        return

    source = args.source.resolve(strict=True)
    summary["sourceBefore"] = runner.capture(
        source, "git", "status", "--porcelain=v1", "--untracked-files=all"
    )
    if (
        runner.capture(source, "git", "rev-parse", "HEAD") != runner.CANDIDATE
        or summary["sourceBefore"]
    ):
        raise RuntimeError("Fixture requires the immutable clean candidate")
    summary["securityBefore"] = runner.security_state()
    global_paths = [
        Path.home() / ".rustup/settings.toml",
        Path.home() / ".cargo/config",
        Path.home() / ".cargo/config.toml",
    ]
    summary["globalBefore"] = {
        str(path): runner.digest(path) if path.is_file() else None
        for path in global_paths
    }
    summary["parentBefore"] = parent_identity()
    save()

    def reject(call, label):
        try:
            call()
        except (OSError, RuntimeError) as error:
            return {
                "status": "PASS",
                "rejected": label,
                "errorType": type(error).__name__,
            }
        raise RuntimeError(f"Fixture failed to reject {label}")

    for phase in PHASES:
        summary["activePhase"] = phase
        reports = args.reports / phase
        reports.mkdir()
        setup = summary["phases"][phase] = {"setup": {}, "status": "PENDING"}
        save()
        if not runner.allocate_tooling(reports, os.environ.copy(), setup):
            setup["status"] = "BLOCKED"
            save()
            raise RuntimeError(setup["blocked"])
        root = runner.tooling_root()
        if phase == "normal":
            (root / "nested").mkdir()
            (root / "nested/fixture.txt").write_text("owned fixture\n")
            canary = reports / "outside-canary"
            canary.write_text("must survive\n")
            (root / "canary-link").symlink_to(canary)
            setup["cleanup"] = runner.cleanup_tooling(reports)
            if canary.read_text() != "must survive\n":
                raise RuntimeError("Cleanup followed a symlink outside owned scratch")
        elif phase == "rejections":
            ledger = reports / "tooling-allocation.json"
            original = ledger.read_text()
            (root / "sentinel").write_text("must survive rejection\n")
            for key, value in (("inode", -1), ("owner", -1)):
                altered = json.loads(original)
                altered[key] = value
                ledger.write_text(json.dumps(altered))
                setup[key] = reject(
                    lambda: runner.cleanup_tooling(reports), f"mismatched-{key}-ledger"
                )
                ledger.write_text(original)
            marker = root / "owner-control-sha"
            marker.unlink()
            setup["missingMarkerNonempty"] = reject(
                lambda: runner.cleanup_tooling(reports), "nonempty-root-without-marker"
            )
            marker.write_text(os.environ["GITHUB_SHA"])
            link = root / "root-link"
            link.symlink_to(root, target_is_directory=True)
            with patch.object(runner, "tooling_root", return_value=link):
                setup["symlink"] = reject(
                    lambda: runner.cleanup_tooling(reports),
                    "symlink-root-selector-fixture-only",
                )
            if (root / "sentinel").read_text() != "must survive rejection\n":
                raise RuntimeError("A rejected cleanup modified fixture contents")
            setup["cleanup"] = runner.cleanup_tooling(reports)
        else:
            (root / "owner-control-sha").unlink()
            if any(root.iterdir()):
                raise RuntimeError("Retry fixture must be exactly empty")
            setup["originalUnprivilegedRmdir"] = reject(
                root.rmdir, "unprivileged-parent-removal"
            )
            setup["cleanup"] = runner.cleanup_tooling(reports)
        if root.exists() or parent_identity() != summary["parentBefore"]:
            raise RuntimeError(
                "Fixture cleanup left a directory or changed its shared parent"
            )
        setup["status"] = "PASS"
        save()
    summary["sourceAfter"] = runner.capture(
        source, "git", "status", "--porcelain=v1", "--untracked-files=all"
    )
    summary["securityAfter"] = runner.security_state()
    summary["globalAfter"] = {
        str(path): runner.digest(path) if path.is_file() else None
        for path in global_paths
    }
    summary["parentAfter"] = parent_identity()
    summary["verified"] = (
        not summary["sourceAfter"]
        and runner.capture(source, "git", "rev-parse", "HEAD") == runner.CANDIDATE
        and summary["securityBefore"] == summary["securityAfter"]
        and summary["globalBefore"] == summary["globalAfter"]
        and summary["parentBefore"] == summary["parentAfter"]
    )
    save()
    print(json.dumps(summary, indent=2))
    if not summary["verified"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
