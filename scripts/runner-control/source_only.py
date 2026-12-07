"""Run existing candidate checks with no dependency or platform installation."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

CANDIDATE = "2b1873e351324f4f99584cd0718f7a600de787a8"
TOOLCHAIN = "1.93.1"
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
        process = subprocess.run(
            args, cwd=source, env=env, stdout=stream, stderr=subprocess.STDOUT
        )
    return {
        "command": args,
        "cwd": str(source),
        "started": started,
        "completed": datetime.now(timezone.utc).isoformat(),
        "exitCode": process.returncode,
        "status": "PASS" if process.returncode == 0 else "FAIL",
        "log": log.name,
        "logSha256": digest(log),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    args = parser.parse_args()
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
        "scope": "source-only-no-platform-or-package-installation",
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
    cargo_ready = False
    result["tools"] = {}
    if not shutil.which("make") or not shutil.which("bash"):
        result["cargoPrerequisite"] = (
            "Existing make and bash are required for public Cargo setup; nothing installed"
        )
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
        elif not shutil.which(tool):
            reason = f"Existing {tool} {version} is missing; nothing installed"
        else:
            probe = run(source, reports, f"{name}-version", [tool, "--version"], env)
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
    result["cleanup"] = (
        "No guests, Docker, pools, mounts, policy modules or infrastructure created; "
        "generated evidence retained, ordinary disposable runner recycling only"
    )
    save()
    print(json.dumps(result, indent=2))
    if not result["sourceUnchanged"] or not result["securityUnchanged"]:
        raise SystemExit(1)
    raise SystemExit(0 if result["totals"] == {"PASS": 3} else 1)


if __name__ == "__main__":
    main()
