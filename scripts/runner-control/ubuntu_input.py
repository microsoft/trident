"""Explicitly admitted, input-only Ubuntu COSI preparation."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid

import coverage_replay as replay
import host_devices as devices
import public_cohort
import public_storm
import source_only as common

# Dated directory: releases/24.04/release/ rotates and broke the pin (I25).
BASE_URL = "https://cloud-images.ubuntu.com/releases/server/24.04/release-20261017/"
IMAGE_NAME = "ubuntu-24.04-server-cloudimg-amd64.img"
IMAGE_BYTES = 621284352
IMAGE_SHA256 = "04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94"
MIC = "mcr.microsoft.com/azurelinux/imagecustomizer@sha256:7837afd05c03eb09f430be62104354f53f2d193097b16889c9b72633c7f6f09e"
MIC_AMD64_ID = "sha256:ce08d73c9a68fde0f212496b09fe1a07bb8b9bf3134fdc363981ac9c87fafecc"
QEMU_SHA256 = "f20ecd1772fbda0a1f0614494249e9230f3c4e397f82d0eef62dc2ff7dc12576"
QEMU_KINDS = (
    "qemu-version",
    "qemu-help",
    "qemu-hash",
    "qemu-source-info",
    "qemu-convert",
    "qemu-output-info",
)
SIGNER = "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81"
OUTPUT = "ubuntu-direct-streaming-testimage-2404-amd64.cosi"
LABEL = "com.microsoft.trident.owned-ubuntu-input"
MAX_OUTPUT = 4 * 1024**3
MIN_DOCKER_FREE = 8 * 1024**3
MIN_STOCK_DOCKER_FREE = 32 * 1024**3
INPUTS = Path(__file__).parent / "inputs" / "ubuntu-2404"


def qemu_arguments(kind, ledger):
    if kind not in QEMU_KINDS or not re.fullmatch(
        r"[1-9][0-9]*:[0-9]+", ledger["qemuUser"]
    ):
        raise RuntimeError("QEMU requires an explicit kind and actual nonroot user")
    argv = [
        "docker",
        "create",
        "--network",
        "none",
        "--ipc",
        "private",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        ledger["qemuUser"],
        "--entrypoint",
        "/usr/bin/sha256sum" if kind == "qemu-hash" else "/usr/bin/qemu-img",
        "--label",
        f"{LABEL}={ledger['owner']}",
    ]
    for path, target, writable in qemu_mounts(kind, ledger):
        argv += [
            "--mount",
            f"type=bind,source={path},target={target},bind-propagation=rprivate"
            + ("" if writable else ",readonly"),
        ]
    commands = {
        "qemu-version": ["--version"],
        "qemu-help": ["--help"],
        "qemu-hash": ["/usr/bin/qemu-img"],
        "qemu-source-info": ["info", "--output=json", "/input/image.qcow2"],
        "qemu-convert": [
            "convert",
            "-O",
            "vhdx",
            "/input/image.qcow2",
            "/output/ubuntu_2404_amd64.vhdx",
        ],
        "qemu-output-info": ["info", "--output=json", "/input/image.vhdx"],
    }
    return argv + [MIC] + commands[kind]


def qemu_mounts(kind, ledger):
    if kind == "qemu-source-info":
        return [(ledger["qemuInput"], "/input/image.qcow2", False)]
    if kind == "qemu-convert":
        if Path(ledger["qemuInput"]).is_relative_to(Path(ledger["qemuOutput"])):
            raise RuntimeError("Read-only QEMU input overlaps writable output mount")
        return [
            (ledger["qemuInput"], "/input/image.qcow2", False),
            (ledger["qemuOutput"], "/output", True),
        ]
    if kind == "qemu-output-info":
        return [(ledger["vhdx"], "/input/image.vhdx", False)]
    return []


def owned_mount_identity(path, root, directory):
    if (
        path.resolve(strict=True) != path
        or not path.is_relative_to(root)
        or path == root
    ):
        raise RuntimeError("QEMU mount must be an exact canonical owned child")
    root_metadata = root.lstat()
    current = path
    while True:
        metadata = current.lstat()
        if (
            metadata.st_uid != os.getuid()
            or metadata.st_dev != root_metadata.st_dev
            or stat.S_ISLNK(metadata.st_mode)
            or (current != path and not stat.S_ISDIR(metadata.st_mode))
        ):
            raise RuntimeError("QEMU mount ownership, device or parent differs")
        if current == root:
            break
        current = current.parent
    metadata = path.lstat()
    if not (
        stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)
    ):
        raise RuntimeError("QEMU mount type differs")
    if not directory and metadata.st_nlink != 1:
        raise RuntimeError("QEMU input has another hard link")
    return list(common.cleanup_identity(metadata))


def save(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        stream.write(json.dumps(value, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
        temporary = Path(stream.name)
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def conversion_arguments(vhdx, owner):
    return [
        "docker",
        "create",
        "--network",
        "none",
        "--privileged",
        "--label",
        f"{LABEL}={owner}",
        "--mount",
        f"type=bind,source={vhdx},target=/inputs/ubuntu_2404_amd64.vhdx,readonly,bind-propagation=rprivate",
        "--mount",
        "type=bind,source=/dev,target=/dev,bind-propagation=rprivate",
        MIC,
        "convert",
        "--log-level",
        "debug",
        "--build-dir",
        "/tmp",
        "--image-file",
        "/inputs/ubuntu_2404_amd64.vhdx",
        "--output-image-format",
        "baremetal-image",
        "--output-image-file",
        f"/tmp/{OUTPUT}",
    ]


def validate_container(value, ledger, container):
    kind = ledger["kinds"][container]
    qemu = kind in QEMU_KINDS
    if not re.fullmatch("[0-9a-f]{64}", container) or value["Id"] != container:
        raise RuntimeError("Container ID is not the exact created identity")
    if value["Config"]["Labels"].get(LABEL) != ledger["owner"]:
        raise RuntimeError("Container owner label differs")
    if (
        value["Config"]["Image"] != MIC
        or value["Image"] != ledger["imageId"]
        or value["Image"] != MIC_AMD64_ID
    ):
        raise RuntimeError("Container image identity differs")
    if value["HostConfig"]["NetworkMode"] != "none":
        raise RuntimeError("Unexpected container network scope")
    if value["Config"]["Cmd"] != ledger["commands"][container]:
        raise RuntimeError("Container command differs")
    if kind not in ("help", "convert") + QEMU_KINDS:
        raise RuntimeError("Unknown owned container kind")
    if value["Config"]["User"] != (
        ledger["qemuUser"] if qemu else ledger["imageUser"]
    ) or value["Config"]["Entrypoint"] != (
        ["/usr/bin/sha256sum" if kind == "qemu-hash" else "/usr/bin/qemu-img"]
        if qemu
        else ledger["entrypoint"]
    ):
        raise RuntimeError("Container user or entrypoint differs from the pinned image")
    if value["HostConfig"]["ReadonlyRootfs"] != (kind != "convert"):
        raise RuntimeError("Unexpected container root filesystem write scope")
    if (
        value["HostConfig"].get("PidMode")
        or value["HostConfig"].get("IpcMode") != "private"
    ):
        raise RuntimeError("Unexpected host process or IPC namespace")
    mounts = sorted(
        (item["Source"], item["Destination"], item["RW"], item["Propagation"])
        for item in value["Mounts"]
    )
    expected = []
    if kind == "convert":
        expected = sorted(
            [
                (ledger["vhdx"], "/inputs/ubuntu_2404_amd64.vhdx", False, "rprivate"),
                ("/dev", "/dev", True, "rprivate"),
            ]
        )
    elif qemu:
        expected = sorted(
            (path, target, writable, "rprivate")
            for path, target, writable in qemu_mounts(kind, ledger)
        )
        host = value["HostConfig"]
        if (
            host.get("CapDrop") != ["ALL"]
            or host.get("CapAdd")
            or host.get("SecurityOpt") != ["no-new-privileges"]
            or host.get("Devices")
            or host.get("DeviceRequests")
        ):
            raise RuntimeError("Unexpected QEMU capability, security or device scope")
    if mounts != expected or value["HostConfig"]["Privileged"] != (kind == "convert"):
        raise RuntimeError("Unexpected container mount or privilege scope")


def copy_cosi(stream, destination):
    copy_regular(stream, destination, OUTPUT, MAX_OUTPUT)


def copy_regular(stream, destination, expected_name, maximum):
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        member = archive.next()
        if (
            member is None
            or member.name != expected_name
            or not member.isfile()
            or member.sparse
        ):
            raise RuntimeError("Docker copy did not return the exact regular COSI")
        if not 0 < member.size <= maximum:
            raise RuntimeError("COSI exceeds bounded copy size")
        with archive.extractfile(member) as source, destination.open("xb") as target:
            shutil.copyfileobj(source, target, 1024**2)
            target.flush()
            os.fsync(target.fileno())
        if archive.next() is not None or destination.stat().st_size != member.size:
            raise RuntimeError("Unexpected additional copy members or incomplete COSI")


def download_image(path):
    started = time.monotonic()
    request = urllib.request.Request(
        BASE_URL + IMAGE_NAME, headers={"Accept-Encoding": "identity"}
    )
    total = 0
    with urllib.request.urlopen(request, timeout=120) as response, path.open(
        "xb"
    ) as output:
        if response.status != 200:
            raise RuntimeError(f"Image download HTTP {response.status}")
        if int(response.headers.get("Content-Length", IMAGE_BYTES)) != IMAGE_BYTES:
            raise RuntimeError(
                "Public image cohort changed; do not update the pin implicitly"
            )
        metadata = {
            key: response.headers.get(key)
            for key in ("Last-Modified", "ETag", "Content-Length")
        }
        while chunk := response.read(1024**2):
            total += len(chunk)
            if total > IMAGE_BYTES or time.monotonic() - started > 600:
                raise RuntimeError("Image download exceeds byte or time bound")
            output.write(chunk)
    digest = common.digest(path)
    if total != IMAGE_BYTES or digest != IMAGE_SHA256:
        raise RuntimeError(
            "Public image bytes or SHA256 differ from signed pinned cohort"
        )
    return {
        "bytes": total,
        "sha256": digest,
        "headers": metadata,
        "seconds": time.monotonic() - started,
    }


def cosi_metadata(path):
    with tarfile.open(path, "r:*") as archive:
        for member in archive:
            if (
                not (member.isfile() or member.isdir())
                or member.sparse
                or Path(member.name).is_absolute()
                or ".." in Path(member.name).parts
            ):
                raise RuntimeError(
                    "COSI contains an unexpected nonregular or escaping member"
                )
        metadata = archive.getmember("metadata.json")
        if not metadata.isfile() or not 0 < metadata.size <= 1024**2:
            raise RuntimeError("COSI metadata exceeds its read bound")
        with archive.extractfile(metadata) as stream:
            value = json.load(stream)
        if not isinstance(value, dict) or not value:
            raise RuntimeError("COSI metadata is not a nonempty object")
        return value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--execute-reviewed-image-preparation", action="store_true")
    parser.add_argument(
        "--disposable-1es",
        action="store_true",
        help="Record exact added kernel pseudo-filesystems on the approved disposable pool",
    )
    parser.add_argument("--cleanup-only", action="store_true")
    parser.add_argument("--build-stock-cohort", action="store_true")
    parser.add_argument("--run-stock-storm", action="store_true")
    parser.add_argument(
        "--storm-batch",
        choices=sorted(public_storm.BATCHES),
        default=public_storm.DEFAULT_BATCH,
    )
    args = parser.parse_args()
    if args.storm_batch != public_storm.DEFAULT_BATCH and not args.run_stock_storm:
        raise RuntimeError("A Storm batch selection requires --run-stock-storm")
    if args.run_stock_storm and (
        not args.build_stock_cohort or not args.disposable_1es
    ):
        raise RuntimeError(
            "Stock Storm requires the disposable public-cohort lifecycle"
        )
    if not args.execute_reviewed_image_preparation:
        raise SystemExit(
            "Image admission is not authorized by importing or reviewing this runner"
        )
    source = args.source.resolve(strict=True)
    reports = args.reports.absolute()
    run_id, attempt, control = (
        os.environ[key] for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA")
    )
    if not all(
        re.fullmatch("[0-9]+", value) for value in (run_id, attempt)
    ) or not re.fullmatch("[0-9a-f]{40}", control):
        raise RuntimeError("Run, attempt or control identity is not canonical")
    if (
        reports.name
        != (
            f"trident-public-cohort-{run_id}-{attempt}"
            if args.build_stock_cohort
            else f"trident-ubuntu-input-{run_id}-{attempt}"
        )
        or reports.parent != Path(os.environ["RUNNER_TEMP"]).resolve()
    ):
        raise RuntimeError(
            "Reports must be the exact job-specific sibling of owned DATA"
        )
    if reports.is_symlink() or reports.resolve() != reports:
        raise RuntimeError("Reports directory must be canonical, not a symlink")
    if not args.cleanup_only:
        reports.mkdir(mode=0o700, exist_ok=False)
    before = replay.state(source)
    if before["candidate"] != common.CANDIDATE or before["source"]:
        raise RuntimeError("Candidate identity or clean source invariant differs")
    result = {
        "candidate": common.CANDIDATE,
        "control": control,
        "run": run_id,
        "attempt": attempt,
        "scope": (
            "Stock public MCR cohort and bounded regular-host Storm; no ADO or policy derivation"
            if args.run_stock_storm
            else (
                "Stock public MCR installer and two regular COSIs only; no ADO, policy derivation or guests"
                if args.build_stock_cohort
                else "Public Makefile Ubuntu input preparation only, NOT official ADO20260309 cohort or runtime"
            )
        ),
        "before": before,
        "status": "BLOCKED",
        "phase": "prerequisites",
        "disposable1es": args.disposable_1es,
        "stockCohort": args.build_stock_cohort,
        "stockStorm": args.run_stock_storm,
        "stormBatch": args.storm_batch,
        "cohort": public_storm.BATCHES[args.storm_batch]["cohort"],
        "stormDeadline": time.monotonic() + public_storm.JOB_WORK_SECONDS,
        "cachePolicy": "Public pinned Docker image cache retained; no prune or image removal",
    }
    summary = reports / "summary.json"
    ledger_path = reports / "containers.json"
    root = common.tooling_root()
    ledger = {
        "owner": f"{run_id}-{attempt}-{uuid.uuid4().hex}",
        "ids": [],
        "commands": {},
        "kinds": {},
    }
    env = {
        key: os.environ[key]
        for key in (
            "PATH",
            "RUNNER_TEMP",
            "GITHUB_RUN_ID",
            "GITHUB_RUN_ATTEMPT",
            "GITHUB_SHA",
        )
    }
    env.update(LANG="C", LC_ALL="C")
    phase = "alwaysCleanup" if args.cleanup_only else "cleanup"
    if args.cleanup_only:
        result = json.loads(summary.read_text())
        ledger = json.loads(ledger_path.read_text())
        if (
            result["run"],
            result["attempt"],
            result["control"],
            result["candidate"],
        ) != (run_id, attempt, control, common.CANDIDATE):
            raise RuntimeError("Cleanup identity differs")
        before = result["before"]
        if result.get("stockCohort", False) != args.build_stock_cohort:
            raise RuntimeError("Cleanup image-preparation mode differs")
        if result.get("stockStorm", False) != args.run_stock_storm:
            raise RuntimeError("Cleanup guest mode differs")
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "DOCKER_CONFIG": str(root / "docker-config"),
            "TMPDIR": str(root / "tmp"),
            "LC_ALL": "C",
            "LANG": "C",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
        }

    def persist():
        save(summary, result)
        save(ledger_path, ledger)

    def command(name, argv, cwd=None, required=True, timeout=1200):
        name = f"{phase}-{len(result.get('commands', {}))}-{name}"
        stdout, stderr = reports / f"{name}.stdout", reports / f"{name}.stderr"
        record = {
            "command": argv,
            "cwd": str(cwd or reports),
            "started": datetime.now(timezone.utc).isoformat(),
        }
        with stdout.open("w") as out, stderr.open("w") as error:
            try:
                process = subprocess.run(
                    argv,
                    cwd=cwd or reports,
                    env=env,
                    stdout=out,
                    stderr=error,
                    timeout=timeout,
                )
                record.update(
                    {
                        "exitCode": process.returncode,
                        "status": "PASS" if process.returncode == 0 else "FAIL",
                    }
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                record.update(
                    {
                        "status": "FAIL",
                        "error": repr(error),
                        "timedOut": isinstance(error, subprocess.TimeoutExpired),
                    }
                )
        record.update(
            {
                "completed": datetime.now(timezone.utc).isoformat(),
                "stdout": str(stdout),
                "stderr": str(stderr),
                "stdoutSha256": common.digest(stdout),
                "stderrSha256": common.digest(stderr),
            }
        )
        result.setdefault("commands", {})[name] = record
        persist()
        if required and record["status"] != "PASS":
            raise RuntimeError(f"{name} {record['status']}")
        return Path(record["stdout"]).read_text()

    def blocked(reason):
        result["status"], result["reason"] = "BLOCKED", reason
        persist()
        raise SystemExit(2)

    def inspect(container):
        value = json.loads(
            command(
                f"inspect-{len(result.get('commands', {}))}",
                ["docker", "inspect", container],
            )
        )[0]
        kind = ledger["kinds"][container]
        if kind.startswith("public-"):
            public_cohort.validate_container(value, ledger, container, LABEL)
        else:
            validate_container(value, ledger, container)
        if kind in QEMU_KINDS or kind.startswith("public-"):
            if (
                mount_identities(ledger["kinds"][container])
                != ledger["mountIdentities"][container]
            ):
                raise RuntimeError("Owned QEMU mount identity changed")
        return value

    def mount_identities(kind):
        if kind.startswith("public-"):
            return public_cohort.mount_identities(kind, ledger, root)
        return {
            path: owned_mount_identity(Path(path), root, writable)
            for path, target, writable in qemu_mounts(kind, ledger)
        }

    def host_devices(name):
        loops = json.loads(
            command(
                f"{name}-loops",
                [
                    "losetup",
                    "--json",
                    "--list",
                    "--output",
                    "NAME,BACK-FILE,RO,AUTOCLEAR",
                ],
            )
        )
        mounts = command(
            f"{name}-mounts",
            ["cat", "/proc/self/mountinfo"],
        )
        return {
            "loops": loops["loopdevices"] or [],
            "mounts": devices.mountinfo(mounts),
        }

    def verify_devices(name, snapshot):
        comparison = devices.compare(
            result["beforeDevices"],
            snapshot,
            disposable_1es=result.get("disposable1es", False),
            qemu_setup=(
                public_storm.qemu_setup(cohort_runtime())
                if args.run_stock_storm
                else None
            ),
        )
        result[name] = comparison
        persist()
        if comparison["status"] != "PASS":
            raise RuntimeError(
                "Host loop/mount state changed; retain exact containers and DATA, "
                "never detach ambiguous devices"
            )

    def create(kind, argv):
        # The unique label is durable before create, covering an interrupted ID receipt.
        identities = (
            mount_identities(kind)
            if kind in QEMU_KINDS or kind.startswith("public-")
            else {}
        )
        ledger["pending"] = {"kind": kind, "argv": argv, "mountIdentities": identities}
        persist()
        container = command(f"create-{kind}", argv).strip()
        if not re.fullmatch("[0-9a-f]{64}", container) or container in ledger["ids"]:
            raise RuntimeError("Docker create did not return one full container ID")
        ledger["ids"].append(container)
        image = (
            ledger["publicExpected"][kind]["image"]
            if kind.startswith("public-")
            else MIC
        )
        ledger["commands"][container] = argv[argv.index(image) + 1 :]
        ledger["kinds"][container] = kind
        ledger.setdefault("mountIdentities", {})[container] = identities
        ledger.pop("pending")
        persist()
        inspect(container)
        return container

    def qemu(kind):
        container = create(kind, qemu_arguments(kind, ledger))
        output = command(f"{kind}-start", ["docker", "start", "-a", container])
        value = inspect(container)
        if value["State"]["Running"] or value["State"]["ExitCode"] != 0:
            raise RuntimeError(f"{kind} did not exit successfully")
        return output

    def probe(name, argv, parse=lambda text: text):
        prerequisites = result.setdefault("nativePrerequisites", {})
        try:
            if shutil.which(argv[0]) is None:
                raise RuntimeError(f"Existing executable absent:{argv[0]}")
            text = command(name, argv, required=False)
            record = list(result["commands"].values())[-1]
            if record["status"] != "PASS":
                raise RuntimeError(
                    f"{name} could not execute: {record.get('error', record.get('exitCode'))}"
                )
            value = parse(text)
            prerequisites[name] = {"status": "PASS"}
            return value
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            RuntimeError,
        ) as error:
            prerequisites[name] = {"status": "BLOCKED", "error": repr(error)}
        finally:
            persist()

    def cohort_runtime():
        return public_cohort.Runtime(
            root,
            source,
            reports,
            result,
            ledger,
            env,
            command,
            create,
            inspect,
            persist,
            host_devices,
            verify_devices,
            copy_regular,
            cosi_metadata,
            MIC,
            LABEL,
        )

    persist()
    try:
        if args.cleanup_only:
            return
        required = ("bash", "cat", "docker", "gpg", "losetup", "findmnt", "sudo")
        if args.build_stock_cohort:
            required += ("git", "make", "python3")
        missing = [name for name in required if shutil.which(name) is None]
        result["nativeToolPaths"] = {name: shutil.which(name) for name in required}
        result["missingNativeTools"] = missing
        result["hostArchitecture"] = os.uname().machine
        result["hostUidGid"] = [os.getuid(), os.getgid()]
        ledger["qemuUser"] = f"{os.getuid()}:{os.getgid()}"
        result["toolSha256"] = {
            name: common.digest(Path(shutil.which(name)))
            for name in required
            if shutil.which(name) is not None
        }
        result["recipeFiles"] = {
            name: common.digest(source / name)
            for name in (
                "Makefile",
                "tests/images/testimages.py",
                "tests/images/builder/convert.py",
            )
        }
        result["wrapperDifferences"] = (
            [
                "Trusted privileged MIC, exact readonly config/base and original /dev scope; no host-root bind",
                "Stock recipe contents, private nonroot candidate build and internal container scratch/output",
            ]
            if args.build_stock_cohort
            else [
                "Same convert operation and /tmp build-dir; no customization/RPM/policy setup",
                "No host-root bind; exact readonly VHDX input bind and original privileged /dev access",
                "Output and scratch in disposable Docker writable layer, bounded copy into owned reports",
                "Supported public source preparation, not official ADO20260309 image cohort",
            ]
        )
        private = reports / "native-preflight"
        private.mkdir(mode=0o700)
        env.update(
            HOME=str(private),
            TMPDIR=str(private),
            DOCKER_HOST="unix:///var/run/docker.sock",
            DOCKER_CONFIG=str(private / "docker-config"),
        )
        for tool in required:
            probe(f"{tool}-version", [tool, "--version"])
        probe(
            "docker-version-server",
            ["docker", "version", "--format", "{{json .}}"],
            json.loads,
        )
        context = probe("docker-context", ["docker", "context", "inspect"], json.loads)
        info = probe(
            "docker-info", ["docker", "info", "--format", "{{json .}}"], json.loads
        )
        loops = probe(
            "native-loops",
            ["losetup", "--json", "--list", "--output", "NAME,BACK-FILE,RO,AUTOCLEAR"],
            json.loads,
        )
        mounts = probe(
            "native-mounts",
            ["cat", "/proc/self/mountinfo"],
            devices.mountinfo,
        )
        problems = [f"missing executable:{name}" for name in missing]
        problems += [
            name
            for name, value in result["nativePrerequisites"].items()
            if value["status"] != "PASS"
        ]
        if result["hostArchitecture"] != "x86_64" or os.getuid() == 0:
            problems.append("Native Linux x86_64/nonzero job UID contract differs")
        try:
            if (
                context[0]["Endpoints"]["docker"]["Host"]
                != "unix:///var/run/docker.sock"
            ):
                problems.append("Docker endpoint is not existing local Unix socket")
            if info["OSType"] != "linux" or info["Architecture"] not in (
                "x86_64",
                "amd64",
            ):
                problems.append("Docker daemon is not Linux amd64")
            if any(
                "rootless" in option or "userns" in option
                for option in info.get("SecurityOptions", [])
            ):
                problems.append(
                    "Docker UID mapping is not the reviewed host-UID contract"
                )
            capacity_path = Path(info["DockerRootDir"])
            if args.build_stock_cohort:
                expected = (
                    common.DATA_DISK
                    / f"trident-docker-data-{run_id}-{attempt}"
                    / "data"
                )
                if capacity_path != expected:
                    problems.append(
                        "Stock DockerRootDir is not the exact job-owned DATA path"
                    )
                # The root-only transaction verified the backing device; do not
                # grant the job access to Docker's private image filesystem.
                capacity_path = common.DATA_DISK
            result["dockerCapacityPath"] = str(capacity_path)
            result["dockerFreeBytes"] = shutil.disk_usage(capacity_path).free
            result["dockerRequiredFreeBytes"] = (
                MIN_STOCK_DOCKER_FREE if args.build_stock_cohort else MIN_DOCKER_FREE
            )
            if result["dockerFreeBytes"] < result["dockerRequiredFreeBytes"]:
                problems.append(
                    f"Docker filesystem has {result['dockerFreeBytes']}B free; "
                    f"requires {result['dockerRequiredFreeBytes']}B "
                    f"({result['dockerRequiredFreeBytes'] // 1024**3}GiB)"
                )
        except (OSError, TypeError, KeyError, IndexError) as error:
            problems.append(
                f"Existing Docker metadata/filesystem unavailable:{error!r}"
            )
        result["nativePrerequisiteProblems"] = problems
        if problems:
            blocked(
                f"All read-only native probes retained; required prerequisites blocked:{problems}"
            )
        result["beforeDevices"] = {
            "loops": loops["loopdevices"] or [],
            "mounts": mounts,
        }
        if not common.allocate_tooling(
            reports, env, result.setdefault("allocation", {"setup": {}})
        ):
            blocked(
                "Qualified owned DATA allocation blocked; native inventory retained"
            )
        env = common.isolated_environment(root, env)
        env.update(
            DOCKER_HOST="unix:///var/run/docker.sock",
            DOCKER_CONFIG=str(root / "docker-config"),
        )
        if args.build_stock_cohort:
            command(
                "public-mic-pull", ["docker", "pull", "--platform", "linux/amd64", MIC]
            )
            value = json.loads(
                command("public-mic-identity", ["docker", "image", "inspect", MIC])
            )[0]
            if (
                MIC not in value["RepoDigests"]
                or value["Id"] != MIC_AMD64_ID
                or value["Architecture"] != "amd64"
                or value["Os"] != "linux"
                or value["Config"].get("Volumes")
            ):
                raise RuntimeError("Pinned public MIC identity or platform differs")
            ledger.update(
                imageId=value["Id"],
                imageUser=value["Config"]["User"],
                entrypoint=value["Config"]["Entrypoint"],
            )
            persist()
            sampler = public_storm.start_host_sampler()
            try:
                public_cohort.build(cohort_runtime())
                if args.run_stock_storm:
                    result["phase"] = "stock-storm"
                    public_storm.run(cohort_runtime())
            finally:
                sampler.stop()
            result["status"] = "PARTIAL" if args.run_stock_storm else "PASS"
            return
        metadata = {
            "SHA256SUMS": "0449a33b78dddb301a3ce2b80398984bc3e1f7880e27b86a31e58bdcbd3d3816",
            "SHA256SUMS.gpg": "68aae716a548e466e58afddd8b767c54c791f40f1d20d1d12e27c471edb535e5",
            "key.asc": "927138de292fac4d861105a052cf56e9c5921987da385c844d88f34d19b39ab0",
        }
        for name, digest in metadata.items():
            path = INPUTS / name
            if path.is_symlink() or common.digest(path) != digest:
                raise RuntimeError(f"Frozen provenance metadata differs: {name}")
            shutil.copyfile(path, reports / name)
        keyring = root / "gnupg"
        keyring.mkdir(mode=0o700)
        base = [
            "gpg",
            "--no-options",
            "--no-autostart",
            "--homedir",
            str(keyring),
            "--batch",
        ]
        command("key-import", base + ["--import", str(INPUTS / "key.asc")])
        signature = command(
            "signed-sums",
            base
            + [
                "--status-fd",
                "1",
                "--verify",
                str(INPUTS / "SHA256SUMS.gpg"),
                str(INPUTS / "SHA256SUMS"),
            ],
        )
        if f"[GNUPG:] VALIDSIG {SIGNER} " not in signature:
            raise RuntimeError(
                "Checksum signature is not the Canonical-documented pinned signer"
            )
        sums = (INPUTS / "SHA256SUMS").read_text().splitlines()
        if f"{IMAGE_SHA256} *{IMAGE_NAME}" not in sums:
            raise RuntimeError("Signed image entry differs")
        vhdx = root / "work" / "ubuntu_2404_amd64.vhdx"
        ledger["vhdx"] = str(vhdx)
        ledger["qemuOutput"] = str(root / "work")
        result["phase"] = "container-tool"
        existing = command(
            "image-before",
            [
                "docker",
                "image",
                "ls",
                "--no-trunc",
                "--digests",
                "--format",
                "{{json .}}",
                MIC,
            ],
        )
        result["imagePreexisting"] = existing
        command("image-pull", ["docker", "pull", "--platform", "linux/amd64", MIC])
        image_info = json.loads(
            command("image-inspect", ["docker", "image", "inspect", MIC])
        )[0]
        if (
            MIC not in image_info["RepoDigests"]
            or image_info["Id"] != MIC_AMD64_ID
            or image_info["Architecture"] != "amd64"
            or image_info["Os"] != "linux"
        ):
            raise RuntimeError("Pinned public MIC identity or platform differs")
        ledger["imageId"] = image_info["Id"]
        ledger["imageUser"] = image_info["Config"]["User"]
        ledger["entrypoint"] = image_info["Config"]["Entrypoint"]
        if image_info["Config"].get("Volumes"):
            raise RuntimeError(
                "Pinned image declares unexpected anonymous host-backed volumes"
            )
        result["qemuProvenance"] = {
            "imageIndex": MIC,
            "amd64Manifest": "sha256:395e4c1391aa0ad8a238c8e145383f9ee5e518e115984711d83e4f72c989d234",
            "config": MIC_AMD64_ID,
            "package": "qemu-img-10.1.0-2.azl3.x86_64",
            "elfSha256": QEMU_SHA256,
            "elfBytes": 2408104,
            "rpmDatabaseSha256": "7b1579d71b9bb64d9ffe18de344fcd72b8e2c10847a0754ce2ccc09b2316bfd8",
            "evidence": "Exact registry layers and final RPM file digest verified read-only; runtime probes below",
        }
        version = qemu("qemu-version")
        qemu_help = qemu("qemu-help")
        binary_hash = qemu("qemu-hash")
        if not re.match(r"^qemu-img version 10\.1\.0(?:\s|\()", version):
            raise RuntimeError("Pinned QEMU version differs")
        if not {"qcow2", "vhdx"}.issubset(qemu_help.split()):
            raise RuntimeError("Pinned QEMU lacks required formats")
        if binary_hash.split() != [QEMU_SHA256, "/usr/bin/qemu-img"]:
            raise RuntimeError("Pinned QEMU executable bytes differ inside container")
        result["qemuProvenance"]["actualVersion"] = version
        result["qemuProvenance"]["actualBinarySha256"] = binary_hash.split()[0]
        helper = create(
            "help",
            [
                "docker",
                "create",
                "--network",
                "none",
                "--read-only",
                "--label",
                f"{LABEL}={ledger['owner']}",
                MIC,
                "convert",
                "--help",
            ],
        )
        help_text = command("help-start", ["docker", "start", "-a", helper])
        help_info = inspect(helper)
        if help_info["State"]["ExitCode"] != 0:
            raise RuntimeError("Pinned converter help failed")
        if any(
            flag not in help_text
            for flag in (
                "baremetal-image",
                "--log-level",
                "--build-dir",
                "--image-file",
                "--output-image-format",
                "--output-image-file",
            )
        ):
            raise RuntimeError(
                "Pinned convert CLI lacks the original baremetal-image contract"
            )
        result["nativePreflight"] = "PASS"
        persist()
        input_directory = root / "image-input"
        input_directory.mkdir(mode=0o700)
        image = input_directory / IMAGE_NAME
        ledger["qemuInput"] = str(image)
        result["phase"] = "download"
        result["download"] = download_image(image)
        result["phase"] = "qemu-conversion"
        image_info = json.loads(qemu("qemu-source-info"))
        if (
            image_info["format"] != "qcow2"
            or image_info["virtual-size"] != 3758096384
            or image_info.get("backing-filename")
        ):
            raise RuntimeError("Pinned QCOW image geometry or backing contract differs")
        qemu("qemu-convert")
        result["vhdx"] = {
            "path": str(vhdx),
            "bytes": vhdx.stat().st_size,
            "sha256": common.digest(vhdx),
            "identity": owned_mount_identity(vhdx, root, False),
        }
        converted_info = json.loads(qemu("qemu-output-info"))
        if (
            converted_info["format"] != "vhdx"
            or converted_info["virtual-size"] != image_info["virtual-size"]
        ):
            raise RuntimeError("Converted VHDX geometry differs")
        result["phase"] = "container-tool"
        container = create("convert", conversion_arguments(vhdx, ledger["owner"]))
        result["phase"] = "cosi-conversion"
        command("convert-start", ["docker", "start", "-a", container])
        converted = inspect(container)
        if converted["State"]["Running"] or converted["State"]["ExitCode"] != 0:
            raise RuntimeError("Conversion did not exit successfully")
        with (reports / "docker-copy.stderr").open("wb") as error:
            process = subprocess.Popen(
                ["docker", "cp", f"{container}:/tmp/{OUTPUT}", "-"],
                stdout=subprocess.PIPE,
                stderr=error,
                env=env,
            )
            deadline = threading.Timer(600, process.kill)
            deadline.start()
            try:
                with process.stdout:
                    copy_cosi(process.stdout, reports / OUTPUT)
                if process.wait(timeout=60) != 0:
                    raise RuntimeError("Docker COSI copy failed")
            finally:
                deadline.cancel()
                if process.poll() is None:
                    process.kill()
                    process.wait()
        result["output"] = {
            "sha256": common.digest(reports / OUTPUT),
            "bytes": (reports / OUTPUT).stat().st_size,
            "metadata": cosi_metadata(reports / OUTPUT),
        }
        result["status"] = "PASS"
    except Exception as error:
        result["status"] = (
            "BLOCKED"
            if result["phase"] in ("prerequisites", "download", "container-tool")
            else "FAIL"
        )
        result["error"] = repr(error)
        if "storm" in result:
            result["storm"].update(status="FAIL", error=repr(error))
            result["storm"]["counts"] = public_storm.counts(result["storm"])
        raise
    finally:
        result.setdefault("preparationStatus", result["status"])
        try:
            # Stock signed builds run outside the container ledger; settle them first.
            if args.build_stock_cohort:
                public_cohort.signed_cleanup(cohort_runtime())
            if args.run_stock_storm:
                public_storm.cleanup(cohort_runtime())
            result[phase + "PostState"] = replay.state(source)
            result[phase + "PostStateVerified"] = result[phase + "PostState"] == before
            persist()
            if ledger.get("buildPending"):
                raise RuntimeError(
                    "Docker build completion is unverified; retain private DATA"
                )
            if ledger["ids"] or "pending" in ledger:
                if "pending" in ledger:
                    discovered = command(
                        "recover-owned-receipt",
                        [
                            "docker",
                            "ps",
                            "-a",
                            "--no-trunc",
                            "--filter",
                            f"label={LABEL}={ledger['owner']}",
                            "--format",
                            "{{.ID}}",
                        ],
                    ).splitlines()
                    unknown = set(discovered) - set(ledger["ids"])
                    if len(unknown) > 1:
                        raise RuntimeError(
                            "Ambiguous pending container receipt; no automatic deletion"
                        )
                    for container in unknown:
                        kind = ledger["pending"]["kind"]
                        image = (
                            ledger["publicExpected"][kind]["image"]
                            if kind.startswith("public-")
                            else MIC
                        )
                        ledger["commands"][container] = ledger["pending"]["argv"][
                            ledger["pending"]["argv"].index(image) + 1 :
                        ]
                        ledger["kinds"][container] = ledger["pending"]["kind"]
                        ledger.setdefault("mountIdentities", {})[container] = ledger[
                            "pending"
                        ].get("mountIdentities", {})
                        inspect(container)
                        ledger["ids"].append(container)
                    ledger.pop("pending")
                    persist()
                live = set(
                    command(
                        "owned-container-inventory",
                        [
                            "docker",
                            "ps",
                            "-a",
                            "--no-trunc",
                            "--filter",
                            f"label={LABEL}={ledger['owner']}",
                            "--format",
                            "{{.ID}}",
                        ],
                    ).splitlines()
                )
                if live - set(ledger["ids"]):
                    raise RuntimeError(
                        "Unexpected container shares the frozen owner label"
                    )
                for container in set(ledger["ids"]) - live:
                    ledger.setdefault("removed", []).append(container)
                    ledger["ids"].remove(container)
                persist()
                for container in reversed(ledger["ids"]):
                    value = inspect(container)
                    if value["State"]["Running"]:
                        command(
                            f"stop-{container[:12]}",
                            ["docker", "stop", "--time", "15", container],
                        )
                        value = inspect(container)
                    if value["State"]["Running"]:
                        raise RuntimeError("Owned container is still running")
            if "beforeDevices" in result:
                result["afterDevices"] = host_devices("after")
                verify_devices(phase + "DeviceDelta", result["afterDevices"])
                for container in reversed(ledger["ids"]):
                    inspect(container)
                    command(f"remove-{container[:12]}", ["docker", "rm", container])
                    ledger.setdefault("removed", []).append(container)
                    ledger["ids"].remove(container)
                    persist()
                result[phase + "Containers"] = {
                    "status": "PASS",
                    "ids": ledger.get("removed", []),
                }
                result[phase + "AfterRemovalDevices"] = host_devices("after-removal")
                verify_devices(
                    phase + "AfterRemovalDeviceDelta",
                    result[phase + "AfterRemovalDevices"],
                )
            persist()
            result[phase] = common.cleanup_tooling(reports)
            result[phase + "AfterState"] = replay.state(source)
            result[phase + "AfterStateVerified"] = (
                result[phase + "AfterState"] == before
            )
            persist()
        except Exception as error:
            result[phase] = {"status": "FAIL", "error": repr(error)}
            result["status"] = "FAIL"
            persist()
            raise
        if (
            not result[phase + "PostStateVerified"]
            or not result[phase + "AfterStateVerified"]
        ):
            result["status"] = "FAIL"
            persist()
            raise RuntimeError(
                "Source/security/global/shared-parent invariants changed"
            )
    if result["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
