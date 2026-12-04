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
import signal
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


def command(*args, capture=False):
    global ACTIVE_COMMAND
    print("+", *map(str, args), flush=True)
    process = subprocess.Popen(
        list(map(str, args)),
        text=True,
        start_new_session=True,
        stdout=subprocess.PIPE if capture else None,
    )
    ACTIVE_COMMAND = process
    try:
        output, _ = process.communicate()
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args)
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


def pool_targets(namespace):
    return {
        f"{namespace}-pool": f"/var/lib/libvirt/{namespace}",
        f"{namespace}-nvram-pool": f"/var/lib/{namespace}-nvram",
    }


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
    def __init__(self, reports, namespace):
        self.reports = reports
        self.namespace = namespace
        self.before = inventory()
        self.armed = False

    def prepare(self):
        check_resources(self.namespace, self.before, initial=True)
        # A fresh host must have no guests or user storage pools to protect.
        if self.before["domain"] or set(self.before["pool"]) - {"default"}:
            raise RuntimeError(f"Runner is not fresh: {self.before}")
        for target in pool_targets(self.namespace).values():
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
        for name, target in pool_targets(self.namespace).items():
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
        # Upstream cleanup lists volumes only on active pools.
        for name in pool_targets(self.namespace):
            if name in current["pool"]:
                (
                    command("virsh", "pool-start", name)
                    if name
                    not in command("virsh", "pool-list", "--name", capture=True).split()
                    else None
                )
        command(ROOT / "bin/virtdeploy", "clean", "--namespace", self.namespace)
        after = inventory()
        if after != self.before:
            raise RuntimeError(
                f"Resource inventory changed after cleanup: {after}, expected {self.before}"
            )
        for target in pool_targets(self.namespace).values():
            path = Path(target)
            if path.is_symlink():
                raise RuntimeError(f"Unexpected storage symlink after cleanup: {path}")
            if path.exists():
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


def build_image(reports):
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
        "recipe": digest("tests/images/trident-functest/base/baseimg.yaml"),
    }
    (reports / "image-inputs.json").write_text(json.dumps(record, indent=2))
    command(
        "make", "artifacts/trident-functest.qcow2", f"MIC_CONTAINER_IMAGE={customizer}"
    )
    record["outputSha256"] = digest("artifacts/trident-functest.qcow2")
    (reports / "image-inputs.json").write_text(json.dumps(record, indent=2))


def execute_profile(run, result):
    reports = run.reports
    build_image(reports)
    command("make", "bin/virtdeploy")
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
    key = reports.parent / "functional-key"
    command("ssh-keygen", "-t", "rsa", "-b", "2048", "-f", key, "-q", "-N", "")
    cache = reports.parent / "functional-cache"
    cache.mkdir()
    extra = f"--virtdeploy-namespace {run.namespace} --virtdeploy-network {network} --ssh-key {key}.pub -o cache_dir={cache}"
    args = [
        f"FUNCTIONAL_TEST_EXTRA_PARAMS={extra}",
        f"FUNCTIONAL_TEST_DIR={reports.parent / 'guest'}",
        f"BUILD_OUTPUT={reports / 'build-output.jsonl'}",
    ]
    result["network"] = network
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
    functional_profiles = archive_profiles(reports, "functional")
    first = run.vm_identity("first")
    result["firstVM"] = first
    command("make", "ut-coverage")
    archive_profiles(reports, "unit", functional_profiles)
    command("make", "coverage-report")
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
    command(
        "make",
        "patch-functional-test",
        *args,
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
    if result["rerunVM"] != first:
        raise RuntimeError("Patch/rerun replaced the VM")
    (reports / "fixture-cache.json").write_text(
        json.dumps(
            {path.name: path.read_text() for path in (cache / "v/cache").glob("vm_*")},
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
    command(
        ROOT / "bin/virtdeploy",
        "create-one",
        "--namespace",
        run.namespace,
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


def execute_probe(reports, mode):
    global ACTIVE_PROBE, PROBE_STOP_REQUESTED
    process = subprocess.Popen(
        [sys.executable, __file__, "--reports", str(reports), "--probe", mode]
    )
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--probe", choices=("failure", "cancellation"))
    options = parser.parse_args()
    os.chdir(ROOT)
    os.environ["LIBVIRT_DEFAULT_URI"] = "qemu:///system"
    reports = options.reports.resolve()
    reports.mkdir(parents=True, exist_ok=True)
    namespace = "trident-b2-" + uuid.uuid4().hex
    result = {
        "candidate": command("git", "rev-parse", "HEAD", capture=True).strip(),
        "namespace": namespace,
        "status": "failed",
        "sshHelpers": {
            "comparisonRevision": "63dc0a49612e4526e1d16ee787ac9f161dc56a05",
            "localSha256": {
                name: digest(ROOT / "tests/functional_tests" / name)
                for name in ("ssh_node.py", "node_interface.py")
            },
            "difference": "Upstream adds an unused encoding argument; no functional caller supplies it.",
        },
    }
    run = FunctionalRun(reports, namespace)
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
                execute_profile(run, result)
        finally:
            initiating_error = sys.exc_info()[1]
            cleaning = True
            try:
                result["cleanup"] = run.cleanup()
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
            result["probes"] = {}
            for mode in ("failure", "cancellation"):
                result["probes"][mode] = execute_probe(reports / mode, mode)
        result["status"] = (
            "passed" if result["cleanup"]["status"] == "passed" else "failed"
        )
        if result["status"] != "passed":
            raise RuntimeError("Functional resources were not exercised")
    except (Exception, SystemExit) as error:
        code = (
            error.code
            if isinstance(error, SystemExit)
            else getattr(error, "returncode", 1)
        )
        result["error"] = str(error)
        print(f"Functional execution failed: {error}", file=sys.stderr)
    finally:
        result["exitCode"] = code
        (reports / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
