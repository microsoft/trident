#!/usr/bin/env python3
"""Run the pipeline functional profile on one exclusive disposable 1ES host."""

import argparse
from collections import Counter
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
BASE = "mcr.microsoft.com/azurelinux/3.0/image/baremetal"
CUSTOMIZER = "mcr.microsoft.com/azurelinux/imagecustomizer"
BASELINE = 78
ACTIVE_COMMAND = None
ACTIVE_PROBE = None
PROBE_STOP_REQUESTED = False


def command(*args, capture=False, capture_errors=False):
    global ACTIVE_COMMAND
    print("+", *map(str, args), flush=True)
    process = subprocess.Popen(
        list(map(str, args)),
        text=True,
        start_new_session=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture_errors else None,
    )
    ACTIVE_COMMAND = process
    try:
        output, _ = process.communicate()
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args, output=output)
        return output
    finally:
        ACTIVE_COMMAND = None


def digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def archive_profiles(reports, label, previous=None):
    root = Path("target/coverage/profraw")
    profiles = {
        str(path.relative_to(root)): digest(path) for path in root.rglob("*.profraw")
    }
    selected = {
        name: sha
        for name, sha in profiles.items()
        if previous is None or previous.get(name) != sha
    }
    if not selected:
        raise RuntimeError(f"No {label} coverage inputs produced")
    with tarfile.open(reports / f"{label}-profraw.tar.gz", "w:gz") as archive:
        for name in selected:
            archive.add(root / name, arcname=name)
    (reports / f"{label}-profiles.json").write_text(json.dumps(selected, indent=2))
    return profiles


def binary_identities(path):
    artifacts = {}
    for line in path.read_text().splitlines():
        item = json.loads(line)
        if item.get("executable"):
            artifacts[item["executable"]] = digest(item["executable"])
    if not artifacts:
        raise RuntimeError("No candidate test binaries recorded")
    return artifacts


def inventory():
    return {
        kind: command(
            "virsh", "-c", "qemu:///system", verb, "--all", "--name", capture=True
        ).split()
        for kind, verb in (
            ("domain", "list"),
            ("network", "net-list"),
            ("pool", "pool-list"),
        )
    }


def pool_targets(namespace, storage_directory=None):
    if storage_directory is not None:
        root = Path(storage_directory)
        return {
            f"{namespace}-pool": str(root / namespace),
            f"{namespace}-nvram-pool": str(root / f"{namespace}-nvram"),
        }
    return {
        f"{namespace}-pool": f"/var/lib/libvirt/{namespace}",
        f"{namespace}-nvram-pool": f"/var/lib/{namespace}-nvram",
    }


def validate_storage_directory(path, reports, probe_mode=None):
    data = Path(os.environ["FUNCTIONAL_DATA_DIR"])
    if not re.fullmatch(r"/mnt/storage/trident-functional-[0-9]+-[0-9]+", str(data)):
        raise RuntimeError("Guest storage requires the run-owned data directory")
    expected_reports = data / "reports"
    if probe_mode:
        expected_reports /= probe_mode
    if path != data / "guest-storage" or reports != expected_reports:
        raise RuntimeError("Guest storage and reports must belong to this run")
    if path.resolve(strict=True) != path:
        raise RuntimeError("Guest storage must not contain symlinks")
    if not path.is_dir() or path.stat().st_uid != os.geteuid():
        raise RuntimeError("Guest storage must be an owned existing directory")
    if (
        path.stat().st_dev != data.stat().st_dev
        or path.stat().st_dev == Path("/").stat().st_dev
    ):
        raise RuntimeError("Guest storage must be on the runner data disk")
    return path


def check_resources(namespace, resources, initial=False):
    expected = {
        "domain": {f"{namespace}-vm-0"},
        "network": {f"{namespace}-network"},
        "pool": set(pool_targets(namespace)),
    }
    for kind, names in resources.items():
        selected = {name for name in names if name.startswith(namespace + "-")}
        if initial and selected or selected - expected[kind]:
            raise RuntimeError(f"Unowned {kind} collision: {selected}")
        if initial and any(namespace.startswith(name + "-") for name in names):
            raise RuntimeError(f"Namespace prefixes existing {kind}: {names}")
    return expected


def select_network(routes, networks):
    occupied = [
        ipaddress.ip_network(route["dst"], strict=False)
        for route in routes
        if route.get("dst") not in (None, "default")
    ]
    for xml in networks:
        for ip in ET.fromstring(xml).findall("ip"):
            if ":" not in ip.get("address", ":"):
                occupied.append(
                    ipaddress.ip_network(
                        f"{ip.attrib['address']}/{ip.get('prefix') or ip.attrib['netmask']}",
                        strict=False,
                    )
                )
    for candidate in ipaddress.ip_network("192.168.0.0/16").subnets(new_prefix=24):
        if not any(candidate.overlaps(item) for item in occupied):
            return str(candidate)
    raise RuntimeError("No unused private /24 network")


def collected_cases(output):
    cases = []
    for line in output.splitlines():
        parts = line.strip().split("::")
        if len(parts) < 2 or not parts[0].endswith((".py", ".json")):
            continue
        parts[0] = (
            parts[0]
            .removeprefix("tests/functional_tests/")
            .removesuffix(".py")
            .replace("/", ".")
        )
        cases.append((".".join(parts[:-1]), parts[-1]))
    if not cases:
        raise RuntimeError("No functional cases collected")
    return cases


def junit(path, manifest=None, collected=None):
    cases = list(ET.parse(path).getroot().iter("testcase"))
    counts = {
        "cases": len(cases),
        "failed": sum(
            case.find("failure") is not None or case.find("error") is not None
            for case in cases
        ),
        "skipped": sum(case.find("skipped") is not None for case in cases),
    }
    if not cases or counts["failed"] or counts["skipped"]:
        raise RuntimeError(f"Missing/failing functional results: {counts}")
    if manifest is not None:

        def rust_cases(modules, prefix="ft.json"):
            for name, module in modules.items():
                classname = f"{prefix}.{name}"
                for test in module.get("test_cases", {}):
                    yield classname, test
                yield from rust_cases(module.get("submodules", {}), classname)

        expected = Counter(rust_cases(manifest))
        actual = Counter(
            (case.get("classname"), case.get("name"))
            for case in cases
            if case.get("classname", "").startswith("ft.json.")
        )
        counts["rust"] = sum(actual.values())
        counts["custom"] = sum(
            case.get("classname", "").startswith("custom.") for case in cases
        )
        if not expected or actual != expected:
            raise RuntimeError(
                f"Functional Rust cases differ: missing {expected - actual}, unexpected {actual - expected}"
            )
    if collected is not None:
        actual = Counter((case.get("classname"), case.get("name")) for case in cases)
        expected = Counter(collected)
        if actual != expected:
            raise RuntimeError(
                f"Collected functional cases differ: missing {expected - actual}, unexpected {actual - expected}"
            )
    return counts


class FunctionalRun:
    def __init__(
        self, reports, namespace, before=None, armed=False, storage_directory=None
    ):
        self.reports = reports
        self.namespace = namespace
        self.before = inventory() if before is None else before
        self.armed = armed
        self.storage_directory = storage_directory

    def prepare(self):
        if inventory() != self.before:
            raise RuntimeError("Host resource inventory changed before VM creation")
        check_resources(self.namespace, self.before, initial=True)
        # A fresh host must have no guests or user storage pools to protect.
        if self.before["domain"] or set(self.before["pool"]) - {"default"}:
            raise RuntimeError(f"Runner is not fresh: {self.before}")
        for target in pool_targets(self.namespace, self.storage_directory).values():
            path = Path(target)
            if path.exists() or path.is_symlink():
                raise RuntimeError(f"Existing namespace storage path: {path}")
        self.armed = True

    def cleanup(self):
        if not self.armed:
            return {"status": "not armed"}
        current = inventory()
        expected = check_resources(self.namespace, current)
        if any(
            set(current[kind]) - expected[kind] != set(self.before[kind])
            for kind in current
        ):
            raise RuntimeError(f"Unowned inventory changed: {current}")
        for name, target in pool_targets(
            self.namespace, self.storage_directory
        ).items():
            if name in current["pool"]:
                xml = command("virsh", "pool-dumpxml", name, capture=True)
                (self.reports / f"{name}.xml").write_text(xml)
                pool = ET.fromstring(xml)
                if (
                    pool.get("type") != "dir"
                    or pool.findtext("name") != name
                    or pool.findtext("target/path") != target
                ):
                    raise RuntimeError(f"Unowned pool definition: {name}")
        # Legacy cleanup requires active pools; custom cleanup handles partial pools.
        if self.storage_directory is None:
            for name in pool_targets(self.namespace):
                if name in current["pool"]:
                    (
                        command("virsh", "pool-start", name)
                        if name
                        not in command(
                            "virsh", "pool-list", "--name", capture=True
                        ).split()
                        else None
                    )
        storage_args = (
            ["--storage-directory", self.storage_directory]
            if self.storage_directory is not None
            else []
        )
        command(
            ROOT / "bin/virtdeploy",
            "clean",
            "--namespace",
            self.namespace,
            *storage_args,
        )
        after = inventory()
        if after != self.before:
            raise RuntimeError(
                f"Resource inventory changed after cleanup: {after}, expected {self.before}"
            )
        for target in pool_targets(self.namespace, self.storage_directory).values():
            path = Path(target)
            if path.is_symlink():
                raise RuntimeError(f"Unexpected storage symlink after cleanup: {path}")
            if path.exists():
                if self.storage_directory is not None:
                    raise RuntimeError(
                        f"Native custom cleanup left storage directory: {path}"
                    )
                command("sudo", "rmdir", "--", path)
        return {
            "status": "passed",
            "before": self.before,
            "selected": current,
            "after": after,
        }

    def vm_identity(self, label):
        name = f"{self.namespace}-vm-0"
        xml = command("virsh", "dumpxml", name, capture=True)
        (self.reports / f"vm-{label}.xml").write_text(xml)
        return {"name": name, "uuid": ET.fromstring(xml).findtext("uuid")}


def prepare_image_inputs(reports):
    base_digest = command("oras", "resolve", BASE + ":latest", capture=True).strip()
    if not base_digest.startswith("sha256:"):
        raise RuntimeError(f"Invalid MCR digest: {base_digest}")
    Path("artifacts").mkdir(exist_ok=True)
    inputs = Path("artifacts/base-input")
    inputs.mkdir()
    command(
        "oras",
        "pull",
        BASE + "@" + base_digest,
        "--output",
        inputs,
        "--platform",
        "linux/amd64",
    )
    files = list(inputs.glob("*.vhdx"))
    if len(files) != 1:
        raise RuntimeError(f"Expected one public base image, found {files}")
    files[0].rename("artifacts/baremetal.vhdx")
    command("docker", "pull", CUSTOMIZER + ":latest")
    customizer = json.loads(
        command(
            "docker",
            "image",
            "inspect",
            CUSTOMIZER + ":latest",
            "--format",
            "{{json .RepoDigests}}",
            capture=True,
        )
    )[0]
    record = {
        "base": BASE + "@" + base_digest,
        "baseSha256": digest("artifacts/baremetal.vhdx"),
        "customizer": customizer,
    }
    (reports / "image-inputs.json").write_text(json.dumps(record, indent=2))
    return record


def build_image(reports):
    record = prepare_image_inputs(reports)
    record["recipe"] = digest("tests/images/trident-functest/base/baseimg.yaml")
    customizer = record["customizer"]
    (reports / "image-inputs.json").write_text(json.dumps(record, indent=2))
    command(
        "make", "artifacts/trident-functest.qcow2", f"MIC_CONTAINER_IMAGE={customizer}"
    )
    record["outputSha256"] = digest("artifacts/trident-functest.qcow2")
    (reports / "image-inputs.json").write_text(json.dumps(record, indent=2))


def profile_args(run, result):
    reports = run.reports
    key = reports.parent / "functional-key"
    cache = reports.parent / "functional-cache"
    extra = f"--virtdeploy-namespace {run.namespace} --virtdeploy-network {result['network']} --ssh-key {key}.pub -o cache_dir={cache}"
    if run.storage_directory is not None:
        extra += f" --virtdeploy-storage-directory {run.storage_directory}"
    return [
        f"FUNCTIONAL_TEST_EXTRA_PARAMS={extra}",
        f"FUNCTIONAL_TEST_DIR={reports.parent / 'guest'}",
        f"BUILD_OUTPUT={reports / 'build-output.jsonl'}",
    ]


def network_plan(run):
    routes = json.loads(
        command("ip", "-j", "-4", "route", "show", "table", "all", capture=True)
    )
    networks = [
        command("virsh", "net-dumpxml", name, capture=True)
        for name in run.before["network"]
    ]
    network = select_network(routes, networks)
    return {"routes": routes, "libvirtNetworks": networks, "selected": network}


def first_pass(run, result):
    reports = run.reports
    command("make", "bin/virtdeploy")
    run.prepare()
    save_state(run, result)
    plan = network_plan(run)
    (reports / "network-recheck.json").write_text(json.dumps(plan, indent=2))
    if plan["selected"] != result["network"]:
        raise RuntimeError("Host network changed after the initial subnet checkpoint")
    key = reports.parent / "functional-key"
    command("ssh-keygen", "-t", "rsa", "-b", "2048", "-f", key, "-q", "-N", "")
    cache = reports.parent / "functional-cache"
    cache.mkdir()
    args = profile_args(run, result)
    command(
        "make", "build-functional-test-cc", "generate-functional-test-manifest", *args
    )
    manifest_path = Path("tests/functional_tests/ft.json")
    (reports / "functional-manifest.json").write_bytes(manifest_path.read_bytes())
    manifest = json.loads(manifest_path.read_text())
    collection = command(
        "python3",
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "tests/functional_tests",
        capture=True,
    )
    (reports / "collected-cases.txt").write_text(collection)
    collected = collected_cases(collection)
    command(
        "make",
        "functional-test-core",
        *args,
        f"FUNCTIONAL_TEST_JUNIT_XML={reports / 'first.xml'}",
    )
    result["first"] = junit(reports / "first.xml", manifest, collected)
    result["candidateBinariesFirst"] = binary_identities(reports / "build-output.jsonl")
    archive_profiles(reports, "functional")
    result["firstVM"] = run.vm_identity("first")
    if run.storage_directory is not None:
        result["storageSwitchRejection"] = reject_storage_switch(run, result)


def reject_storage_switch(run, result):
    alternate = run.storage_directory.with_name("rejected-storage-switch")
    alternate.mkdir()

    def pool_identity(name, target):
        pool = ET.fromstring(command("virsh", "pool-dumpxml", name, capture=True))
        directory = Path(target)
        if (
            pool.get("type") != "dir"
            or pool.findtext("name") != name
            or pool.findtext("target/path") != target
            or not pool.findtext("uuid")
            or directory.is_symlink()
            or directory.resolve(strict=True) != directory
            or not directory.is_dir()
        ):
            raise RuntimeError(f"Missing or unexpected storage pool identity: {name}")
        entries = sorted(entry.name for entry in directory.iterdir())
        if not entries:
            raise RuntimeError(f"Missing storage entries in pool: {name}")
        return {
            "uuid": pool.findtext("uuid"),
            "target": target,
            "entries": entries,
        }

    def identities(label):
        return {
            "inventory": inventory(),
            "vm": run.vm_identity(label),
            "network": command(
                "virsh", "net-uuid", run.namespace + "-network", capture=True
            ).strip(),
            "pools": {
                name: pool_identity(name, target)
                for name, target in pool_targets(
                    run.namespace, run.storage_directory
                ).items()
            },
        }

    before = identities("before-storage-switch")
    try:
        command(
            ROOT / "bin/virtdeploy",
            "create-one",
            "--namespace",
            run.namespace,
            "--storage-directory",
            alternate,
            "--network",
            result["network"],
            "--os-disk",
            "artifacts/trident-functest.qcow2",
            "--netlaunch",
            run.reports / "rejected-netlaunch.yaml",
            capture=True,
            capture_errors=True,
        )
    except subprocess.CalledProcessError as error:
        if (
            error.returncode != 1
            or not isinstance(error.output, str)
            or "custom storage namespace is not unused or owned:" not in error.output
        ):
            raise
        rejection = error.output
    else:
        raise RuntimeError("Storage switch replaced an existing namespace")
    after = identities("after-storage-switch")
    if before != after or list(alternate.iterdir()):
        raise RuntimeError("Rejected storage switch changed existing resources")
    alternate.rmdir()
    evidence = {
        "status": "passed",
        "before": before,
        "after": after,
        "error": rejection,
    }
    (run.reports / "storage-switch-rejection.json").write_text(
        json.dumps(evidence, indent=2)
    )
    return evidence


def combined_coverage(run, result):
    reports = run.reports
    if run.vm_identity("before-coverage") != result["firstVM"]:
        raise RuntimeError("Functional VM changed before coverage")
    functional_profiles = json.loads((reports / "functional-profiles.json").read_text())
    command("make", "ut-coverage")
    archive_profiles(reports, "unit", functional_profiles)
    command("make", "coverage-report")
    (reports / "coverage").mkdir(exist_ok=True)
    for name in ("covdir", "cobertura.xml"):
        shutil.copyfile(Path("target/coverage") / name, reports / "coverage" / name)
    coverage = json.loads(Path("target/coverage/covdir").read_text())
    percent = coverage["coveragePercent"]
    result["coverage"] = {
        "percent": percent,
        "required": BASELINE,
        "covered": coverage["linesCovered"],
        "total": coverage["linesTotal"],
    }
    if (
        not isinstance(percent, (float, int))
        or not math.isfinite(percent)
        or percent < BASELINE
    ):
        raise RuntimeError(f"Combined coverage {percent!r} below {BASELINE}")


def rerun(run, result):
    reports = run.reports
    if run.vm_identity("before-rerun") != result["firstVM"]:
        raise RuntimeError("Functional VM changed before patch/rerun")
    manifest = json.loads((reports / "functional-manifest.json").read_text())
    collected = collected_cases((reports / "collected-cases.txt").read_text())
    command(
        "make",
        "patch-functional-test",
        *profile_args(run, result),
        f"FUNCTIONAL_TEST_JUNIT_XML={reports / 'rerun.xml'}",
    )
    result["rerun"] = junit(reports / "rerun.xml", manifest, collected)
    first_cases = [
        (case.get("classname"), case.get("name"))
        for case in ET.parse(reports / "first.xml").iter("testcase")
    ]
    rerun_cases = [
        (case.get("classname"), case.get("name"))
        for case in ET.parse(reports / "rerun.xml").iter("testcase")
    ]
    if sorted(first_cases) != sorted(rerun_cases):
        raise RuntimeError("Patch/rerun did not execute the full first-run case set")
    result["rerunVM"] = run.vm_identity("rerun")
    if result["rerunVM"] != result["firstVM"]:
        raise RuntimeError("Patch/rerun replaced the VM")
    (reports / "fixture-cache.json").write_text(
        json.dumps(
            {
                path.name: path.read_text()
                for path in (reports.parent / "functional-cache/v/cache").glob("vm_*")
            },
            indent=2,
        )
    )
    result["candidateBinariesRerun"] = binary_identities(reports / "build-output.jsonl")
    if result["candidateBinariesRerun"] != result["candidateBinariesFirst"]:
        raise RuntimeError(
            "Candidate test binaries changed between first pass and rerun"
        )
    (reports / "functional-manifest.json").write_bytes(
        Path("tests/functional_tests/ft.json").read_bytes()
    )


def probe(run, mode):
    run.prepare()
    routes = json.loads(
        command("ip", "-j", "-4", "route", "show", "table", "all", capture=True)
    )
    network = select_network(
        routes,
        [
            command("virsh", "net-dumpxml", name, capture=True)
            for name in run.before["network"]
        ],
    )
    storage_args = (
        ["--storage-directory", run.storage_directory]
        if run.storage_directory is not None
        else []
    )
    command(
        ROOT / "bin/virtdeploy",
        "create-one",
        "--namespace",
        run.namespace,
        *storage_args,
        "--network",
        network,
        "-d",
        "16,16",
        "--os-disk",
        "artifacts/trident-functest.qcow2",
        "--netlaunch",
        run.reports / "probe-netlaunch.yaml",
    )
    command("virsh", "start", f"{run.namespace}-vm-0")
    run.vm_identity("probe")
    (run.reports / "ready").touch()
    if mode == "failure":
        raise SystemExit(42)
    while True:
        time.sleep(1)


def request_probe_stop(process):
    global PROBE_STOP_REQUESTED
    if not PROBE_STOP_REQUESTED and process.poll() is None:
        PROBE_STOP_REQUESTED = True
        process.terminate()


def execute_probe(reports, mode, storage_directory=None, namespace=None):
    global ACTIVE_PROBE, PROBE_STOP_REQUESTED
    args = [sys.executable, __file__, "--reports", str(reports), "--probe", mode]
    if storage_directory is not None:
        args.extend(["--storage-directory", str(storage_directory)])
    if namespace is not None:
        args.extend(["--namespace", namespace])
    process = subprocess.Popen(args)
    ACTIVE_PROBE = process
    PROBE_STOP_REQUESTED = False
    try:
        if mode == "cancellation":
            deadline = time.monotonic() + 60
            while (
                not (reports / "ready").exists()
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.2)
            if not (reports / "ready").exists():
                raise RuntimeError("Cancellation probe never created its owned VM")
            request_probe_stop(process)
        status = process.wait(timeout=120)
        evidence = json.loads((reports / "summary.json").read_text())
        expected = 42 if mode == "failure" else 143
        if status != expected or evidence["cleanup"]["status"] != "passed":
            raise RuntimeError(f"{mode} cleanup probe failed: {evidence}")
        return evidence
    finally:
        try:
            if process.poll() is None:
                request_probe_stop(process)
                try:
                    process.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise RuntimeError("Probe did not stop; cleanup is unverified")
        finally:
            ACTIVE_PROBE = None
            PROBE_STOP_REQUESTED = False


def telemetry(reports, phase, label):
    record = {
        "time": time.time(),
        "phase": phase,
        "cpuCount": os.cpu_count(),
        "load": os.getloadavg(),
        "proc": {
            name: Path("/proc", name).read_text()
            for name in ("meminfo", "pressure/cpu", "pressure/memory", "pressure/io")
        },
        "disk": {},
        "routes": json.loads(
            command("ip", "-j", "-4", "route", "show", "table", "all", capture=True)
        ),
        "links": json.loads(command("ip", "-j", "link", "show", capture=True)),
    }
    for path in (
        ROOT,
        ROOT / "target",
        ROOT / "artifacts",
        Path("/mnt/storage"),
        reports,
    ):
        stat = os.statvfs(path)
        record["disk"][str(path)] = {
            "availableBytes": stat.f_bavail * stat.f_frsize,
            "totalBytes": stat.f_blocks * stat.f_frsize,
            "device": os.stat(path).st_dev,
            "resolvedPath": str(path.resolve()),
            "mount": json.loads(
                command("findmnt", "--json", "--target", path, capture=True)
            ),
        }
    record["processes"] = command(
        "bash",
        "-c",
        "ps -eo pid,comm,%cpu,%mem,rss --sort=-rss | head -n 16",
        capture=True,
    )
    (reports / f"telemetry-{phase}-{label}.json").write_text(
        json.dumps(record, indent=2)
    )
    print(json.dumps(record), flush=True)


def save_state(run, result):
    result["before"] = run.before
    result["armed"] = run.armed
    temporary = run.reports / "summary.tmp"
    temporary.write_text(json.dumps(result, indent=2) + "\n")
    temporary.replace(run.reports / "summary.json")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--probe", choices=("failure", "cancellation"))
    parser.add_argument("--storage-directory", type=Path)
    parser.add_argument("--namespace")
    parser.add_argument(
        "--phase",
        choices=("prepare", "image", "first", "coverage", "rerun", "cleanup", "probes"),
    )
    options = parser.parse_args()
    if options.namespace is not None and not options.probe:
        raise RuntimeError("Explicit namespaces are only allowed for cleanup probes")
    os.chdir(ROOT)
    os.environ["LIBVIRT_DEFAULT_URI"] = "qemu:///system"
    reports = options.reports.resolve()
    storage_directory = (
        validate_storage_directory(options.storage_directory, reports, options.probe)
        if options.storage_directory is not None
        else None
    )
    reports.mkdir(parents=True, exist_ok=True)
    state_path = reports / "summary.json"
    candidate = command("git", "rev-parse", "HEAD", capture=True).strip()
    result = (
        json.loads(state_path.read_text())
        if state_path.exists()
        else {
            "candidate": candidate,
            "storageDirectory": str(storage_directory) if storage_directory else None,
            "namespace": options.namespace or "trident-b2-" + uuid.uuid4().hex,
            "status": "pending",
            "completed": [],
            "sshHelpers": {
                "comparisonRevision": "63dc0a49612e4526e1d16ee787ac9f161dc56a05",
                "localSha256": {
                    name: digest(ROOT / "tests/functional_tests" / name)
                    for name in ("ssh_node.py", "node_interface.py")
                },
                "difference": "Upstream adds an unused encoding argument; no functional caller supplies it.",
            },
        }
    )
    if result["candidate"] != candidate:
        raise RuntimeError("Functional state belongs to another candidate")
    if options.namespace is not None and result["namespace"] != options.namespace:
        raise RuntimeError("Cleanup probe namespace changed")
    if result.get("storageDirectory") != (
        str(storage_directory) if storage_directory else None
    ):
        raise RuntimeError("Guest storage selection changed between phases")
    if storage_directory is not None and not re.fullmatch(
        r"trident-b2-[0-9a-f]{32}", result["namespace"]
    ):
        raise RuntimeError("Invalid namespace for run-owned guest storage")
    run = FunctionalRun(
        reports,
        result["namespace"],
        result.get("before"),
        result.get("armed", False),
        storage_directory,
    )
    code = 0
    cleaning = False
    pending_signal = None

    def interrupted(signum, _frame):
        nonlocal pending_signal
        if cleaning:
            pending_signal = signum
            return
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if ACTIVE_PROBE is not None and ACTIVE_PROBE.poll() is None:
            request_probe_stop(ACTIVE_PROBE)
        if ACTIVE_COMMAND is not None and ACTIVE_COMMAND.poll() is None:
            os.killpg(ACTIVE_COMMAND.pid, signal.SIGTERM)
            try:
                ACTIVE_COMMAND.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(ACTIVE_COMMAND.pid, signal.SIGKILL)
                ACTIVE_COMMAND.wait()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        try:
            if options.probe:
                probe(run, options.probe)
            else:
                phases = [
                    "prepare",
                    "image",
                    "first",
                    "coverage",
                    "rerun",
                    "cleanup",
                    "probes",
                ]
                if options.phase not in phases:
                    raise RuntimeError("A functional phase is required")
                if (
                    options.phase != "cleanup"
                    and result["completed"] != phases[: phases.index(options.phase)]
                ):
                    raise RuntimeError("Functional phases must execute once in order")
                telemetry(reports, options.phase, "before")
                if options.phase == "prepare":
                    run.prepare()
                    run.armed = False
                    plan = network_plan(run)
                    result["network"] = plan["selected"]
                    (reports / "network-selection.json").write_text(
                        json.dumps(plan, indent=2)
                    )
                elif options.phase == "image":
                    build_image(reports)
                elif options.phase == "first":
                    first_pass(run, result)
                elif options.phase == "coverage":
                    combined_coverage(run, result)
                elif options.phase == "rerun":
                    rerun(run, result)
                elif options.phase == "cleanup":
                    pass
                elif options.phase == "probes":
                    result["probes"] = {}
                    for mode in ("failure", "cancellation"):
                        result["probes"][mode] = execute_probe(
                            reports / mode,
                            mode,
                            run.storage_directory,
                            (
                                run.namespace
                                if run.storage_directory is not None
                                else None
                            ),
                        )
                if options.phase != "cleanup":
                    telemetry(reports, options.phase, "after")
        finally:
            initiating_error = sys.exc_info()[1]
            cleaning = True
            try:
                if (
                    options.probe
                    or options.phase == "cleanup"
                    or initiating_error is not None
                ):
                    if run.armed or "cleanup" not in result:
                        result["cleanup"] = run.cleanup()
                    run.armed = False
            except Exception as error:
                result["cleanup"] = {"status": "failed", "error": str(error)}
                print(f"Cleanup failed: {error}", file=sys.stderr)
                if initiating_error is None:
                    raise
            finally:
                cleaning = False
            if pending_signal is not None and initiating_error is None:
                raise SystemExit(128 + pending_signal)
        if not options.probe:
            if options.phase == "cleanup":
                telemetry(reports, options.phase, "after")
            if options.phase not in result["completed"]:
                result["completed"].append(options.phase)
        if options.probe or options.phase == "probes":
            if result["cleanup"]["status"] != "passed":
                raise RuntimeError("Functional resources were not exercised")
            result["status"] = "passed"
    except (Exception, SystemExit) as error:
        code = (
            error.code
            if isinstance(error, SystemExit)
            else getattr(error, "returncode", 1)
        )
        if "error" not in result:
            result["error"] = str(error)
        else:
            result.setdefault("subsequentErrors", []).append(str(error))
        result["status"] = "failed"
        print(f"Functional execution failed: {error}", file=sys.stderr)
    finally:
        result["exitCode"] = result.get("exitCode", 0) or code
        save_state(run, result)
    return code


if __name__ == "__main__":
    sys.exit(main())
