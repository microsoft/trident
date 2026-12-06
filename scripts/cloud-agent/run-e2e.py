#!/usr/bin/env python3
"""Qualify the complete representative B.3a CI scenario on an owned guest."""

import argparse
from collections import Counter
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import traceback
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
SCENARIO = "base_vm-host"
INSTALL_REQUIRED_CASES = (
    "install-vm-deps",
    "prepare-hc",
    "prepare-test-images",
    "setup-test-host",
    "install-os",
    "check-trident-ssh",
    "validate-install",
    "validate-host-diagnostics",
)
REQUIRED_CASES = INSTALL_REQUIRED_CASES + (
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
MAX_LOOP_DIAGNOSTIC_BYTES = 128 * 1024
PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
CI_CONFIGURATIONS = (
    "base",
    "combined",
    "encrypted-partition",
    "encrypted-raid",
    "encrypted-swap",
    "health-checks-install",
    "memory-constraint-combined",
    "raid-mirrored",
    "raid-resync-small",
    "raid-small",
    "rerun",
    "root-verity",
    "simple",
    "split",
    "usr-verity",
    "usr-verity-raid",
)
PR_HOST_EXCLUSIONS = {
    "encrypted-partition",
    "encrypted-raid",
    "encrypted-swap",
    "memory-constraint-combined",
    "raid-small",
}
AB_CONFIGURATIONS = {
    "base",
    "combined",
    "memory-constraint-combined",
    "raid-resync-small",
    "raid-small",
    "rerun",
    "root-verity",
    "usr-verity",
}
REBUILD_RAID_CONFIGURATIONS = {
    "encrypted-raid",
    "raid-mirrored",
    "raid-resync-small",
    "raid-small",
}
REBUILD_RAID_CASES = (
    "rebuild-raid-fail-disk",
    "rebuild-raid",
    "validate-rebuild-raid",
)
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


def verify_catalog(catalog, ring):
    if (
        not isinstance(catalog, dict)
        or set(catalog) != {"schemaVersion", "testRing", "scenarios"}
        or type(catalog["schemaVersion"]) is not int
        or catalog["schemaVersion"] != 1
        or catalog["testRing"] != ring
        or ring not in ("ci", "pr-e2e")
        or not isinstance(catalog["scenarios"], list)
    ):
        raise RuntimeError("Invalid installed Storm catalog envelope")
    expected = {}
    for runtime in ("host", "container"):
        for config in CI_CONFIGURATIONS:
            if runtime == "container" and config in (
                "memory-constraint-combined",
                "split",
            ):
                continue
            if ring == "pr-e2e" and (
                (runtime == "host" and config in PR_HOST_EXCLUSIONS)
                or (runtime == "container" and config == "raid-small")
            ):
                continue
            installer = (
                "trident-split-installer"
                if config == "split"
                else (
                    "trident-container-installer"
                    if runtime == "container"
                    else "trident-installer"
                )
            )
            expected[f"{config}_vm-{runtime}"] = (config, runtime, installer)
    profiles = {}
    for profile in catalog["scenarios"]:
        if (
            not isinstance(profile, dict)
            or set(profile)
            != {"scenario", "configuration", "runtime", "installerISO", "cases"}
            or not isinstance(profile["scenario"], str)
            or profile["scenario"] not in expected
            or profile["scenario"] in profiles
        ):
            raise RuntimeError("Unexpected or duplicate installed Storm profile")
        identity = profile["scenario"]
        if (
            (profile["configuration"], profile["runtime"], profile["installerISO"])
            != expected[identity]
            or not isinstance(profile["cases"], list)
            or not profile["cases"]
            or any(
                not isinstance(name, str)
                or re.fullmatch(r"[a-zA-Z0-9_-]+", name) is None
                for name in profile["cases"]
            )
            or len(set(profile["cases"])) != len(profile["cases"])
        ):
            raise RuntimeError(f"Invalid installed Storm profile metadata: {identity}")
        config = profile["configuration"]
        expected_cases = (
            REQUIRED_CASES + CONDITIONAL_CASES
            if config in AB_CONFIGURATIONS
            else INSTALL_REQUIRED_CASES
            + tuple(
                name
                for name in CONDITIONAL_CASES
                if name != "collect-ab-update-boot-metrics"
            )
        )
        if config in REBUILD_RAID_CONFIGURATIONS:
            expected_cases += REBUILD_RAID_CASES
        if Counter(profile["cases"]) != Counter(expected_cases):
            raise RuntimeError(f"Installed Storm case identities differ: {identity}")
        profiles[identity] = profile
    if set(profiles) != set(expected):
        raise RuntimeError(
            "Installed Storm profile selection differs from frozen scope"
        )
    if sum(len(profile["cases"]) for profile in profiles.values()) != (
        729 if ring == "ci" else 579
    ) or Counter(profiles[SCENARIO]["cases"]) != Counter(
        REQUIRED_CASES + CONDITIONAL_CASES
    ):
        raise RuntimeError("Installed Storm registered-case contract differs")
    return profiles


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
        "--installer-loop-diagnostics",
    ):
        if re.search(re.escape(option) + r"\b", scenario_help) is None:
            raise RuntimeError(f"Installed Storm is missing scenario option {option}")
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "storm-cli-help.txt").write_text(help_text + "\n" + scenario_help)
    for ring in ("ci", "pr-e2e"):
        catalog = reports / f"storm-{ring}-catalog.json"
        functional.command(
            executable,
            "script",
            "e2e-matrix",
            ring,
            "--catalog-file",
            catalog,
        )
        if catalog.is_symlink() or catalog.stat().st_size > MAX_PUBLIC_BYTES:
            raise RuntimeError("Invalid installed Storm catalog file")
        verify_catalog(json.loads(catalog.read_text()), ring)
    (reports / "storm-catalog-binary-sha256.txt").write_text(
        functional.digest(executable) + "\n"
    )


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


def observed_trident_domain(data):
    lines = data.splitlines()
    service = [line for line in lines if line.startswith(b"LOOP_DIAG service-pid:")]
    actual = [
        line for line in lines if line.startswith(b"LOOP_DIAG actual-trident-pid:")
    ]
    status = [
        line for line in lines if line.startswith(b"LOOP_DIAG domain-observation:")
    ]
    if (
        len(service) != 1
        or len(actual) != 1
        or status != [b"LOOP_DIAG domain-observation: passed"]
    ):
        return False
    service = re.fullmatch(
        rb"LOOP_DIAG service-pid: ([1-9][0-9]*) start-time: ([0-9]+)", service[0]
    )
    actual = re.fullmatch(
        rb"LOOP_DIAG actual-trident-pid: ([1-9][0-9]*) start-time: ([0-9]+) main-pid: ([1-9][0-9]*) context: system_u:system_r:trident_t:s0",
        actual[0],
    )
    return (
        service is not None
        and actual is not None
        and service.groups() == actual.groups()[:2]
        and actual[1] == actual[3]
    )


def helper_files(data):
    lines = data.splitlines()
    files = {}
    for name, path in (
        (b"repart", b"/usr/bin/systemd-repart"),
        (b"mkswap", b"/usr/sbin/mkswap"),
    ):
        selected = [
            line
            for line in lines
            if line.startswith(b"LOOP_DIAG helper-file: name=" + name + b" ")
        ]
        if len(selected) != 1:
            return None
        match = re.fullmatch(
            rb"LOOP_DIAG helper-file: name="
            + name
            + rb" path="
            + path
            + rb" identity=([0-9]+) ([1-9][0-9]*) ([0-7]{3,4}) actual=([a-zA-Z0-9_:,.-]{1,128}) expected=([a-zA-Z0-9_:,.-]{1,128})",
            selected[0],
        )
        if match is None or match[4] != match[5] or not int(match[3], 8) & 0o111:
            return None
        files[name] = match
    return files


def helper_access_queries(data, context, files):
    lines = data.splitlines()
    for name in (b"mkswap", b"loop-control"):
        prefix = b"LOOP_DIAG helper-access: name=" + name + b" "
        values = [line for line in lines if line.startswith(prefix)]
        status_prefix = b"LOOP_DIAG helper-access-status: name=" + name + b" "
        statuses = [line for line in lines if line.startswith(status_prefix)]
        query = (
            re.fullmatch(
                re.escape(status_prefix)
                + rb"query-status=0 filter-status=0 source="
                + re.escape(context)
                + rb" target=([a-zA-Z0-9_:,.-]{1,128}) class="
                + (b"file" if name == b"mkswap" else b"chr_file")
                + rb" scope=loaded-kernel",
                statuses[0],
            )
            if len(statuses) == 1
            else None
        )
        if (
            len(values) != 1
            or len(values[0]) > 4096
            or re.fullmatch(re.escape(prefix) + rb"allowed=\{[ \ta-z_]*\}", values[0])
            is None
            or query is None
            or name == b"mkswap"
            and query[1] != files[b"mkswap"][4]
        ):
            return False
    return True


def computed_helper_policy(data):
    lines = data.splitlines()
    service = [line for line in lines if line.startswith(b"LOOP_DIAG service-pid:")]
    status = [
        line
        for line in lines
        if line.startswith(b"LOOP_DIAG computed-policy-observation:")
    ]
    if (
        not observed_trident_domain(data)
        or len(service) != 1
        or status
        != [
            b"LOOP_DIAG computed-policy-observation: passed (expected only; not observed child identity)"
        ]
        or any(
            line.startswith(b"LOOP_DIAG computed-policy-failure:")
            or line == b"LOOP_DIAG computed-policy-worker: failed"
            for line in lines
        )
    ):
        return False
    frames = []
    for phase in (b"before", b"after"):
        prefix = b"LOOP_DIAG computed-" + phase + b"-"
        frame = b"\n".join(
            service
            + [
                b"LOOP_DIAG " + line[len(prefix) :]
                for line in lines
                if line.startswith(prefix)
            ]
        )
        if not observed_trident_domain(frame):
            return False
        files = helper_files(frame)
        if files is None:
            return False
        frames.append(files)
    if any(
        frames[0][name].groups() != frames[1][name].groups()
        for name in (b"repart", b"mkswap")
    ):
        return False
    selected = [
        line
        for line in lines
        if line.startswith(b"LOOP_DIAG computed-helper-expected-transition:")
    ]
    transition = (
        re.fullmatch(
            rb"LOOP_DIAG computed-helper-expected-transition: source=system_u:system_r:trident_t:s0 expected=([a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+(?:[:-][a-zA-Z0-9_,.-]+)*) scope=loaded-kernel",
            selected[0],
        )
        if len(selected) == 1
        else None
    )
    prefix = b"LOOP_DIAG computed-"
    queries = b"\n".join(
        b"LOOP_DIAG " + line[len(prefix) :] for line in lines if line.startswith(prefix)
    )
    return transition is not None and helper_access_queries(
        queries, transition[1], frames[0]
    )


def observed_helper_runtime(data):
    lines = data.splitlines()
    paths = {}
    allowed = {
        b"/bin",
        b"/sbin",
        b"/usr/bin",
        b"/usr/sbin",
        b"/usr/local/bin",
        b"/usr/local/sbin",
    }
    for name in (b"trident", b"repart"):
        selected = [
            line
            for line in lines
            if line.startswith(b"LOOP_DIAG helper-" + name + b"-path:")
        ]
        for line in selected:
            match = re.fullmatch(
                rb"LOOP_DIAG helper-"
                + name
                + rb"-path: pid: ([1-9][0-9]*) start-time: ([0-9]+) value: ([^\r\n]*)",
                line,
            )
            if match is None or (
                match[3] not in (b"unset", b"empty")
                and (
                    len(match[3]) > 1024
                    or any(part not in allowed for part in match[3].split(b":"))
                )
            ):
                raise RuntimeError("Unsafe or malformed runtime PATH diagnostic")
            paths[name] = match
        if len(selected) != 1:
            paths[name] = None
    actual = [line for line in lines if line.startswith(b"LOOP_DIAG helper-repart:")]
    status = [
        line for line in lines if line.startswith(b"LOOP_DIAG helper-observation:")
    ]
    audits = [line for line in lines if line.startswith(b"LOOP_DIAG helper-audit:")]
    if (
        not observed_trident_domain(data)
        or len(actual) != 1
        or status != [b"LOOP_DIAG helper-observation: passed"]
        or len(audits) != 2
        or any(paths[name] is None for name in paths)
    ):
        return False
    actual = re.fullmatch(
        rb"LOOP_DIAG helper-repart: pid: ([1-9][0-9]*) start-time: ([0-9]+) parent-pid: ([1-9][0-9]*) parent-start: ([0-9]+) context: ([a-zA-Z0-9_:,.-]+)",
        actual[0],
    )
    service = re.search(
        rb"^LOOP_DIAG service-pid: ([1-9][0-9]*) start-time: ([0-9]+)$",
        data,
        re.M,
    )
    files = helper_files(data)
    if actual is None or files is None:
        return False
    exe = (
        b"LOOP_DIAG helper-exe-file: pid="
        + actual[1]
        + b" start="
        + actual[2]
        + b" identity="
        + files[b"repart"][1]
        + b" "
        + files[b"repart"][2]
    )
    transition = (
        b"LOOP_DIAG helper-transition: expected="
        + actual[5]
        + b" actual="
        + actual[5]
        + b" scope=loaded-kernel"
    )
    for prefix, expected in (
        (b"LOOP_DIAG helper-exe-file:", exe),
        (b"LOOP_DIAG helper-transition:", transition),
    ):
        if [line for line in lines if line.startswith(prefix)] != [expected]:
            return False
    if not helper_access_queries(data, actual[5], files):
        return False
    for comm, audit in zip((b"systemd-repart", b"mkswap"), audits):
        query_prefix = (
            b"LOOP_DIAG helper-audit-query: command=ausearch --raw -c " + comm
        )
        if [line for line in lines if line.startswith(query_prefix)] != [
            query_prefix + b" -m AVC,USER_AVC -ts recent"
        ]:
            return False
        prefix = b"LOOP_DIAG helper-audit-input: comm=" + comm + b" "
        values = [line for line in lines if line.startswith(prefix)]
        if len(values) != 1:
            return False
        match = re.fullmatch(
            re.escape(prefix) + rb"shape=(raw-empty|records) bytes=([0-9]+)",
            values[0],
        )
        if match is None or int(match[2]) > 65536:
            return False
        empty = match[1] == b"raw-empty" and match[2] == b"0"
        records = match[1] == b"records" and int(match[2]) > 0
        if not (
            empty
            and b"query-status=1 filter-status=3" in audit
            or records
            and b"query-status=0 filter-status=0" in audit
        ):
            return False
    return (
        actual is not None
        and service is not None
        and actual[1] != actual[3]
        and actual.groups()[:2] == paths[b"repart"].groups()[:2]
        and actual.groups()[2:4] == paths[b"trident"].groups()[:2]
        and actual.groups()[2:4] == service.groups()
        and all(
            re.fullmatch(
                rb"LOOP_DIAG helper-audit: passed comm="
                + comm
                + rb" query-status=(?:0 filter-status=0|1 filter-status=3) \(observation only\)",
                line,
            )
            for comm, line in zip((b"systemd-repart", b"mkswap"), audits)
        )
    )


def publish_loop_diagnostics(raw, reports):
    source = raw / "artifacts/install/serial.log"
    if (
        any(path.is_symlink() for path in (source, source.parent, source.parent.parent))
        or not source.is_file()
        or source.stat().st_size > MAX_PUBLIC_BYTES
    ):
        raise RuntimeError("Missing or invalid private installer serial source")
    data = (
        b"\n".join(
            line.rstrip(b"\r")
            for line in source.read_bytes().splitlines()
            if line.startswith(b"LOOP_DIAG ")
        )
        + b"\n"
    )
    if (
        data == b"\n"
        or len(data) > MAX_LOOP_DIAGNOSTIC_BYTES
        or PRIVATE_KEY.search(data)
    ):
        raise RuntimeError("Missing, excessive or secret-bearing installer diagnostics")
    helper_observed = observed_helper_runtime(data)
    output = reports / "installer-loop-diagnostics.log"
    output.write_bytes(data)
    return {
        "sha256": functional.digest(output),
        "bytes": len(data),
        "preflightPassed": (
            b"LOOP_DIAG preflight-result: passed " in data
            and b"LOOP_DIAG preflight-exit: 0\n" in data
            and observed_trident_domain(data)
        ),
        "helperObservationPassed": helper_observed,
        "computedPolicyObservationPassed": computed_helper_policy(data),
        "postflightRecorded": b"LOOP_DIAG phase: post\n" in data,
    }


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
        "--installer-loop-diagnostics",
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


def stage_test_images(data, images, identities):
    staged = {}

    def identity(info):
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_mode,
        )

    for index, name in enumerate(("regular.cosi", "regular_v2.cosi")):
        source = data / f"cohort/trident-testimage/trident-testimage_{index}.cosi"
        destination = images / name
        before = source.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_dev != data.stat().st_dev:
            raise RuntimeError(f"Invalid candidate COSI source: {source}")
        # MIC outputs need not belong to this user; protected hardlinks reject them.
        with source.open("rb") as stream:
            if identity(os.fstat(stream.fileno())) != identity(before):
                raise RuntimeError(f"Candidate COSI changed while opening: {source}")
            with destination.open("xb") as output:
                shutil.copyfileobj(stream, output)
        if identity(source.lstat()) != identity(before):
            raise RuntimeError(f"Candidate COSI changed while staging: {source}")
        if functional.digest(destination) != identities[str(source)]:
            raise RuntimeError(f"Staged COSI differs from candidate cohort: {source}")
        staged[str(destination)] = identities[str(source)]
    return staged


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
    staged = stage_test_images(data, images, identities)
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
        "stagedImages": {
            path: {
                "sha256": sha,
                "uid": Path(path).stat().st_uid,
                "device": Path(path).stat().st_dev,
            }
            for path, sha in staged.items()
        },
        "sourceImageUids": {
            path: Path(path).stat().st_uid
            for path in identities
            if path.endswith(".cosi")
        },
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
        for path, sha in {**identities, **staged}.items():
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
        try:
            result["loopDiagnostics"] = publish_loop_diagnostics(raw, reports)
            if exit_code == 0 and not result["loopDiagnostics"]["preflightPassed"]:
                raise RuntimeError(
                    "Installer policy or actual Trident domain did not qualify"
                )
            if (
                exit_code == 0
                and not result["loopDiagnostics"]["helperObservationPassed"]
            ):
                raise RuntimeError(
                    "Actual partition helper observation did not qualify"
                )
        except (RuntimeError, OSError):
            traceback.print_exc()
            result["loopDiagnostics"] = {"status": "failed"}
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
