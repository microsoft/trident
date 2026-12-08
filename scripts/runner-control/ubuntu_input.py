"""Explicitly admitted, input-only Ubuntu COSI preparation."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid

import coverage_replay as replay
import source_only as common

BASE_URL = "https://cloud-images.ubuntu.com/releases/server/24.04/release/"
IMAGE_NAME = "ubuntu-24.04-server-cloudimg-amd64.img"
IMAGE_BYTES = 621284352
IMAGE_SHA256 = "04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94"
MIC = "mcr.microsoft.com/azurelinux/imagecustomizer@sha256:7837afd05c03eb09f430be62104354f53f2d193097b16889c9b72633c7f6f09e"
SIGNER = "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81"
OUTPUT = "ubuntu-direct-streaming-testimage-2404-amd64.cosi"
LABEL = "com.microsoft.trident.owned-ubuntu-input"
MAX_OUTPUT = 4 * 1024**3
MIN_DOCKER_FREE = 8 * 1024**3
INPUTS = Path(__file__).parent / "inputs" / "ubuntu-2404"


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
    if not re.fullmatch("[0-9a-f]{64}", container) or value["Id"] != container:
        raise RuntimeError("Container ID is not the exact created identity")
    if value["Config"]["Labels"].get(LABEL) != ledger["owner"]:
        raise RuntimeError("Container owner label differs")
    if value["Config"]["Image"] != MIC or value["Image"] != ledger["imageId"]:
        raise RuntimeError("Container image identity differs")
    if value["HostConfig"]["NetworkMode"] != "none":
        raise RuntimeError("Unexpected container network scope")
    if value["Config"]["Cmd"] != ledger["commands"][container]:
        raise RuntimeError("Container command differs")
    if ledger["kinds"][container] not in ("help", "convert"):
        raise RuntimeError("Unknown owned container kind")
    if (
        value["Config"]["User"] != ledger["imageUser"]
        or value["Config"]["Entrypoint"] != ledger["entrypoint"]
    ):
        raise RuntimeError("Container user or entrypoint differs from the pinned image")
    if value["HostConfig"]["ReadonlyRootfs"] != (ledger["kinds"][container] == "help"):
        raise RuntimeError("Unexpected container root filesystem write scope")
    if (
        value["HostConfig"].get("PidMode")
        or value["HostConfig"].get("IpcMode") == "host"
    ):
        raise RuntimeError("Unexpected host process or IPC namespace")
    mounts = sorted(
        (item["Source"], item["Destination"], item["RW"], item["Propagation"])
        for item in value["Mounts"]
    )
    expected = []
    if ledger["kinds"][container] == "convert":
        expected = sorted(
            [
                (ledger["vhdx"], "/inputs/ubuntu_2404_amd64.vhdx", False, "rprivate"),
                ("/dev", "/dev", True, "rprivate"),
            ]
        )
    if mounts != expected or value["HostConfig"]["Privileged"] != bool(expected):
        raise RuntimeError("Unexpected container mount or privilege scope")


def copy_cosi(stream, destination):
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        member = archive.next()
        if (
            member is None
            or member.name != OUTPUT
            or not member.isfile()
            or member.sparse
        ):
            raise RuntimeError("Docker copy did not return the exact regular COSI")
        if not 0 < member.size <= MAX_OUTPUT:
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
    parser.add_argument("--cleanup-only", action="store_true")
    args = parser.parse_args()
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
        reports.name != f"trident-ubuntu-input-{run_id}-{attempt}"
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
        "scope": "Public Makefile Ubuntu input preparation only, NOT official ADO20260309 cohort or runtime",
        "before": before,
        "status": "BLOCKED",
        "phase": "prerequisites",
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

    def command(name, argv, cwd=None, required=True):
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
                    timeout=1200,
                )
                record.update(
                    {
                        "exitCode": process.returncode,
                        "status": "PASS" if process.returncode == 0 else "FAIL",
                    }
                )
            except subprocess.TimeoutExpired as error:
                record.update(
                    {"status": "FAIL", "error": repr(error), "timedOut": True}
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
        validate_container(value, ledger, container)
        return value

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
            ["findmnt", "--json", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"],
        )
        return {"loops": loops, "mounts": json.loads(mounts)}

    def create(kind, argv):
        # The unique label is durable before create, covering an interrupted ID receipt.
        ledger["pending"] = {"kind": kind, "argv": argv}
        persist()
        container = command(f"create-{kind}", argv).strip()
        if not re.fullmatch("[0-9a-f]{64}", container):
            raise RuntimeError("Docker create did not return one full container ID")
        ledger["ids"].append(container)
        ledger["commands"][container] = argv[argv.index(MIC) + 1 :]
        ledger["kinds"][container] = kind
        ledger.pop("pending")
        persist()
        inspect(container)
        return container

    persist()
    try:
        if args.cleanup_only:
            return
        required = ("bash", "docker", "qemu-img", "gpg", "losetup", "findmnt")
        missing = [name for name in required if shutil.which(name) is None]
        if missing:
            blocked(
                f"Existing tools absent: {missing}; no installation or daemon changes"
            )
        result["hostArchitecture"] = os.uname().machine
        if result["hostArchitecture"] != "x86_64":
            blocked("Existing native host is not x86_64")
        result["toolSha256"] = {
            name: common.digest(Path(shutil.which(name))) for name in required
        }
        result["recipeFiles"] = {
            name: common.digest(source / name)
            for name in (
                "Makefile",
                "tests/images/testimages.py",
                "tests/images/builder/convert.py",
            )
        }
        result["wrapperDifferences"] = [
            "Same convert operation and /tmp build-dir; no customization/RPM/policy setup",
            "No host-root bind; exact readonly VHDX input bind and original privileged /dev access",
            "Output and scratch in disposable Docker writable layer, bounded copy into owned reports",
            "Supported public source preparation, not official ADO20260309 image cohort",
        ]
        if not common.allocate_tooling(
            reports, env, result.setdefault("allocation", {})
        ):
            blocked("Qualified owned DATA allocation blocked")
        env = common.isolated_environment(root, env)
        env.update(
            DOCKER_HOST="unix:///var/run/docker.sock",
            DOCKER_CONFIG=str(root / "docker-config"),
        )
        endpoint = json.loads(
            command("docker-context", ["docker", "context", "inspect"])
        )[0]["Endpoints"]["docker"]["Host"]
        if endpoint != "unix:///var/run/docker.sock":
            raise RuntimeError("Only the existing local Docker daemon is eligible")
        info = json.loads(
            command("docker-info", ["docker", "info", "--format", "{{json .}}"])
        )
        docker_root = Path(info["DockerRootDir"])
        result["dockerFreeBytes"] = shutil.disk_usage(docker_root).free
        if info["OSType"] != "linux" or info["Architecture"] not in ("x86_64", "amd64"):
            blocked("Existing Docker daemon is not Linux amd64")
        if result["dockerFreeBytes"] < MIN_DOCKER_FREE:
            blocked(
                "Existing Docker filesystem has less than 8GiB free; no relocation or resizing"
            )
        result["versions"] = command(
            "versions",
            [
                "bash",
                "-c",
                "set -eu; docker version; qemu-img --version; gpg --version; losetup --version",
            ],
        )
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
        result["beforeDevices"] = host_devices("before")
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
        image = root / "work" / IMAGE_NAME
        result["phase"] = "download"
        result["download"] = download_image(image)
        result["phase"] = "qemu-conversion"
        image_info = json.loads(
            command(
                "qemu-source-info", ["qemu-img", "info", "--output=json", str(image)]
            )
        )
        if (
            image_info["format"] != "qcow2"
            or image_info["virtual-size"] != 3758096384
            or image_info.get("backing-filename")
        ):
            raise RuntimeError("Pinned QCOW image geometry or backing contract differs")
        command(
            "qemu-convert", ["qemu-img", "convert", "-O", "vhdx", str(image), str(vhdx)]
        )
        result["vhdx"] = {
            "path": str(vhdx),
            "bytes": vhdx.stat().st_size,
            "sha256": common.digest(vhdx),
        }
        converted_info = json.loads(
            command("qemu-vhdx-info", ["qemu-img", "info", "--output=json", str(vhdx)])
        )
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
        raise
    finally:
        result[phase + "PostState"] = replay.state(source)
        result[phase + "PostStateVerified"] = result[phase + "PostState"] == before
        persist()
        try:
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
                        ledger["commands"][container] = ledger["pending"]["argv"][
                            ledger["pending"]["argv"].index(MIC) + 1 :
                        ]
                        ledger["kinds"][container] = ledger["pending"]["kind"]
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
                result["afterDevices"] = host_devices("after")
                if result["afterDevices"] != result["beforeDevices"]:
                    raise RuntimeError(
                        "Host loop/mount state changed; retain exact containers, never detach ambiguous devices"
                    )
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
                if result[phase + "AfterRemovalDevices"] != result["beforeDevices"]:
                    raise RuntimeError(
                        "Host loop/mount state changed after exact container removal"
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
            persist()
            raise
        if (
            not result[phase + "PostStateVerified"]
            or not result[phase + "AfterStateVerified"]
        ):
            raise RuntimeError(
                "Source/security/global/shared-parent invariants changed"
            )
    if result["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
