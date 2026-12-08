"""Qualify only disposable data allocation/cleanup, without installing tools."""

import argparse
import errno
import json
import os
from pathlib import Path
import stat
from unittest.mock import patch

import source_only as runner

PHASES = ("normal", "rejections", "retry", "empty-root-retry")


def readonly_fixture(root):
    parent = root / "tmp" / ".tmp-representative"
    (parent / "temp_dir").mkdir(parents=True)
    (parent / "temp_file").write_text("readonly parent fixture\n")
    cache = root / "gomod" / "example.invalid" / "module@v0.0.0"
    cache.mkdir(parents=True)
    (cache / "README.md").write_text("representative module-cache permissions\n")
    (cache / "README.md").chmod(0o444)
    parent.chmod(0o555)
    cache.chmod(0o555)
    return {
        str(path.relative_to(root)): {
            "identity": list(runner.cleanup_identity(path.lstat())),
            "mode": oct(stat.S_IMODE(path.lstat().st_mode)),
        }
        for path in (parent, parent / "temp_dir", cache, cache / "README.md")
    }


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
            "sourceChecks": "NOT-RUN: no builds, installations, license/config/coverage or product tests",
            "priorCleanup": "47893787388,47977883359,47982850252 failures/unknown original paths and disposal remain historical; this fixture does not access those terminal runners",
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
        Path.home() / ".config/go/env",
    ]
    summary["globalBefore"] = {
        str(path): runner.digest(path) if path.is_file() else None
        for path in global_paths
    }
    summary["parentBefore"] = parent_identity()
    save()

    def reject(call, label, expected="Refusing"):
        checkpoint("before-rejection-" + label)
        try:
            call()
        except (OSError, RuntimeError) as error:
            checkpoint("after-rejection-" + label)
            if expected not in str(error):
                raise RuntimeError(
                    f"Unexpected rejection for {label}: {error}"
                ) from error
            return {
                "status": "PASS",
                "rejected": label,
                "errorType": type(error).__name__,
                "error": str(error),
            }
        raise RuntimeError(f"Fixture failed to reject {label}")

    def checkpoint(label):
        state = {
            "label": label,
            "sourceStatus": runner.capture(
                source, "git", "status", "--porcelain=v1", "--untracked-files=all"
            ),
            "candidate": runner.capture(source, "git", "rev-parse", "HEAD"),
            "security": runner.security_state(),
            "global": {
                str(path): runner.digest(path) if path.is_file() else None
                for path in global_paths
            },
            "parent": parent_identity(),
        }
        state["verified"] = (
            not state["sourceStatus"]
            and state["candidate"] == runner.CANDIDATE
            and state["security"] == summary["securityBefore"]
            and state["global"] == summary["globalBefore"]
            and state["parent"] == summary["parentBefore"]
        )
        summary.setdefault("checkpoints", []).append(state)
        save()
        if not state["verified"]:
            raise RuntimeError(
                "Fixture source/security/global/shared-parent invariants changed"
            )

    def dispose(reports):
        checkpoint("before-disposal-" + summary["activePhase"])
        outcome = runner.cleanup_tooling(reports)
        checkpoint("after-disposal-" + summary["activePhase"])
        return outcome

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
            setup["readonly"] = readonly_fixture(root)
            canary = reports / "outside-canary"
            canary.mkdir()
            payload = canary / "payload"
            payload.write_text("must survive\n")
            canary.chmod(0o555)
            canary_before = list(runner.cleanup_identity(canary.lstat()))
            payload_before = runner.digest(payload)
            (root / "canary-link").symlink_to(canary, target_is_directory=True)
            save()
            setup["cleanup"] = dispose(reports)
            if (
                runner.digest(payload) != payload_before
                or list(runner.cleanup_identity(canary.lstat())) != canary_before
            ):
                raise RuntimeError("Cleanup followed a symlink outside owned scratch")
            setup["canary"] = {
                "status": "PASS",
                "before": canary_before,
                "after": list(runner.cleanup_identity(canary.lstat())),
                "sha256": payload_before,
            }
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
                lambda: runner.cleanup_tooling(reports),
                "nonempty-root-without-marker",
                "owner-control-sha",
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
            node = root / "replace-dir"
            node.mkdir(mode=0o500)
            before = list(runner.cleanup_identity(node.lstat()))
            original_open = os.open
            replaced = False

            def replace_before_directory_open(name, flags, *args, **kwargs):
                nonlocal replaced
                if name == "replace-dir" and not flags & os.O_PATH and not replaced:
                    replaced = True
                    os.rename(
                        "replace-dir",
                        "preserved-dir",
                        src_dir_fd=kwargs["dir_fd"],
                        dst_dir_fd=kwargs["dir_fd"],
                    )
                    os.mkdir("replace-dir", mode=0o500, dir_fd=kwargs["dir_fd"])
                return original_open(name, flags, *args, **kwargs)

            with patch.object(
                runner.os, "open", side_effect=replace_before_directory_open
            ):
                setup["childReplacement"] = reject(
                    lambda: runner.cleanup_tooling(reports),
                    "real-child-inode-replacement",
                    "Cleanup directory identity/mount changed",
                )
            if (
                not replaced
                or list(runner.cleanup_identity((root / "preserved-dir").lstat()))
                != before
                or stat.S_IMODE(node.lstat().st_mode) != 0o500
            ):
                raise RuntimeError("Rejected replacement changed directory permissions")
            setup["cleanup"] = dispose(reports)
        elif phase == "retry":
            setup["readonly"] = readonly_fixture(root)
            parent = root / "tmp" / ".tmp-representative"
            parent.chmod(0o755)
            (parent / "retry-file").write_text("injected first deletion failure\n")
            parent.chmod(0o555)
            original_unlink = os.unlink
            interrupted = False

            def interrupt_once(name, *args, **kwargs):
                nonlocal interrupted
                if name == "retry-file" and not interrupted:
                    interrupted = True
                    raise OSError(
                        errno.EIO,
                        "fixture interruption after owner permission restoration",
                    )
                return original_unlink(name, *args, **kwargs)

            with patch.object(runner.os, "unlink", side_effect=interrupt_once):
                setup["interrupted"] = reject(
                    lambda: runner.cleanup_tooling(reports),
                    "injected-first-deletion-interruption",
                    "fixture interruption",
                )
            if (
                not interrupted
                or (root / "owner-control-sha").read_text() != os.environ["GITHUB_SHA"]
            ):
                raise RuntimeError(
                    "Interrupted cleanup did not retain ownership marker"
                )
            setup["cleanup"] = dispose(reports)
        else:
            (root / "owner-control-sha").unlink()
            if any(root.iterdir()):
                raise RuntimeError("Empty-root retry must be exactly empty")
            checkpoint("before-empty-root-retry")
            setup["cleanup"] = dispose(reports)
        if root.exists() or parent_identity() != summary["parentBefore"]:
            raise RuntimeError(
                "Fixture cleanup left a directory or changed its shared parent"
            )
        setup["status"] = "PASS"
        setup["traversalProofSha256"] = {
            path.name: runner.digest(path)
            for path in reports.glob("cleanup-traversal-*.jsonl")
        }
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
