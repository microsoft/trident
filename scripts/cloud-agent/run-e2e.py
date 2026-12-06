#!/usr/bin/env python3
"""Qualify the complete representative B.3a CI scenario on an owned guest."""

import argparse
from collections import Counter
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import traceback
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
SCENARIO = "base_vm-host"
REQUIRED_CASES = (
    "install-vm-deps",
    "prepare-hc",
    "prepare-test-images",
    "setup-test-host",
    "install-os",
    "check-trident-ssh",
    "validate-install",
    "validate-host-diagnostics",
    "ab-update-1-sync-hc",
    "ab-update-1-update-hc",
    "ab-update-1-upload-new-hc",
    "ab-update-1-ab-update",
    "validate-ab-update-1",
    "auto-rollback-sync-hc",
    "auto-rollback-update-hc",
    "auto-rollback-inject-hc",
    "auto-rollback-upload-hc",
    "auto-rollback-update",
    "validate-auto-rollback",
    "ab-update-2-sync-hc",
    "ab-update-2-clear-hc",
    "ab-update-2-update-hc",
    "ab-update-2-upload-new-hc",
    "ab-update-2-ab-update",
    "validate-ab-update-2",
    "ab-update-split-sync-hc",
    "ab-update-split-update-hc",
    "ab-update-split-upload-new-hc",
    "ab-update-split-ab-update",
    "validate-ab-update-split",
    "manual-rollback",
    "validate-manual-rollback",
)
CONDITIONAL_CASES = (
    "collect-container-logs",
    "capture-install-screenshot",
    "collect-install-boot-metrics",
    "collect-ab-update-boot-metrics",
)
PUBLIC_FILES = ("junit.xml", "console.log")
MAX_PUBLIC_BYTES = 64 * 1024 * 1024
PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
spec = importlib.util.spec_from_file_location(
    "functional", Path(__file__).with_name("run-functional.py")
)
functional = importlib.util.module_from_spec(spec)
spec.loader.exec_module(functional)


def verify_junit(path):
    if path.is_symlink() or path.stat().st_size > MAX_PUBLIC_BYTES:
        raise RuntimeError("Invalid representative JUnit report")
    cases = list(ET.parse(path).iter("testcase"))
    expected = Counter((SCENARIO, name) for name in REQUIRED_CASES + CONDITIONAL_CASES)
    actual = Counter((case.get("classname"), case.get("name")) for case in cases)
    if actual != expected:
        raise RuntimeError(
            f"Representative case identities differ: {actual - expected}, {expected - actual}"
        )
    outcomes = {}
    for case in cases:
        name = case.get("name")
        status = case.get("status")
        skipped = case.find("skipped")
        if case.find("failure") is not None or case.find("error") is not None:
            raise RuntimeError(f"Representative case failed: {name}")
        if name in REQUIRED_CASES or name == "capture-install-screenshot":
            if status != "PASS" or skipped is not None:
                raise RuntimeError(f"Required case did not pass: {name}: {status}")
        elif name == "collect-container-logs":
            if (
                status != "SKIP"
                or skipped is None
                or skipped.get("type") != "Skipped"
                or skipped.get("message") != "not container runtime"
            ):
                raise RuntimeError(
                    "Host container-log case did not record its expected skip"
                )
        elif status == "SKIP":
            if (
                skipped is None
                or skipped.get("type") != "Skipped"
                or not skipped.get("message", "").startswith(
                    "boot metrics unavailable:"
                )
            ):
                raise RuntimeError(f"Telemetry case was not invoked: {name}")
        elif status != "PASS" or skipped is not None:
            raise RuntimeError(f"Invalid telemetry outcome: {name}: {status}")
        outcomes[name] = {
            "status": status,
            "reason": skipped.get("message") if skipped is not None else None,
            "required": name in REQUIRED_CASES,
        }
    return {"status": "passed", "required": len(REQUIRED_CASES), "outcomes": outcomes}


def check_cli(reports):
    executable = ROOT / "bin/storm-trident"
    help_text = functional.command(
        executable, "run", "--help", capture=True, capture_errors=True
    )
    for option in ("-j", "-o", "-l"):
        if re.search(r"(?<!\S)" + re.escape(option) + r"\b", help_text) is None:
            raise RuntimeError(f"Installed Storm is missing common option {option}")
    scenario_help = functional.command(
        executable,
        "run",
        SCENARIO,
        "--",
        "--help",
        capture=True,
        capture_errors=True,
    )
    for option in (
        "--iso",
        "--namespace",
        "--network",
        "--storage-directory",
        "--test-image-dir",
        "--test-ring",
        "--pipeline-run",
        "--logstream-file",
        "--tracestream-file",
        "--verify-secure-boot",
    ):
        if re.search(re.escape(option) + r"\b", scenario_help) is None:
            raise RuntimeError(f"Installed Storm is missing scenario option {option}")
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "storm-cli-help.txt").write_text(help_text + "\n" + scenario_help)


def publish_allowlist(raw, reports):
    result = {"published": {}, "missing": []}
    for name in PUBLIC_FILES:
        source = raw / name
        if not source.exists():
            result["missing"].append(name)
            continue
        if (
            source.is_symlink()
            or not source.is_file()
            or source.stat().st_size > MAX_PUBLIC_BYTES
        ):
            raise RuntimeError(f"Invalid allowlisted report file: {name}")
        data = source.read_bytes()
        if PRIVATE_KEY.search(data):
            raise RuntimeError(f"Private key found in allowlisted report: {name}")
        (reports / name).write_bytes(data)
        result["published"][name] = functional.digest(reports / name)
    return result


def scenario_command(raw, images, iso, namespace, storage, network):
    return (
        ROOT / "bin/storm-trident",
        "run",
        SCENARIO,
        "-j",
        raw / "junit.xml",
        "-o",
        raw / "artifacts",
        "-l",
        raw / "logs",
        "--",
        "--iso",
        iso,
        "--test-image-dir",
        images,
        "--test-ring",
        "ci",
        "--pipeline-run",
        "--verify-secure-boot",
        "--namespace",
        namespace,
        "--storage-directory",
        storage,
        "--network",
        network,
        "--logstream-file",
        raw / "logstream.log",
        "--tracestream-file",
        raw / "tracestream.log",
    )


def execute(data, reports):
    run_id = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    namespace = f"trident-b3-{run_id}-{attempt}-ci-base-vm-host"
    storage = data / "guest-storage"
    if (
        storage.resolve(strict=True) != storage
        or not storage.is_dir()
        or storage.stat().st_uid != os.geteuid()
        or storage.stat().st_dev != data.stat().st_dev
        or storage.stat().st_dev == Path("/").stat().st_dev
    ):
        raise RuntimeError("Guest storage must be owned canonical data-disk storage")
    raw = data / "private-base-vm-host"
    raw.mkdir(mode=0o700)
    images = raw / "images"
    images.mkdir()
    cohort = json.loads((data / "reports/cohort.json").read_text())
    candidate = functional.command("git", "rev-parse", "HEAD", capture=True).strip()
    if functional.command("git", "status", "--porcelain", capture=True).strip():
        raise RuntimeError("Representative requires the clean exact-candidate source")
    if (
        cohort["candidate"] != candidate
        or cohort["status"] != "built"
        or cohort["exitCode"] != 0
        or cohort["containerCleanup"] != "passed"
    ):
        raise RuntimeError("Cohort is not the successful current candidate build")
    identities = {
        path: sha
        for outputs in cohort["images"].values()
        for path, sha in outputs.items()
    }
    expected_images = {
        str(data / "cohort/trident-installer/trident-installer.iso"),
        *(
            str(data / f"cohort/trident-testimage/trident-testimage_{index}.cosi")
            for index in range(2)
        ),
    }
    if set(identities) != expected_images:
        raise RuntimeError(
            "Cohort does not contain the exact initial installer and two clones"
        )
    for path, sha in identities.items():
        if functional.digest(path) != sha:
            raise RuntimeError(f"Candidate cohort output changed: {path}")
    for index, name in enumerate(("regular.cosi", "regular_v2.cosi")):
        os.link(
            data / f"cohort/trident-testimage/trident-testimage_{index}.cosi",
            images / name,
        )
    iso = data / "cohort/trident-installer/trident-installer.iso"
    check_cli(reports)
    owned = functional.FunctionalRun(reports, namespace, storage_directory=storage)
    result = {
        "candidate": candidate,
        "phase": "preparing",
        "namespace": namespace,
        "storageDirectory": str(storage),
        "scenario": SCENARIO,
        "testRing": "ci",
        "pipelineRun": True,
        "expectedRequired": REQUIRED_CASES,
        "expectedConditional": CONDITIONAL_CASES,
        "cohortSha256": functional.digest(data / "reports/cohort.json"),
    }

    def save():
        (reports / "summary.json").write_text(json.dumps(result, indent=2) + "\n")

    exit_code = 0
    save()
    try:
        owned.prepare()
        routes = json.loads(
            functional.command(
                "ip",
                "-j",
                "-4",
                "route",
                "show",
                "table",
                "all",
                capture=True,
            )
        )
        network = functional.select_network(
            routes,
            [
                functional.command("virsh", "net-dumpxml", name, capture=True)
                for name in owned.before["network"]
            ],
        )
        result.update(phase="running", network=network)
        save()
        output = functional.command(
            *scenario_command(raw, images, iso, namespace, storage, network),
            capture=True,
            capture_errors=True,
        )
        (raw / "console.log").write_text(output)
        result["execution"] = verify_junit(raw / "junit.xml")
        for path, sha in identities.items():
            if functional.digest(path) != sha:
                raise RuntimeError(f"Scenario mutated immutable cohort output: {path}")
        result["phase"] = "executed"
    except subprocess.CalledProcessError as error:
        traceback.print_exc()
        if isinstance(error.output, str):
            (raw / "console.log").write_text(error.output)
        exit_code = (
            error.returncode if error.returncode >= 0 else 128 - error.returncode
        )
    except SystemExit as error:
        exit_code = error.code
    finally:
        try:
            result["cleanup"] = owned.cleanup()
        except (RuntimeError, OSError, subprocess.CalledProcessError, ET.ParseError):
            traceback.print_exc()
            result["cleanup"] = {"status": "failed"}
            exit_code = exit_code or 1
        try:
            result["publication"] = publish_allowlist(raw, reports)
        except (RuntimeError, OSError):
            traceback.print_exc()
            result["publication"] = {"status": "failed"}
            exit_code = exit_code or 1
        if result["phase"] != "executed":
            exit_code = exit_code or 1
        result.update(phase="completed", exitCode=exit_code)
        save()
    return exit_code


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--check-cli", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    if args.check_cli:
        check_cli(args.reports)
        return
    data = Path(
        f"/mnt/storage/trident-e2e-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    if (
        args.reports != data / "reports/base_vm-host"
        or data.resolve(strict=True) != data
        or not data.is_dir()
        or data.stat().st_uid != os.geteuid()
        or data.stat().st_dev == Path("/").stat().st_dev
    ):
        raise RuntimeError(
            "Representative reports must belong to this exact data-disk run"
        )
    args.reports.mkdir()

    def interrupted(signum, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        process = functional.ACTIVE_COMMAND
        if process is not None and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                output, _ = process.communicate(timeout=600)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                output, _ = process.communicate()
            if isinstance(output, str) and (data / "private-base-vm-host").is_dir():
                (data / "private-base-vm-host/console.log").write_text(output)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    raise SystemExit(execute(data, args.reports))


if __name__ == "__main__":
    main()
