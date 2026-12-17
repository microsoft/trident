"""Bounded same-job Storm qualification using the frozen public stock cohort."""

import argparse
import bisect
from collections import Counter
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import threading
import time
import xml.etree.ElementTree as ET

import independent_builds
import public_cohort
import source_only as common
import vm_host

SCENARIO_SECONDS = 3000
CLEANUP_SECONDS = 300
JOB_WORK_SECONDS = 75 * 60
REGULAR_HOST = {
    "base",
    "health-checks-install",
    "raid-mirrored",
    "raid-resync-small",
    "simple",
}
# Approved Storm selections. Each batch lists its scenarios in run order with a
# per-scenario budget (seconds) and declares the image cohort it needs. The
# default reproduces the original pr-e2e admission. Qualification batches record
# failures and continue, because a failure is itself the evidence, and require
# every listed scenario to be admitted.
DEFAULT_BATCH = "pr-e2e-regular"
REGULAR = {"installer": "overlay", "cosis": ["regular"], "containerArchive": False}
CONTAINER = {"installer": "container", "cosis": ["container-regular"], "containerArchive": True}


HOST_SAMPLE_SECONDS = 60
GUEST_STORAGE = "guest-storage"


def host_sample(proc=Path("/proc")):
    """One job-log line of host memory state; streamed output survives a lost runner."""
    meminfo = {}
    for line in (proc / "meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        meminfo[key] = int(value.split()[0]) // 1024 if value.split() else 0
    load = (proc / "loadavg").read_text().split()[:3]
    qemu_rss = 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if not (entry / "comm").read_text().startswith("qemu-system"):
                continue
            for line in (entry / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    qemu_rss = max(qemu_rss, int(line.split()[1]) // 1024)
        except OSError:
            continue  # process exited while sampling
    root = os.statvfs("/")
    return (
        f"HOST_SAMPLE root_free_mb={root.f_bavail * root.f_frsize // 1024**2} "
        f"mem_available_mb={meminfo.get('MemAvailable', 0)} "
        f"swap_free_mb={meminfo.get('SwapFree', 0)} load={'/'.join(load)} "
        f"qemu_top_rss_mb={qemu_rss}"
    )


class HostSampler:
    """Background sampler writing to stderr in one write() per line.

    stdout carries the driver's STORM_* records; a separate stream and a single
    short write (atomic below PIPE_BUF) keep samples from splitting those lines.
    """

    def __init__(self, interval=HOST_SAMPLE_SECONDS, fd=2):
        self.interval, self.fd = interval, fd
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="host-sampler", daemon=True)

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                line = host_sample()
            except (OSError, ValueError) as error:
                line = f"HOST_SAMPLE unavailable: {type(error).__name__}"
            try:
                os.write(self.fd, (line[:1000] + "\n").encode())
            except OSError:
                return
            self.stop_event.wait(self.interval)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=10)


def start_host_sampler(interval=HOST_SAMPLE_SECONDS):
    return HostSampler(interval).start()


def qualification(scenarios, cohort, ring="ci"):
    return {
        "ring": ring,
        "scenarios": scenarios,
        "cohort": cohort,
        "required": None,
        "stopOnFailure": False,
        "requireAll": True,
        "expected": (30, 729) if ring == "ci" else (24, 579),
    }


BATCHES = {
    DEFAULT_BATCH: {
        "ring": "pr-e2e",
        "scenarios": [
            [name + "_vm-host", SCENARIO_SECONDS]
            for name in sorted(REGULAR_HOST, key=lambda name: (name != "base", name))
        ],
        "cohort": REGULAR,
        "required": "base_vm-host",
        "stopOnFailure": True,
        "requireAll": False,
        "expected": (24, 579),
    },
    # Local karhu-ubuntu: failing encrypted scenarios took ~640 s including the
    # 600 s login wait and OnFailure disk capture; the control took ~120 s.
    "encrypted-host-ci": qualification(
        [
            ["encrypted-swap_vm-host", 900],
            ["encrypted-partition_vm-host", 900],
            ["encrypted-raid_vm-host", 900],
        ],
        REGULAR,
    ),
    # Budgets are about 1.8x the local karhu-ubuntu duration, longest first.
    "H-R": qualification(
        [
            ["raid-resync-small_vm-host", 1800],
            ["raid-mirrored_vm-host", 900],
            ["health-checks-install_vm-host", 400],
            ["simple_vm-host", 400],
        ],
        REGULAR,
    ),
    "H-CI": qualification(
        [["raid-small_vm-host", 1600], ["base_vm-host", 1000]], REGULAR
    ),
    "H-V": qualification(
        [["root-verity_vm-host", 1000]],
        {"installer": "overlay", "cosis": ["verity"], "containerArchive": False},
    ),
    "S-R": qualification(
        [["split_vm-host", 400]],
        {"installer": "split", "cosis": ["regular"], "containerArchive": False},
    ),
    "C-R1": qualification(
        [
            ["raid-mirrored_vm-container", 1000],
            ["encrypted-raid_vm-container", 900],
            ["base_vm-container", 900],
            ["simple_vm-container", 400],
        ],
        CONTAINER,
    ),
    "C-R2": qualification(
        [
            ["raid-resync-small_vm-container", 1000],
            ["encrypted-partition_vm-container", 900],
            ["encrypted-swap_vm-container", 400],
            ["health-checks-install_vm-container", 400],
        ],
        CONTAINER,
    ),
    # Signed usr-verity cohorts; every configuration below uses only usrverity.cosi.
    "H-U1": qualification(
        [["usr-verity_vm-host", 1000], ["usr-verity-raid_vm-host", 600],
         ["memory-constraint-combined_vm-host", 1100]],
        {"installer": "overlay", "cosis": [], "signedCosis": ["usrverity"], "containerArchive": False},
    ),
    "H-U2": qualification(
        [["combined_vm-host", 1100], ["rerun_vm-host", 1200]],
        {"installer": "overlay", "cosis": [], "signedCosis": ["usrverity"], "containerArchive": False},
    ),
    # One combined-class scenario per job, as ADO runs them, after H-U2 run
    # 49989248200 lost its runner with two in one job.
    "H-U2a": qualification(
        [["combined_vm-host", 1100]],
        {"installer": "overlay", "cosis": [], "signedCosis": ["usrverity"], "containerArchive": False},
    ),
    "H-U2b": qualification(
        [["rerun_vm-host", 1200]],
        {"installer": "overlay", "cosis": [], "signedCosis": ["usrverity"], "containerArchive": False},
    ),
    # Harness retry of memory-constraint-combined after H-U1 run 49979496767
    # (driver KeyError on a monitor_failed observation; evidence now captured).
    "H-U3": qualification(
        [["memory-constraint-combined_vm-host", 1100]],
        {"installer": "overlay", "cosis": [], "signedCosis": ["usrverity"], "containerArchive": False},
    ),
    "C-U1": qualification(
        [["usr-verity_vm-container", 1100], ["usr-verity-raid_vm-container", 700]],
        {"installer": "container", "cosis": [], "signedCosis": ["container-usrverity"], "containerArchive": True},
    ),
    "C-U2": qualification(
        [["combined_vm-container", 1300], ["rerun_vm-container", 1300]],
        {"installer": "container", "cosis": [], "signedCosis": ["container-usrverity"], "containerArchive": True},
    ),
    # Container combined-class scenarios one per job, matching ADO (see H-U2a/H-U2b).
    "C-U2a": qualification(
        [["combined_vm-container", 1300]],
        {"installer": "container", "cosis": [], "signedCosis": ["container-usrverity"], "containerArchive": True},
    ),
    "C-U2b": qualification(
        [["rerun_vm-container", 1300]],
        {"installer": "container", "cosis": [], "signedCosis": ["container-usrverity"], "containerArchive": True},
    ),
    "C-V": qualification(
        [["root-verity_vm-container", 900], ["raid-small_vm-container", 900]],
        {
            "installer": "container",
            "cosis": ["container-regular", "container-verity"],
            "containerArchive": True,
        },
    ),
}


# Rollback/servicing on QEMU exactly as testing_rollback/ and testing_servicing/
# testing-template.yml invoke them: run under sudo, --secure-boot only for the
# non-UKI flavor, servicing with rollbackTesting=true and 3 iterations.
VM_NAME = "trident-vm-verity-test"
SYSEXT_SECONDS = 600
VM_SERIAL = Path(f"/tmp/{VM_NAME}.log")
VM_CASES = {
    "rollback": ["prepare-qcow2", "deploy-vm", "check-deployment", "multi-rollback",
                 "skip-to-ab-rollback", "split-rollback", "collect-logs", "cleanup-vm"],
    "servicing": ["publish-sig-image", "deploy-vm", "check-deployment", "update-loop",
                  "rollback", "collect-logs", "cleanup-vm"],
}
BATCHES["VM"] = {
    "kind": "vm",
    "ring": None,
    "runs": [
        ["rollback", "qemu", 900],
        ["servicing", "qemu", 900],
        ["rollback", "uki", 900],
        ["servicing", "uki", 900],
    ],
    "cohort": {"installer": None, "cosis": [], "containerArchive": False, "vm": ["qemu", "uki"]},
    "required": None,
    "stopOnFailure": False,
    "requireAll": True,
    "expected": (4, 30),
}
# Servicing-only rerun after the rollback profiles qualified (run 49909891983).
BATCHES["VM-S"] = {
    **BATCHES["VM"],
    "runs": [run for run in BATCHES["VM"]["runs"] if run[0] == "servicing"],
    "expected": (2, 14),
}
for _name in ("VM", "VM-S"):
    BATCHES[_name]["scenarios"] = [[f"{kind}-{flavor}", seconds] for kind, flavor, seconds in BATCHES[_name]["runs"]]

# AZL unattended installer ISO, built as azl_installer/azl-installer.yml does
# (first regular COSI + liveinstaller, stock testimages.py, isopatch) and tested
# exactly as validate-azl-installer-iso.yml does. Fixed names and paths come from
# the candidate's templates, so a fresh host must hold none of them.
AZL_VM = "azl-installer-test-vm"
AZL_NETWORK = AZL_VM + "-net"
AZL_SUBNET = "192.168.242."
AZL_TEMPLATES = ".pipelines/templates/stages/azl_installer"
AZL_HOST_CONFIG = "tests/azl-installer/host-configuration.yaml"
AZL_ISO = Path("/tmp/azl-installer.iso")
AZL_VOLUME = Path(f"/tmp/{AZL_VM}-volume.qcow2")
AZL_SERIAL = Path(f"/tmp/{AZL_VM}-serial0.log")
AZL_TEST_LOG = Path("/tmp/test.log")
AZL_FIXED = (AZL_ISO, AZL_VOLUME, AZL_SERIAL, AZL_TEST_LOG)
AZL_NVRAM = Path(f"/var/lib/libvirt/qemu/nvram/{AZL_VM}_VARS.fd")
AZL_TOOLS_SECONDS = 900
AZL_TEST_SECONDS = 600  # "Test azl-installer ISO" timeoutInMinutes: 10
AZL_CASE = "validate-azl-installer-iso"
BATCHES["AZL-ISO"] = {
    "kind": "azl-iso",
    "ring": None,
    "scenarios": [
        ["azl-unattended", AZL_TOOLS_SECONDS + public_cohort.AZL_INSTALLER_BUILD_SECONDS + AZL_TEST_SECONDS]
    ],
    "cohort": {"installer": None, "cosis": ["regular"], "containerArchive": False},
    "required": None,
    "stopOnFailure": False,
    "requireAll": True,
    "expected": (1, 1),
}


def vm_flags(kind, flavor, mic):
    flags = ["--verbose"]
    if flavor != "uki":
        flags.append("--secure-boot")
    if kind == "rollback":
        flags += ["--uki", "--image-customizer-image", mic]
        if flavor == "qemu":
            flags += ["--skip-extension-testing", "--skip-runtime-updates", "--skip-netplan-runtime-testing"]
    else:
        flags += ["--retry-count", "3", "--rollback-retry-count", "3", "--rollback"]
    return flags


def selected_names(batch):
    return [name for name, _ in batch["scenarios"]]


def scenario_budget(batch, name):
    return dict(batch["scenarios"])[name]

PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
OTHER_PRIVATE_KEY = re.compile(
    rb"-----BEGIN PGP (?:PRIVATE|SECRET) KEY BLOCK-----"
    rb"|PuTTY-User-Key-File-\d+:|openssh-key-v1"
)
PEM_BOUNDARY = re.compile(rb"-----(BEGIN|END) ([A-Z0-9][A-Z0-9 -]*)-----")
SERIAL_REDACTION_NEIGHBORS = 2
HOST_APT_OPTIONS = (
    "-o",
    "Acquire::Retries=3",
    "-o",
    "Acquire::http::Timeout=60",
    "-o",
    "Acquire::https::Timeout=60",
)
SECRET = re.compile(
    rb"(?i)\b(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}"
    rb"|(?:AKIA|ASIA)[A-Z0-9]{16}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+)\b"
    rb"|\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic)\s+\S+"
    rb"|\b(?:password(?:[_-]?hash)?|hashed[_-]?password|passwd|token|secret"
    rb"|authorization|client[_-]?secret|access[_-]?token"
    rb"|accountkey|sharedaccesssignature)[\"']?\s*[:=]\s*[\"']?"
    rb"(?!(?:null|none|true|false)\b)[^\s\"',;}\]]+"
    rb"|://[^/\s:@]+:[^/\s@]+@"
    rb"|[?&](?:sig|token|access_token|client_secret|password)=[^&\s]+"
)
VT_ESCAPE = re.compile(
    r"(?:\x1b\]|\x9d)[\s\S]*?(?:\x07|\x1b\\|\x9c|$)"
    r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[\s\S]*?(?:\x1b\\|\x9c|$)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]|[\x80-\x9f]"
)
C0_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f]")
DIAGNOSTIC_LINE = re.compile(
    r"(?i)(?:trident.*\b(?:ERROR|WARN)\b|\b(?:ERROR|WARN)\b.*trident"
    r"|lastError|\bpanic(?:ked)?\b|avc:|\bdenied\b)"
)
MAX_DIAGNOSTIC_LINES = 400
MAX_DIAGNOSTIC_LINE_CHARS = 4096
MAX_TEXT = 64 * 1024**2
MAX_PROJECTED_TEXT = 256 * 1024
MAX_PUBLIC_TOTAL = 32 * 1024**2
QEMU_UNIT_CREATED = (
    "Created symlink /etc/systemd/system/multi-user.target.wants/run-qemu.mount"
    " -> /lib/systemd/system/run-qemu.mount."
)


def helpers(source, command):
    spec = importlib.util.spec_from_file_location(
        "public_storm_candidate", source / "scripts/cloud-agent/run-e2e.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = source
    module.functional.ROOT = source

    def invoke(*args, capture=False, capture_errors=False):
        argv = list(map(str, args))
        if argv[0] == "virsh" and "-c" not in argv:
            argv[1:1] = ["-c", "qemu:///system"]
        return command("guest-resource", argv)

    module.functional.command = invoke
    return module


def counts(state):
    cases = Counter(
        case["status"]
        for profile in state["profiles"].values()
        for case in profile["cases"].values()
    )
    return {
        "scenarios": len(state["profiles"]),
        "cases": sum(cases.values()),
        "passed": cases["PASS"],
        "failed": cases["FAIL"] + cases["ERROR"],
        "skipped": cases["SKIP"],
        "notRun": cases["NOT_RUN"],
        "unverified": cases["UNKNOWN"],
    }


def apply_junit(path, profile):
    if path.is_symlink() or path.stat().st_size > MAX_TEXT:
        raise RuntimeError("Invalid Storm JUnit file")
    cases = list(ET.parse(path).iter("testcase"))
    expected = Counter((profile["scenario"], name) for name in profile["cases"])
    if Counter((case.get("classname"), case.get("name")) for case in cases) != expected:
        raise RuntimeError("Storm JUnit differs from the frozen registered cases")
    # Validate every case before committing any, so a rejected report never
    # leaves partial outcomes behind.
    staged = {}
    for case in cases:
        name, status = case.get("name"), case.get("status")
        failure, error, skip = (
            case.find("failure"),
            case.find("error"),
            case.find("skipped"),
        )
        reason = None
        if failure is not None or error is not None:
            status = "FAIL" if failure is not None else "ERROR"
            node = failure if failure is not None else error
            reason = node.get("message") or node.text
        elif status == "PASS" and skip is None:
            pass
        elif skip is not None and skip.get("type") == "Skipped" and status == "SKIP":
            reason = skip.get("message")
        elif skip is not None and skip.get("type") == "NotRun" and status != "PASS":
            status, reason = "NOT_RUN", skip.get("message")
        else:
            raise RuntimeError(f"Unrecognized Storm JUnit outcome: {name}:{status}")
        duration = case.get("time", "")
        if len(duration) > 64 or not re.fullmatch(
            r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", duration
        ):
            duration = "UNKNOWN"
        staged[name] = {
            "status": status,
            "reason": reason,
            "durationSeconds": duration,
        }
    profile["cases"].update(staged)


def echo_results(state):
    for name, profile in state.get("profiles", {}).items():
        if profile.get("resultsEchoed"):
            continue
        for case, outcome in profile["cases"].items():
            print(
                f"STORM_CASE scenario={name} case={case} status={outcome['status']} "
                f"duration_seconds={outcome.get('durationSeconds', 'UNKNOWN')}",
                flush=True,
            )
        profile["resultsEchoed"] = True


def build_tools(runtime, checkout):
    setup = runtime.result["storm"]["tooling"] = {}
    runtime.env.update(independent_builds.build_environment(runtime.root, runtime.env))
    for name, provision in (
        ("go", independent_builds.provision_go),
        ("protoc", independent_builds.provision_protoc),
    ):
        provision(checkout, runtime.reports, runtime.env, setup.setdefault(name, {}))
        runtime.persist()
        if not setup[name]["ready"]:
            raise RuntimeError(f"Private {name} prerequisite failed: {setup[name]}")
    runtime.env["PATH"] = os.pathsep.join(
        (
            str(Path(setup["go"]["executable"]).parent),
            str(runtime.root / "protoc/bin"),
            str(runtime.root / "gopath/bin"),
            runtime.env["PATH"],
        )
    )
    pins = (checkout / "scripts/cloud-agent/setup.sh").read_text()
    for variable, package in (
        ("PROTOC_GEN_GO_VERSION", "google.golang.org/protobuf/cmd/protoc-gen-go"),
        ("PROTOC_GEN_GO_GRPC_VERSION", "google.golang.org/grpc/cmd/protoc-gen-go-grpc"),
    ):
        match = re.search(r"^readonly " + variable + r'="(v[0-9.]+)"$', pins, re.M)
        if not match:
            raise RuntimeError("Candidate protoc plugin pin missing")
        runtime.command(
            "guest-protoc-plugin",
            ["go", "install", package + "@" + match[1]],
            cwd=checkout,
        )
    runtime.command("guest-go-tools", ["make", "go-tools"], cwd=checkout)
    setup["binaries"] = {
        path.name: common.digest(path)
        for path in (checkout / "bin").iterdir()
        if path.name in ("storm-trident", "virtdeploy", "netlaunch", "isopatch")
    }
    if set(setup["binaries"]) != {
        "storm-trident",
        "virtdeploy",
        "netlaunch",
        "isopatch",
    }:
        raise RuntimeError("Candidate guest tooling outputs missing")
    runtime.persist()


def prepare_host(runtime):
    def command(name, argv):
        if name != "vm-host-packages":
            return runtime.command(name, argv)
        before = runtime.host_devices("before-vm-host-packages")
        runtime.verify_devices("beforeVmHostPackagesDeviceDelta", before)
        text = runtime.command(name, [*argv[:5], *HOST_APT_OPTIONS, *argv[5:]])
        key = next(reversed(runtime.result["commands"]))
        after = runtime.host_devices("after-vm-host-packages")
        runtime.result["storm"]["hostDependencyEvidence"] = {
            "before": before,
            "after": after,
            "commandKey": key,
        }
        runtime.persist()
        runtime.verify_devices("afterVmHostPackagesDeviceDelta", after)
        return text

    vm_host.prepare(runtime.root, runtime.env, command)


def qemu_setup(runtime):
    proof = runtime.result.get("storm", {}).get("hostDependencyEvidence")
    if proof is None:
        return None
    record = runtime.result["commands"][proof["commandKey"]]
    expected = [
        "sudo",
        "-n",
        "env",
        "NEEDRESTART_MODE=a",
        "apt-get",
        *HOST_APT_OPTIONS,
        "-y",
        "install",
        *vm_host.PACKAGES,
    ]
    path = Path(record["stdout"])
    if (
        record["command"] != expected
        or record["status"] != "PASS"
        or record["exitCode"] != 0
        or path.parent != runtime.reports
        or path.resolve(strict=True) != path
        or common.digest(path) != record["stdoutSha256"]
    ):
        raise RuntimeError(
            "QEMU setup output differs from the approved dependency receipt"
        )
    return {
        "before": proof["before"],
        "after": proof["after"],
        "unitEvidence": {
            "created": QEMU_UNIT_CREATED in path.read_text().splitlines(),
            "line": QEMU_UNIT_CREATED,
            "commandKey": proof["commandKey"],
            "stdoutSha256": record["stdoutSha256"],
            "completed": record["completed"],
        },
    }


def cleanup(runtime):
    state = runtime.result.get("storm", {})
    if state.get("isoGuest"):
        iso_cleanup(runtime)
        return
    if state.get("vmGuest"):
        vm_cleanup(runtime)
        return
    guest = state.get("guest")
    if not guest or not guest["armed"]:
        return
    names = selected_names(BATCHES[state.get("batch", DEFAULT_BATCH)])
    if guest["scenario"] not in names or guest["namespace"] != (
        f"trident-public-{runtime.result['run']}-{runtime.result['attempt']}-"
        f"{names.index(guest['scenario'])}"
    ):
        raise RuntimeError("Guest cleanup namespace differs from frozen run authority")
    if guest["before"]["domain"] or set(guest["before"]["pool"]) - {"default"}:
        raise RuntimeError("Guest cleanup lacks a fresh-host inventory receipt")
    module = helpers(runtime.source, runtime.command)
    storage = guest.get("storageDirectory")
    if storage is not None and storage != str(runtime.root / GUEST_STORAGE):
        raise RuntimeError("Guest storage directory differs from the owned DATA location")
    if guest.get("cleaned"):
        if module.functional.inventory() != guest["before"]:
            raise RuntimeError("Guest inventory changed after verified cleanup")
        if any(
            Path(path).exists() or Path(path).is_symlink()
            for path in module.functional.pool_targets(guest["namespace"], storage).values()
        ):
            raise RuntimeError("Guest pool target reappeared after cleanup")
        revoke_guest_search(runtime, "guest")
        return
    module.functional.ROOT = runtime.root / "work/candidate"
    try:
        proof = module.functional.FunctionalRun(
            runtime.reports, guest["namespace"], before=guest["before"], armed=True,
            storage_directory=storage,
        ).cleanup()
    finally:
        # Owned-DATA cleanup requires the original 0700 modes even if teardown failed.
        revoke_guest_search(runtime, "guest")
    guest.update(cleaned=True, cleanup=proof)
    state.setdefault("cleanupProofs", []).append(
        {"namespace": guest["namespace"], **proof}
    )
    runtime.persist()


def run(runtime):
    try:
        kind = BATCHES[runtime.result.get("stormBatch", DEFAULT_BATCH)].get("kind")
        if kind == "vm":
            run_vm(runtime)
        elif kind == "azl-iso":
            run_iso(runtime)
        else:
            run_profiles(runtime)
    finally:
        echo_results(runtime.result.get("storm", {}))


def run_profiles(runtime):
    batch_name = runtime.result.get("stormBatch", DEFAULT_BATCH)
    batch = BATCHES[batch_name]
    ring = batch["ring"]
    state = runtime.result["storm"] = {
        "status": "RUNNING",
        "batch": batch_name,
        "profiles": {},
        "scope": f"{ring}, amd64, regular-host inputs, batch {batch_name}",
        "expectedScenarios": batch["expected"][0],
        "expectedCases": batch["expected"][1],
    }
    runtime.persist()
    checkout = runtime.root / "work/candidate"
    build_tools(runtime, checkout)
    module = helpers(checkout, runtime.command)
    module.check_cli(runtime.reports)
    catalog = json.loads((runtime.reports / f"storm-{ring}-catalog.json").read_text())
    profiles = module.verify_catalog(catalog, ring)
    selected = selected_names(batch)
    if not set(selected) <= set(profiles):
        raise RuntimeError("Batch selects a scenario missing from the native catalog")
    for name, profile in profiles.items():
        state["profiles"][name] = {
            "scenario": name,
            "cases": {
                case: {
                    "status": "NOT_RUN",
                    "reason": "Not reached before admission stopped",
                }
                for case in profile["cases"]
            },
        }
        if name not in selected:
            for case in state["profiles"][name]["cases"].values():
                case["reason"] = (
                    "Requires a different stock image variant; follow-up held"
                    if profile["runtime"] != "host"
                    or profile["configuration"] not in REGULAR_HOST
                    else f"Not selected by approved batch {batch_name}"
                )
    state["counts"] = counts(state)
    runtime.persist()
    # This is the already approved disposable-host setup, not an ADO input path.
    prepare_host(runtime)
    runtime.env["LIBVIRT_DEFAULT_URI"] = "qemu:///system"
    image_dir = runtime.root / "storm-inputs"
    image_dir.mkdir(mode=0o700)
    images = runtime.result["images"]
    cohort = batch["cohort"]
    staged = []
    for kind in cohort["cosis"]:
        prefix, stage = public_cohort.COSIS[kind][2], public_cohort.COSIS[kind][3]
        staged += [
            (f"{stage}.cosi", f"{prefix}_0.cosi"),
            (f"{stage}_v2.cosi", f"{prefix}_1.cosi"),
        ]
    for kind in cohort.get("signedCosis", []):
        image, stage, _ = public_cohort.SIGNED_COSIS[kind]
        staged += [
            (f"{stage}.cosi", f"{image}_0.cosi"),
            (f"{stage}_v2.cosi", f"{image}_1.cosi"),
        ]
    if cohort["containerArchive"]:
        archive = public_cohort.CONTAINER_ARCHIVE
        staged.append((archive, archive))
    if len({name for name, _ in staged}) != len(staged):
        raise RuntimeError("Cohort stages two images under one Storm name")
    installer_iso = public_cohort.INSTALLERS[cohort["installer"]][3]
    for name, stock in staged:
        target = image_dir / name
        shutil.copyfile(images[stock]["path"], target)
        if common.digest(target) != images[stock]["sha256"]:
            raise RuntimeError("Storm input copy differs from stock cohort")
    for index, name in enumerate(selected):
        remaining_seconds = (
            int(runtime.result["stormDeadline"] - time.monotonic()) - CLEANUP_SECONDS
        )
        budget = scenario_budget(batch, name)
        scenario_seconds = min(budget, remaining_seconds)
        if scenario_seconds < (
            600 if index == 0 and not batch["requireAll"] else budget
        ):
            for remaining in selected[index:]:
                for case in state["profiles"][remaining]["cases"].values():
                    case["reason"] = (
                        "Insufficient time within the approved 90-minute job"
                    )
            break
        raw = runtime.root / "storm-private" / name
        raw.mkdir(mode=0o700, parents=True)
        namespace = f"trident-public-{runtime.result['run']}-{runtime.result['attempt']}-{index}"
        # Guest disks on the owned data disk, as run-e2e.py does: the 1ES root disk
        # has ~14 GB free and the combined configurations exhaust it (I36).
        storage = runtime.root / GUEST_STORAGE
        storage.mkdir(mode=0o700, exist_ok=True)
        owner = module.functional.FunctionalRun(
            runtime.reports, namespace, storage_directory=str(storage)
        )
        owner.prepare()
        routes = json.loads(
            runtime.command("guest-routes", ["ip", "-j", "route", "show"])
        )
        networks = [
            runtime.command(
                "guest-network-xml",
                ["virsh", "-c", "qemu:///system", "net-dumpxml", net],
            )
            for net in owner.before["network"]
        ]
        network = module.functional.select_network(routes, networks)
        state["guest"] = {
            "storageDirectory": str(storage),
            "namespace": namespace,
            "before": owner.before,
            "armed": True,
            "cleaned": False,
            "scenario": name,
            "network": network,
        }
        runtime.persist()
        # libvirt-qemu needs search (o+x only) down to the namespace pools. The
        # candidate's legacy layout (/var/lib/<ns>-nvram, mode 0777, under 0755
        # /var/lib) has the same exposure, so this matches the stock pipeline.
        isolate_siblings(runtime, runtime.root, GUEST_STORAGE, "guest")
        grant_guest_search(runtime, [runtime.root, storage], holder="guest")
        state["profiles"][name]["attempted"] = True
        for case in state["profiles"][name]["cases"].values():
            case.update(
                status="UNKNOWN", reason="Command admitted; no verified JUnit yet"
            )
        state["counts"] = counts(state)
        runtime.persist()
        argv = [
            str(checkout / "bin/storm-trident"),
            "run",
            name,
            "-o",
            str(raw / "artifacts"),
            "-j",
            str(raw / "junit.xml"),
            "--",
            "--pipeline-run",
            "--test-ring",
            ring,
            "--iso",
            images[installer_iso]["path"],
            "--test-image-dir",
            str(image_dir),
            "--namespace",
            namespace,
            "--network",
            network,
            "--logstream-file",
            str(raw / "logstream.jsonl"),
            "--tracestream-file",
            str(raw / "tracestream.jsonl"),
            "--storage-directory",
            str(storage),
        ]
        signing = [
            runtime.result["signingCerts"][kind]["path"] for kind in cohort.get("signedCosis", [])
        ]
        if signing:
            # test_execution_template.yml:185 passes the usrverity image's ca_cert.pem.
            argv += ["--signing-cert", signing[0]]
        try:
            runtime.command(
                "guest-scenario",
                [
                    sys.executable,
                    str(Path(__file__).with_name("idle_control.py")),
                    "--reports",
                    str(raw / "observer"),
                    "--seconds",
                    str(scenario_seconds),
                    "--command-cleanup-grace",
                    str(CLEANUP_SECONDS),
                    "--observe-command",
                    *argv,
                ],
                cwd=checkout,
                required=False,
                timeout=scenario_seconds + CLEANUP_SECONDS + 120,
            )
            observation = json.loads((raw / "observer/state.json").read_text())
            state["profiles"][name]["command"] = observation["command_observation"]
            print(
                f"STORM_OBSERVER scenario={name} "
                f"exit_code={observation['command_observation'].get('exit_code')} "
                f"status={observation['command_observation'].get('status')}",
                flush=True,
            )
            junit_error = None
            try:
                apply_junit(raw / "junit.xml", state["profiles"][name])
            except (OSError, ET.ParseError, RuntimeError) as error:
                # A timed-out or killed Storm may leave no usable JUnit. Only the
                # fail-and-continue batch records this as an unverified failure.
                if batch["stopOnFailure"]:
                    raise
                junit_error = f"{type(error).__name__}: {error}"[:512]
                state["profiles"][name]["junitError"] = junit_error
            finally:
                echo_results({"profiles": {name: state["profiles"][name]}})
            projected = ET.Element("testsuite", name=name)
            for case_name, outcome in state["profiles"][name]["cases"].items():
                case = ET.SubElement(
                    projected,
                    "testcase",
                    classname=name,
                    name=case_name,
                    status=outcome["status"],
                    time=outcome.get("durationSeconds", "UNKNOWN"),
                )
                if outcome["status"] != "PASS":
                    kind = (
                        "failure"
                        if outcome["status"] in ("FAIL", "ERROR")
                        else "skipped"
                    )
                    ET.SubElement(case, kind, message=(outcome["reason"] or "")[:4096])
            ET.ElementTree(projected).write(
                runtime.reports / f"storm-{name}.junit.xml", encoding="utf-8"
            )
            if not junit_error:
                state["profiles"][name]["rawJunitSha256"] = common.digest(
                    raw / "junit.xml"
                )
            state["counts"] = counts(state)
            runtime.persist()
            serial = raw / "artifacts/install/serial.log"
            if serial.exists() or serial.is_symlink():
                try:
                    state["profiles"][name]["serial"] = project_serial(
                        serial, runtime.reports / f"storm-{name}-serial.log"
                    )
                except ReportRefused as refusal:
                    record = {
                        "path": f"tooling/storm-private/{name}/artifacts/install/serial.log",
                        **refusal.record,
                    }
                    state.setdefault("refusedFiles", []).append(record)
                    (runtime.reports / "storm-refusals.json").write_text(
                        json.dumps(state["refusedFiles"], indent=2)
                    )
                    state["profiles"][name]["serial"] = {"status": "REFUSED", **record}
                runtime.persist()
            else:
                state["profiles"][name]["serial"] = {
                    "kernelArgumentsStatus": "FAIL",
                    "reason": "Installer serial log missing",
                }
                runtime.persist()
            outcomes = state["profiles"][name]["cases"]
            if observation["command_observation"].get("group_cleanup") != "verified_gone":
                raise RuntimeError(
                    f"Storm process group not verified gone: {name}; stop, no successor"
                )
            failed = (
                junit_error is not None
                # monitor_failed observations carry no exit_code; that is a failure, not a crash.
            or observation["command_observation"].get("exit_code") != 0
                or outcomes["install-os"]["status"] != "PASS"
                or any(
                    case["status"] not in ("PASS", "SKIP") for case in outcomes.values()
                )
            )
            if failed and batch["stopOnFailure"]:
                raise RuntimeError(
                    f"Real Storm failure or incomplete scenario: {name}; stop, no successor"
                )
            if failed:
                state.setdefault("failedScenarios", []).append(name)
                runtime.persist()
            if (
                cohort["installer"] == "overlay"
                and state["profiles"][name]["serial"].get("kernelArgumentsStatus")
                != "PASS"
            ):
                raise RuntimeError("Installer console kernel arguments not verified")
        finally:
            cleanup(runtime)
    state["counts"] = counts(state)
    state["status"] = "PARTIAL" if state["counts"]["notRun"] else "PASS"
    runtime.persist()
    if batch["required"] and not state["profiles"][batch["required"]].get("attempted"):
        raise RuntimeError(
            f"No time remained to admit the required {batch['required']} scenario"
        )
    if batch["requireAll"]:
        skipped = [name for name in selected if not state["profiles"][name].get("attempted")]
        if skipped:
            raise RuntimeError(
                "Incomplete batch; scenarios not admitted: " + ", ".join(skipped)
            )
    if state.get("failedScenarios"):
        raise RuntimeError(
            "Batch completed with failing scenarios: "
            + ", ".join(state["failedScenarios"])
        )


# qemu:///system runs guests as libvirt-qemu, which needs search (not list)
# access down to Storm's booted.qcow2 inside the 0700 owned DATA tree. Only
# other-execute is added, on exactly this chain, and the recorded mode restored.
GUEST_SEARCH = stat.S_IXOTH


def grant_guest_search(runtime, directories, holder="vmGuest"):
    granted = runtime.result["storm"][holder].setdefault("searchGrant", [])
    known = {item["path"] for item in granted}
    for directory in directories:
        if str(directory) in known:
            continue
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"Refusing guest search grant on foreign path: {directory}")
        mode = stat.S_IMODE(info.st_mode)
        # Record before changing so cleanup can always restore it.
        granted.append({"path": str(directory), "mode": mode})
        runtime.persist()
        os.chmod(directory, mode | GUEST_SEARCH)


def isolate_siblings(runtime, root, keep, holder):
    """Drop other-user bits from every top-level DATA entry except the guest chain.

    o+x on the DATA root would otherwise expose known paths under default-mode
    siblings (work/, cohort/, ...); libvirt-qemu needs none of them.
    """
    guest = runtime.result["storm"][holder]
    isolated = guest.setdefault("isolatedSiblings", [])
    known = {item["path"] for item in isolated}
    for entry in sorted(root.iterdir()):
        if entry.name == keep or str(entry) in known:
            continue
        info = entry.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or not mode & 0o007:
            continue
        isolated.append({"path": str(entry), "mode": mode})
        runtime.persist()
        os.chmod(entry, mode & ~0o007)


def revoke_guest_search(runtime, holder="vmGuest"):
    guest = runtime.result["storm"][holder]
    for item in reversed(guest.get("searchGrant", [])):
        path = Path(item["path"])
        if not path.exists() and not path.is_symlink():
            continue
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"Guest search path changed identity: {path}")
        os.chmod(path, item["mode"])
        if stat.S_IMODE(path.lstat().st_mode) != item["mode"]:
            raise RuntimeError(f"Guest search grant not revoked: {path}")
    # Siblings only after the DATA root is back to 0700, so they are never
    # reachable with their original modes while the root is searchable.
    for item in reversed(guest.get("isolatedSiblings", [])):
        path = Path(item["path"])
        if path.exists() and not path.is_symlink():
            os.chmod(path, item["mode"])
    guest["isolatedSiblings"] = []
    guest["searchGrant"] = []
    runtime.persist()

VM_RELATIVE_INPUTS = (
    "bin/netlisten",
    ".pipelines/templates/stages/testing_common/scripts/trigger-rollback.sh",
)


def vm_cleanup(runtime, raw=None):
    """Remove only the run's VM, pools under owned DATA and the fixed serial log."""
    state = runtime.result["storm"]
    guest = state["vmGuest"]
    # The frozen source survives DATA deletion, so cleanup-only retries can load it.
    module = helpers(runtime.source, runtime.command)
    before = guest["before"]
    if guest.get("cleaned"):
        if module.functional.inventory() != before:
            raise RuntimeError("Guest inventory changed after verified VM cleanup")
        return
    # Storm's prepare-qcow2 runs the Image Customizer with docker run --rm, outside
    # the driver ledger; a killed run can leave it alive, so reap exactly the
    # containers that appeared during the run before touching ownership.
    present = set(runtime.command("vm-containers", ["docker", "ps", "-aq", "--no-trunc"]).split())
    foreign = sorted(present - set(guest.get("containersBefore", [])))
    guest["reapedContainers"] = foreign
    for container in foreign:
        runtime.command("vm-container-remove", ["docker", "rm", "-f", container], required=False)
    remaining = set(runtime.command("vm-containers", ["docker", "ps", "-aq", "--no-trunc"]).split())
    if remaining != set(guest.get("containersBefore", [])):
        raise RuntimeError("Storm-created containers remain after VM run")
    virsh = ["sudo", "-n", "virsh", "-c", "qemu:///system"]
    if VM_NAME in module.functional.inventory()["domain"]:
        runtime.command("vm-destroy", [*virsh, "destroy", VM_NAME], required=False)
        runtime.command("vm-undefine", [*virsh, "undefine", "--nvram", VM_NAME])
    owned = (runtime.root / "storm-private").resolve()
    current = module.functional.inventory()
    for pool in sorted(set(current["pool"]) - set(before["pool"])):
        xml = runtime.command("vm-pool-xml", [*virsh, "pool-dumpxml", pool])
        target = Path(ET.fromstring(xml).findtext("target/path") or "/")
        if owned not in target.resolve().parents:
            raise RuntimeError(f"Unowned libvirt pool appeared during VM run: {pool}")
        runtime.command("vm-pool-destroy", [*virsh, "pool-destroy", pool], required=False)
        runtime.command("vm-pool-undefine", [*virsh, "pool-undefine", pool])
    if set(module.functional.inventory()["network"]) != set(before["network"]):
        raise RuntimeError("Libvirt networks changed during VM run")
    if module.functional.inventory() != before:
        raise RuntimeError("Guest inventory differs after VM cleanup")
    if VM_SERIAL.is_symlink() or (VM_SERIAL.exists() and not VM_SERIAL.is_file()):
        raise RuntimeError("Fixed VM serial path is not a regular file")
    if VM_SERIAL.exists():
        if raw is not None:
            runtime.command("vm-serial-copy", ["sudo", "-n", "cp", "--", str(VM_SERIAL), str(raw / "vm-serial.log")])
        runtime.command("vm-serial-remove", ["sudo", "-n", "rm", "-f", "--", str(VM_SERIAL)])
    revoke_guest_search(runtime)
    # Storm runs under sudo as in the pipeline; return its outputs in the
    # run-owned tree to the job user so descriptor-bound DATA cleanup applies.
    if owned.exists():
        runtime.command(
            "vm-owner-restore",
            ["sudo", "-n", "chown", "-R", "-h", f"{os.getuid()}:{os.getgid()}", "--", str(owned)],
        )
    guest.update(cleaned=True, armed=False)
    runtime.persist()


def run_vm(runtime):
    batch_name = runtime.result.get("stormBatch", "VM")
    batch = BATCHES[batch_name]
    state = runtime.result["storm"] = {
        "status": "RUNNING",
        "batch": batch_name,
        "profiles": {},
        "scope": "QEMU rollback and servicing, amd64, pipeline-equivalent flags",
        "expectedScenarios": batch["expected"][0],
        "expectedCases": batch["expected"][1],
    }
    for kind, flavor, _ in batch["runs"]:
        state["profiles"][f"{kind}-{flavor}"] = {
            "scenario": kind,
            "flavor": flavor,
            "cases": {
                case: {"status": "NOT_RUN", "reason": "Not reached before admission stopped"}
                for case in VM_CASES[kind]
            },
        }
    state["counts"] = counts(state)
    runtime.persist()
    checkout = runtime.root / "work/candidate"
    build_tools(runtime, checkout)
    module = helpers(checkout, runtime.command)
    prepare_host(runtime)
    runtime.env["LIBVIRT_DEFAULT_URI"] = "qemu:///system"
    before = module.functional.inventory()
    if before["domain"] or set(before["pool"]) - {"default"} or "default" not in before["network"]:
        raise RuntimeError(f"VM host is not fresh: {before}")
    if VM_SERIAL.exists() or VM_SERIAL.is_symlink():
        raise RuntimeError("Fixed VM serial path already exists on a fresh host")
    state["vmGuest"] = {
        "before": before,
        "armed": False,
        "cleaned": True,
        "containersBefore": sorted(
            runtime.command("vm-containers", ["docker", "ps", "-aq", "--no-trunc"]).split()
        ),
    }
    runtime.persist()
    storm = checkout / "bin/storm-trident"
    key = Path(runtime.result["vmConfig"]["privateKey"])
    images = runtime.result["images"]
    failed = []
    for kind, flavor, budget in batch["runs"]:
        name = f"{kind}-{flavor}"
        profile = state["profiles"][name]
        sysext = kind == "rollback" and flavor == "uki"
        remaining = int(runtime.result["stormDeadline"] - time.monotonic()) - CLEANUP_SECONDS
        if remaining < budget + (SYSEXT_SECONDS if sysext else 0):
            for item in batch["runs"][[f"{k}-{f}" for k, f, _ in batch["runs"]].index(name):]:
                for case in state["profiles"][f"{item[0]}-{item[1]}"]["cases"].values():
                    case["reason"] = "Insufficient time within the approved 90-minute job"
            break
        raw = runtime.root / "storm-private" / name
        inputs = raw / "inputs"
        inputs.mkdir(mode=0o700, parents=True)
        (raw / "tmp").mkdir(mode=0o700)
        # Storm resolves these repo-relative paths from its CWD (the pipeline runs it
        # from the repo root): bin/netlisten for update servers and, for servicing,
        # the rollback trigger script it scp's to the guest (servicing/tests/update.go:455).
        for relative in VM_RELATIVE_INPUTS:
            target = raw / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(checkout / relative, target)
            if common.digest(target) != common.digest(checkout / relative):
                raise RuntimeError(f"Staged repo-relative VM input differs: {relative}")
        root_env = ["sudo", "-n", "env", f"TMPDIR={raw / 'tmp'}", "timeout", "-k", "60"]
        prefix = public_cohort.VM_FLAVORS[flavor][2]
        copies = [(prefix + ".qcow2", inputs / (prefix + ".qcow2"))]
        if kind == "rollback":
            copies.append((prefix + "_0.cosi", inputs / (prefix + ".cosi")))
        else:
            for index, side in ((0, "update-a"), (1, "update-b")):
                (inputs / side).mkdir(mode=0o700)
                copies.append((f"{prefix}_{index}.cosi", inputs / side / (prefix + ".cosi")))
        for stock, target in copies:
            shutil.copyfile(images[stock]["path"], target)
            if common.digest(target) != images[stock]["sha256"]:
                raise RuntimeError("VM input copy differs from stock cohort")
        profile["attempted"] = True
        for case in profile["cases"].values():
            case.update(status="UNKNOWN", reason="Command admitted; no verified JUnit yet")
        state["vmGuest"].update(armed=True, cleaned=False, run=name)
        state["counts"] = counts(state)
        runtime.persist()
        try:
            grant_guest_search(runtime, [runtime.root, runtime.root / "storm-private", raw, inputs])
            if sysext:
                runtime.command(
                    "vm-sysext",
                    [*root_env, str(SYSEXT_SECONDS), str(storm), "script", "build-extension-images",
                     "--build-sysexts", "--num-clones", "3"],
                    cwd=inputs,
                    timeout=SYSEXT_SECONDS + 120,
                )
            argv = [
                *root_env, str(budget),
                str(storm), "run", kind, "-j", str(raw / "junit.xml"), "--",
                *vm_flags(kind, flavor, runtime.mic),
                "--artifacts-dir", str(inputs),
                "--output-path", str(raw / "output"),
                "--platform", "qemu",
                "--ssh-private-key-path", str(key),
                "--ssh-public-key-path", str(key) + ".pub",
                "--force-cleanup",
            ]
            runtime.command("vm-scenario", argv, cwd=raw, required=False, timeout=budget + 180)
            record = next(reversed(runtime.result["commands"].values()))
            profile["command"] = {"exitCode": record.get("exitCode"), "timedOut": record.get("timedOut", False)}
            print(f"STORM_OBSERVER scenario={name} exit_code={record.get('exitCode')}", flush=True)
        finally:
            vm_cleanup(runtime, raw)
        junit_error = None
        try:
            apply_junit(raw / "junit.xml", profile)
        except (OSError, ET.ParseError, RuntimeError) as error:
            junit_error = f"{type(error).__name__}: {error}"[:512]
            profile["junitError"] = junit_error
        finally:
            echo_results({"profiles": {name: profile}})
        projected = ET.Element("testsuite", name=name)
        for case_name, outcome in profile["cases"].items():
            case = ET.SubElement(projected, "testcase", classname=name, name=case_name,
                                 status=outcome["status"], time=outcome.get("durationSeconds", "UNKNOWN"))
            if outcome["status"] != "PASS":
                ET.SubElement(case, "failure" if outcome["status"] in ("FAIL", "ERROR") else "skipped",
                              message=(outcome["reason"] or "")[:4096])
        ET.ElementTree(projected).write(runtime.reports / f"storm-{name}.junit.xml", encoding="utf-8")
        serial = raw / "vm-serial.log"
        if serial.exists():
            try:
                profile["serial"] = project_serial(serial, runtime.reports / f"storm-{name}-serial.log")
            except ReportRefused as refusal:
                profile["serial"] = {"status": "REFUSED", **refusal.record}
        if (
            junit_error
            or profile.get("command", {}).get("exitCode") != 0
            or any(c["status"] not in ("PASS", "SKIP") for c in profile["cases"].values())
        ):
            failed.append(name)
            state["failedScenarios"] = failed
        state["counts"] = counts(state)
        runtime.persist()
    state["status"] = "PARTIAL" if state["counts"]["notRun"] else "PASS"
    runtime.persist()
    skipped = [f"{k}-{f}" for k, f, _ in batch["runs"] if not state["profiles"][f"{k}-{f}"].get("attempted")]
    if skipped:
        raise RuntimeError("Incomplete batch; scenarios not admitted: " + ", ".join(skipped))
    if failed:
        raise RuntimeError("Batch completed with failing scenarios: " + ", ".join(failed))


def root_path_exists(runtime, path):
    """Root-only paths (libvirt NVRAM) are not visible to the job user."""
    runtime.command("azl-root-exists", ["sudo", "-n", "test", "-e", str(path), "-o", "-L", str(path)],
                    required=False)
    return next(reversed(runtime.result["commands"].values())).get("exitCode") == 0


def iso_cleanup(runtime):
    """Remove exactly the template-named VM, network and fixed /tmp files.

    Shared by the run, the outer cleanup and the cleanup-only retry, so evidence
    capture and projection happen here, before the originals are removed.
    """
    state = runtime.result["storm"]
    guest = state["isoGuest"]
    module = helpers(runtime.source, runtime.command)
    if guest.get("cleaned"):
        if module.functional.inventory() != guest["before"]:
            raise RuntimeError("Guest inventory changed after verified ISO cleanup")
        return
    virsh = ["sudo", "-n", "virsh", "-c", "qemu:///system"]
    current = module.functional.inventory()
    if AZL_VM in current["domain"]:
        runtime.command("azl-destroy", [*virsh, "destroy", AZL_VM], required=False)
        domain_state = runtime.command("azl-domstate", [*virsh, "domstate", AZL_VM]).strip()
        if domain_state != "shut off":
            raise RuntimeError(f"AZL ISO test VM is still {domain_state!r}; refusing teardown")
        runtime.command("azl-undefine", [*virsh, "undefine", "--nvram", AZL_VM])
    if AZL_NETWORK in current["network"]:
        runtime.command("azl-net-destroy", [*virsh, "net-destroy", AZL_NETWORK])
    for path in AZL_FIXED:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RuntimeError(f"Fixed AZL ISO path is not a regular file: {path}")
    # The domain is stopped, so the logs are final; copy them before any removal.
    raw = Path(guest["raw"])
    for source, name in ((AZL_SERIAL, "serial0.log"), (AZL_TEST_LOG, "test.log")):
        if source.exists():
            runtime.command("azl-log-copy", ["sudo", "-n", "cp", "--", str(source), str(raw / name)])
    runtime.command("azl-log-owner",
                    ["sudo", "-n", "chown", "-R", "-h", f"{os.getuid()}:{os.getgid()}", "--", str(raw)])
    project_iso(runtime, raw)
    for path in AZL_FIXED:
        if path.exists():
            runtime.command("azl-fixed-remove", ["sudo", "-n", "rm", "-f", "--", str(path)])
    if any(path.exists() or path.is_symlink() for path in AZL_FIXED) or root_path_exists(runtime, AZL_NVRAM):
        raise RuntimeError("AZL ISO fixed paths remain after cleanup")
    if module.functional.inventory() != guest["before"]:
        raise RuntimeError("Guest inventory differs after AZL ISO cleanup")
    guest.update(cleaned=True, armed=False)
    runtime.persist()


def project_iso(runtime, raw):
    """Scanned text logs and a JUnit projection of the single validation case."""
    state = runtime.result["storm"]
    name, profile = next(iter(state["profiles"].items()))
    case = profile["cases"][AZL_CASE]
    for kind in ("serial", "test"):
        source = raw / ("serial0.log" if kind == "serial" else "test.log")
        if source.exists():
            try:
                profile[kind + "Log"] = project_serial(source, runtime.reports / f"storm-{name}-{kind}.log")
            except ReportRefused as refusal:
                profile[kind + "Log"] = {"status": "REFUSED", **refusal.record}
    projected = ET.Element("testsuite", name=name)
    element = ET.SubElement(projected, "testcase", classname=name, name=AZL_CASE, status=case["status"],
                            time=case.get("durationSeconds", "UNKNOWN"))
    if case["status"] != "PASS":
        ET.SubElement(element, "failure", message=(case["reason"] or "")[:4096])
    ET.ElementTree(projected).write(runtime.reports / f"storm-{name}.junit.xml", encoding="utf-8")
    runtime.persist()


def run_iso(runtime):
    batch_name = runtime.result.get("stormBatch", "AZL-ISO")
    name, budget = BATCHES[batch_name]["scenarios"][0]
    case = {"status": "NOT_RUN", "reason": "Not reached before admission stopped"}
    profile = {"scenario": name, "cases": {AZL_CASE: case}}
    state = runtime.result["storm"] = {
        "status": "RUNNING",
        "batch": batch_name,
        "profiles": {name: profile},
        "scope": "AZL unattended installer ISO, amd64: azl-installer.yml build and isopatch, then "
                 "validate-azl-installer-iso.yml test once (the pipeline retries that step up to 3 times)",
        "expectedScenarios": 1,
        "expectedCases": 1,
    }

    def stage(text):
        case.update(status="UNKNOWN", reason=f"Stopped during: {text}")
        profile["stage"] = text
        state["counts"] = counts(state)
        runtime.persist()

    state["counts"] = counts(state)
    runtime.persist()
    if int(runtime.result["stormDeadline"] - time.monotonic()) - CLEANUP_SECONDS < budget:
        case["reason"] = "Insufficient time within the approved 90-minute job"
        raise RuntimeError("Insufficient time for the AZL ISO batch")
    checkout = runtime.root / "work/candidate"
    stage("candidate Go tools")
    build_tools(runtime, checkout)
    stage("liveinstaller")
    runtime.command("azl-liveinstaller", ["make", "bin/liveinstaller"], cwd=checkout)
    stage("stock azl-installer ISO build")
    output = runtime.root / "azl-installer"
    profile["build"] = public_cohort.build_azl_installer(
        runtime, checkout, output,
        Path(runtime.result["images"]["trident-testimage_0.cosi"]["path"]),
        checkout / "bin/liveinstaller",
    )
    if runtime.command(
        "azl-tracked-status",
        ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=no"],
    ).strip():
        raise RuntimeError("Stock ISO build changed tracked candidate files")
    stage("isopatch unattended ISO")
    unattended = output / "azl-installer-unattended.iso"
    runtime.command(
        "azl-isopatch",
        [str(checkout / "bin/isopatch"), "--iso", profile["build"]["path"], "--output", str(unattended),
         "--patch", AZL_HOST_CONFIG + ":/installer/trident-config.yaml.tmpl"],
        cwd=checkout,
    )
    if not public_cohort.is_iso9660(unattended):
        raise RuntimeError("isopatch output is not an ISO9660 image")
    profile["unattendedIso"] = {"bytes": unattended.stat().st_size, "sha256": common.digest(unattended)}
    stage("VM host preparation")
    module = helpers(checkout, runtime.command)
    prepare_host(runtime)
    runtime.env["LIBVIRT_DEFAULT_URI"] = "qemu:///system"
    before = module.functional.inventory()
    if before["domain"] or set(before["pool"]) - {"default"} or AZL_NETWORK in before["network"]:
        raise RuntimeError(f"AZL ISO host is not fresh: {before}")
    if any(path.exists() or path.is_symlink() for path in AZL_FIXED) or root_path_exists(runtime, AZL_NVRAM):
        raise RuntimeError("AZL ISO fixed paths already exist on a fresh host")
    # I23: the template network's subnet must not collide with an existing route.
    if AZL_SUBNET in runtime.command("azl-host-addresses", ["ip", "-o", "-4", "addr", "show"]):
        raise RuntimeError("192.168.242.0/24 is already in use on this host")
    raw = runtime.root / "storm-private" / name
    raw.mkdir(mode=0o700, parents=True)
    state["isoGuest"] = {"before": before, "armed": True, "cleaned": False, "raw": str(raw)}
    runtime.persist()
    virsh = ["sudo", "-n", "virsh", "-c", "qemu:///system"]
    templates = checkout / AZL_TEMPLATES
    try:
        stage("validate-azl-installer-iso.yml test step")
        # One deadline for the whole step, as its timeoutInMinutes covers setup too.
        started = time.monotonic()
        deadline = started + AZL_TEST_SECONDS

        def remaining():
            return int(deadline - time.monotonic())

        for kind, argv in (
            ("azl-iso-copy", ["sudo", "-n", "cp", "--", str(unattended), str(AZL_ISO)]),
            ("azl-volume", ["sudo", "-n", "qemu-img", "create", "-f", "qcow2", str(AZL_VOLUME), "16G"]),
            ("azl-net-create", [*virsh, "net-create", str(templates / "azl-installer-net-template.xml")]),
            ("azl-define", [*virsh, "define", str(templates / "azl-installer-vm-template.xml")]),
        ):
            budget_left = remaining()
            if budget_left <= 0:
                break
            runtime.command(kind, argv, timeout=budget_left)
        code = 124
        budget_left = remaining()
        if budget_left > 0:
            runtime.command(
                "azl-test",
                ["sudo", "-n", "timeout", "-k", "30", str(budget_left), "python3",
                 str(templates / "test-azl-installer-iso.py")],
                required=False,
                timeout=AZL_TEST_SECONDS + 120,
            )
            record = next(reversed(runtime.result["commands"].values()))
            code = record.get("exitCode")
            profile["command"] = {"exitCode": code, "timedOut": record.get("timedOut", False)}
        seconds = round(time.monotonic() - started)
        profile.setdefault("command", {"exitCode": code})["seconds"] = seconds
        print(f"STORM_OBSERVER scenario={name} exit_code={code}", flush=True)
        if code == 0:
            case.update(status="PASS", reason=None, durationSeconds=str(seconds))
        else:
            reason = f"test-azl-installer-iso.py exit code {code}"
            if code == 124:
                reason += " (10-minute pipeline step timeout)"
            case.update(status="FAIL", reason=reason, durationSeconds=str(seconds))
        state["counts"] = counts(state)
        runtime.persist()
    finally:
        iso_cleanup(runtime)
    state["status"] = "PASS" if case["status"] == "PASS" else "FAIL"
    state["counts"] = counts(state)
    runtime.persist()
    if case["status"] != "PASS":
        raise RuntimeError("Batch completed with failing scenarios: " + name)

class ReportRefused(RuntimeError):
    def __init__(self, data, rules):
        super().__init__("Refusing binary or secret material in report")
        self.record = {
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "rules": rules,
        }


def read_report(source):
    if source.is_symlink() or source.resolve(strict=True) != source:
        raise RuntimeError("Refusing report symlink")
    metadata = source.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_TEXT:
        raise RuntimeError("Report is not bounded regular text")
    return source.read_bytes()


def secret_rules(data):
    rules = []
    if PRIVATE_KEY.search(data) or OTHER_PRIVATE_KEY.search(data):
        rules.append("key-signature")
    if SECRET.search(data):
        rules.append("secret-signature")
    return rules


def sanitized_text(data):
    transforms = []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")
        transforms.append("invalid-utf8-replaced-with-U+FFFD")
    text, removed = VT_ESCAPE.subn("", text)
    if removed:
        transforms.append("ansi-vt-sequences-removed")
    text, removed = C0_CONTROL.subn("", text)
    if removed:
        transforms.append("c0-controls-except-LF-TAB-removed")
    return text, transforms


def project_serial(source, destination):
    data = read_report(source)
    raw_redacted, raw_counts = redact_serial_lines(data)
    text, transforms = sanitized_text(raw_redacted)
    sanitized = text.encode("utf-8")
    redacted, sanitized_counts = redact_serial_lines(sanitized)
    receipt = {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "redactedBytes": len(redacted),
        "redactedSha256": hashlib.sha256(redacted).hexdigest(),
        "lineCounts": {"raw": raw_counts, "sanitized": sanitized_counts},
        "transforms": transforms + ["serial-whole-line-neighbors-and-pem-redaction"],
    }
    rules = secret_rules(redacted)
    if rules:
        destination.with_suffix(".redaction.json").write_text(json.dumps(receipt))
        raise ReportRefused(data, rules)
    text = redacted.decode("utf-8")
    required = ("console=ttyS0", *public_cohort.INSTALLER_CONSOLE_ARGS)
    command_lines = re.findall(r"\b(?:Kernel )?[Cc]ommand line:\s*([^\r\n]+)", text)
    verified = any(set(required) <= set(line.split()) for line in command_lines)
    receipt.update(
        {
            "kernelArgumentsStatus": "PASS" if verified else "FAIL",
            "requiredKernelArguments": list(required),
            "commandLinesFound": len(command_lines),
            **write_projection(redacted, destination),
        }
    )
    destination.with_suffix(".redaction.json").write_text(json.dumps(receipt))
    return receipt


def redact_serial_lines(data):
    lines = data.split(b"\n")
    offsets = [0]
    for line in lines[:-1]:
        offsets.append(offsets[-1] + len(line) + 1)
    matched, redacted = {}, {}

    def mark(first, last, rule):
        matched.setdefault(rule, set()).update(range(first, last + 1))
        for index in range(
            max(0, first - SERIAL_REDACTION_NEIGHBORS),
            min(len(lines), last + SERIAL_REDACTION_NEIGHBORS + 1),
        ):
            redacted.setdefault(index, set()).add(rule)

    for rule, pattern in (
        ("key-signature", PRIVATE_KEY),
        ("key-signature", OTHER_PRIVATE_KEY),
        ("secret-signature", SECRET),
    ):
        for match in pattern.finditer(data):
            mark(
                bisect.bisect_right(offsets, match.start()) - 1,
                bisect.bisect_right(offsets, match.end() - 1) - 1,
                rule,
            )
    stack, first = [], None
    for match in PEM_BOUNDARY.finditer(data):
        index = bisect.bisect_right(offsets, match.start()) - 1
        boundary, label = match.groups()
        if boundary == b"BEGIN":
            if not stack:
                first = index
            stack.append(label)
        elif stack and label == stack[-1]:
            stack.pop()
            if not stack:
                mark(first, index, "pem-block")
    if stack:
        mark(first, len(lines) - 1, "pem-block")
    output = b"\n".join(
        (
            f"[REDACTED line {index + 1}: {','.join(sorted(redacted[index]))}]".encode()
            if index in redacted
            else line
        )
        for index, line in enumerate(lines)
    )
    return output, {
        "matchedLineCounts": {rule: len(indices) for rule, indices in matched.items()},
        "redactedLineCounts": dict(
            Counter(rule for rules in redacted.values() for rule in rules)
        ),
        "redactedLines": len(redacted),
    }


def write_projection(data, destination, structured=False):
    projected = data
    if not structured and len(data) > MAX_PROJECTED_TEXT:
        half = MAX_PROJECTED_TEXT // 2
        projected = (
            data[:half] + b"\n[bounded projection; middle omitted]\n" + data[-half:]
        )
    destination.write_bytes(projected.decode("utf-8", errors="replace").encode("utf-8"))
    return {
        "publishedBytes": destination.stat().st_size,
        "publishedSha256": common.digest(destination),
    }


def project_file(source, destination):
    data = read_report(source)
    rules = []
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        rules.append("binary")
    if b"\0" in data and "binary" not in rules:
        rules.append("binary")
    rules.extend(secret_rules(data))
    rules = list(
        dict.fromkeys(rules + secret_rules(sanitized_text(data)[0].encode("utf-8")))
    )
    if rules:
        raise ReportRefused(data, rules)
    return {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        **write_projection(
            data, destination, structured=source.suffix in (".json", ".jsonl", ".xml")
        ),
    }


def project_sanitized_stream(source, destination, refusal):
    if source.suffix not in (".stdout", ".stderr"):
        raise RuntimeError("Sanitization is restricted to refused stdout/stderr")
    data = read_report(source)
    if (
        len(data) != refusal["bytes"]
        or hashlib.sha256(data).hexdigest() != refusal["sha256"]
    ):
        raise RuntimeError("Refused stream changed before sanitization")
    text, transforms = sanitized_text(data)
    sanitized = text.encode("utf-8")
    rules = secret_rules(sanitized)
    if rules:
        raise ReportRefused(data, list(dict.fromkeys(refusal["rules"] + rules)))
    if len(sanitized) > MAX_PROJECTED_TEXT:
        transforms.append("bounded-middle-projection")
    return {
        **refusal,
        "transforms": transforms,
        "sanitizedBytes": len(sanitized),
        "sanitizedSha256": hashlib.sha256(sanitized).hexdigest(),
        **write_projection(sanitized, destination),
    }


def echo_diagnostics(reports):
    records, emitted = [], 0
    for path in sorted(reports.iterdir()):
        if not re.fullmatch(r"[a-z0-9-]+guest-scenario\.(stdout|stderr)", path.name):
            continue
        data = read_report(path)
        text, transforms = sanitized_text(data)
        rules = secret_rules(text.encode("utf-8"))
        record = {
            "path": path.name,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "transforms": transforms,
            "rules": rules,
            "status": "REFUSED" if rules else "SCANNED",
            "matchedLines": None if rules else 0,
            "emittedLines": 0,
            "lineCap": MAX_DIAGNOSTIC_LINES,
            "lineCharacterCap": MAX_DIAGNOSTIC_LINE_CHARS,
        }
        records.append(record)
        if rules:
            continue
        for line in text.split("\n"):
            if not DIAGNOSTIC_LINE.search(line):
                continue
            record["matchedLines"] += 1
            if emitted >= MAX_DIAGNOSTIC_LINES:
                continue
            clipped = line[:MAX_DIAGNOSTIC_LINE_CHARS]
            if len(line) > len(clipped):
                clipped += " [line truncated]"
            print(f"STORM_DIAGNOSTIC source={path.name} {clipped}", flush=True)
            emitted += 1
            record["emittedLines"] += 1
    return records


def publish(reports, docker_reports):
    if reports.is_symlink() or reports.resolve() != reports:
        raise RuntimeError("Reports root is not canonical")
    reports.mkdir(mode=0o700, exist_ok=True)
    diagnostics = echo_diagnostics(reports)
    output = reports / "publishing"
    output.mkdir(mode=0o700)
    manifest, refused, generated = {}, [], []
    critical = False
    for prefix, root in (("cohort", reports), ("docker", docker_reports)):
        if root.is_symlink():
            raise RuntimeError("Reports root is not canonical")
        if not root.exists():
            manifest[prefix + "-missing"] = {"status": "MISSING", "publishedBytes": 0}
            continue
        if root.is_symlink() or root.resolve(strict=True) != root:
            raise RuntimeError("Reports root is not canonical")
        for path in sorted(root.iterdir()):
            if path.suffix not in (
                ".json",
                ".jsonl",
                ".log",
                ".stdout",
                ".stderr",
                ".mountinfo",
                ".xml",
            ):
                continue
            if len(manifest) + len(refused) >= 1024:
                raise RuntimeError("Public report projection exceeded its total bound")
            name = prefix + "-" + path.name
            try:
                manifest[name] = project_file(path, output / name)
            except ReportRefused as refusal:
                record = {"path": f"{prefix}/{path.name}", **refusal.record}
                refused.append(record)
                if path.suffix == ".xml" or path.name == "summary.json":
                    critical = True
                    break
                if path.suffix not in (".stdout", ".stderr"):
                    continue
                name += ".sanitized.txt"
                try:
                    manifest[name] = project_sanitized_stream(
                        path, output / name, refusal.record
                    )
                except ReportRefused as sanitized_refusal:
                    record.update(sanitized_refusal.record)
                    continue
            generated.append(output / name)
            if prefix == "cohort" and path.name == "storm-refusals.json":
                records = json.loads((output / name).read_text())
                if not isinstance(records, list) or any(
                    not isinstance(record, dict)
                    or set(record) != {"path", "bytes", "sha256", "rules"}
                    or not isinstance(record["path"], str)
                    or not record["path"].startswith("tooling/storm-private/")
                    or ".." in Path(record["path"]).parts
                    or not isinstance(record["bytes"], int)
                    or not 0 <= record["bytes"] <= MAX_TEXT
                    or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
                    or not record["rules"]
                    or any(
                        rule not in ("binary", "key-signature", "secret-signature")
                        for rule in record["rules"]
                    )
                    for record in records
                ):
                    raise RuntimeError("Invalid serial refusal receipt")
                refused.extend(records)
            if (
                len(manifest) + len(refused) > 1024
                or sum(item["publishedBytes"] for item in manifest.values())
                > MAX_PUBLIC_TOTAL
            ):
                raise RuntimeError("Public report projection exceeded its total bound")
        if critical:
            break
    result = {
        "status": "FAIL" if refused else "PASS",
        "refused": len(refused),
        "files": refused,
        "critical": critical,
        "diagnostics": diagnostics,
    }
    if critical:
        for path in generated:
            path.unlink()
    else:
        for name in list(manifest):
            if name.startswith("cohort-") and name.endswith("-serial.redaction.json"):
                serial_name = name.removesuffix(".redaction.json") + ".log"
                if serial_name not in manifest:
                    continue
                receipt = json.loads((output / name).read_text())
                projected = manifest[serial_name]
                if any(
                    receipt[key] != projected[key]
                    for key in ("publishedBytes", "publishedSha256")
                ):
                    raise RuntimeError(
                        "Serial redaction receipt differs from publication"
                    )
                projected["serialProjection"] = receipt
        (output / "publication-manifest.json").write_text(
            json.dumps(manifest, indent=2)
        )
    (output / "refusal-manifest.json").write_text(json.dumps(result, indent=2))
    if sum(path.stat().st_size for path in output.iterdir()) > MAX_PUBLIC_TOTAL:
        raise RuntimeError("Public report projection exceeded its total bound")
    output.rename(reports / "published")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--docker-reports", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(
        1 if publish(args.reports, args.docker_reports)["status"] == "FAIL" else 0
    )
