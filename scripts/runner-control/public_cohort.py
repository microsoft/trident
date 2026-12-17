"""Stock public image recipes with private inputs and exact owned containers."""

from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import threading
import time
from typing import Callable

import public_bases
import source_only as common

CORE = "mcr.microsoft.com/azurelinux/base/core"
MAX_RPM_ARCHIVE = 512 * 1024**2
MAX_IMAGE = 8 * 1024**3
MAX_INSTALLER_LOG = 64 * 1024**2
LOG_COLOR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
INSTALLER_CONSOLE_ARGS = (
    "systemd.journald.forward_to_console=1",
    "systemd.journald.max_level_console=debug",
    "systemd.log_level=info",
    "modules-load=virtio_net",
)
INSTALLER_DHCP_FILE = (
    "    - destination: /etc/systemd/network/99-karhu-test-dhcp.network\n"
    '      permissions: "0644"\n'
    "      content: |\n"
    "        [Match]\n"
    "        Name=en* eth*\n"
    "        [Network]\n"
    "        DHCP=yes\n"
)
# Approved 2026-12-11: minimal-os lacks cryptsetup, the only Trident Dependency
# binary that the baremetal base provides and the installer recipe relies on.
INSTALLER_PACKAGES = ("cryptsetup",)
# Installer variants: recipe dir, config, base, output ISO. Only "overlay" uses
# the approved minimal-os test-prep copy; split and container recipes do not
# install selinux-policy-devel, so they build stock from baremetal.
INSTALLERS = {
    "overlay": ("trident-installer", "base/baseimg.yaml", "minimal.vhdx", "trident-installer.iso"),
    "split": ("trident-installer", "base/baseimg-split.yaml", "baremetal.vhdx", "trident-split-installer.iso"),
    "container": ("trident-container-installer", "base/baseimg.yaml", "baremetal.vhdx", "trident-container-installer.iso"),
}
# COSI variants: recipe dir, config, output prefix, Storm staging name, and
# whether the image carries the host Trident RPM.
COSIS = {
    "regular": ("trident-testimage", "base/baseimg.yaml", "trident-testimage", "regular", True),
    "verity": ("trident-verity-testimage", "base/baseimg.yaml", "trident-verity-testimage", "verity", True),
    "container-regular": ("trident-container-testimage", "base/baseimg.yaml", "trident-container-testimage", "regular", False),
    "container-verity": ("trident-verity-testimage", "base/baseimg-container.yaml", "trident-container-verity-testimage", "verity", False),
}
# Signed (UKI) COSIs come from the candidate's own stock builder, exactly as
# build_image/build-image-template.yml runs it: `testimages.py build <image>
# --no-download --clones N` (unsigned raw -> sign.py -> IC inject-files). Image
# name, Storm staging name, whether the image carries the host Trident RPM.
SIGNED_COSIS = {
    "usrverity": ("trident-usrverity-testimage", "usrverity", True),
    "container-usrverity": ("trident-container-usrverity-testimage", "usrverity", False),
}
SIGNED_RECIPE = "trident-verity-testimage"
# sign.py: certutil (libnss3-tools), efikeygen and pesign (pesign); veritysetup
# (cryptsetup-bin) per trident-testimg-template.yml:148.
SIGNING_TOOLS = ("certutil", "efikeygen", "pesign", "veritysetup")
SIGNED_BUILD_SECONDS = 2700
AZL_INSTALLER_RECIPE = "tests/images/azl-installer"
AZL_INSTALLER_BUILD_SECONDS = 1200  # BuildAzLInstallerISO timeoutInMinutes: 20
# Owned cohort containers carry the driver's com.microsoft.trident.owned-* label.
LABEL_KEY_PREFIX = "com.microsoft.trident.owned-"
CONTAINER_ARCHIVE = "trident-container.tar.gz"
# Rollback/servicing VM flavors as the pipeline builds them (testing_servicing/
# vm-testing.yml): a QCOW2 base from the Makefile rule config and two update
# COSIs from the testimages config. qemu_guest.vhdx is the approved MCR
# minimal-os substitution.
VM_FLAVORS = {
    "qemu": ("base/baseimg-grub-verity.yaml", "base/updateimg-grub-verity.yaml", "trident-vm-grub-verity-testimage"),
    "uki": ("base/baseimg-usr-verity.yaml", "base/baseimg-usr-verity.yaml", "trident-vm-usr-verity-testimage"),
}
VM_RECIPE = "trident-vm-testimage"
VM_SSH_KEY = "base/files/id_rsa.pub"
DEFAULT_COHORT = {"installer": "overlay", "cosis": ["regular"], "containerArchive": False}


def recipes_for(cohort):
    """Ordered (recipe, config, base, output, format, kind) builds for a cohort."""
    builds = []
    if cohort.get("installer"):
        recipe, config, base, iso = INSTALLERS[cohort["installer"]]
        builds.append((recipe, config, base, iso, "iso", "installer-" + cohort["installer"]))
    for flavor in cohort.get("vm", []):
        base_config, update_config, prefix = VM_FLAVORS[flavor]
        builds.append(
            (VM_RECIPE, base_config, "qemu_guest.vhdx", prefix + ".qcow2", "qcow2", f"vm-{flavor}-base")
        )
        builds += [
            (VM_RECIPE, update_config, "qemu_guest.vhdx", f"{prefix}_{index}.cosi", "cosi", f"vm-{flavor}-update")
            for index in (0, 1)
        ]
    for kind in cohort["cosis"]:
        recipe, config, prefix, _, _ = COSIS[kind]
        builds += [
            (recipe, config, "baremetal.vhdx", f"{prefix}_{index}.cosi", "cosi", kind)
            for index in (0, 1)
        ]
    return builds


RECIPES = tuple(
    (name, filename, image_format)
    for name, _, _, filename, image_format, _ in recipes_for(DEFAULT_COHORT)
)


@dataclass
class Runtime:
    root: Path
    source: Path
    reports: Path
    result: dict
    ledger: dict
    env: dict
    command: Callable
    create: Callable
    inspect: Callable
    persist: Callable
    host_devices: Callable
    verify_devices: Callable
    copy_regular: Callable
    read_cosi: Callable
    mic: str
    label: str


def image_base(name):
    return "minimal.vhdx" if name == "trident-installer" else "baremetal.vhdx"


def installer_debug_config(source, destination):
    recipe = source / "base/baseimg.yaml"
    original = recipe.read_bytes()
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    anchor = b"      - rd.luks=0" + newline
    files_anchor = (
        b"  additionalFiles:"
        + newline
        + b"    - source: files/getty@.service"
        + newline
    )
    if (
        not original.endswith(anchor)
        or original.count(anchor) != 1
        or original.count(b"      - console=ttyS0" + newline) != 1
        or any(arg.encode() in original for arg in INSTALLER_CONSOLE_ARGS)
        or original.count(files_anchor) != 1
        or b"99-karhu-test-dhcp.network" in original
    ):
        raise RuntimeError("Installer kernel command-line recipe shape changed")
    package_anchor = b"      - selinux-policy-devel" + newline
    if original.count(package_anchor) != 1 or b"      - cryptsetup" + newline in original:
        raise RuntimeError("Installer package recipe shape changed")
    shutil.copytree(source, destination, symlinks=True)
    generated = destination / "base/baseimg.yaml"
    generated.write_bytes(
        original.replace(
            files_anchor,
            b"  additionalFiles:"
            + newline
            + INSTALLER_DHCP_FILE.encode().replace(b"\n", newline)
            + b"    - source: files/getty@.service"
            + newline,
            1,
        ).replace(package_anchor, package_anchor + b"".join(b"      - " + package.encode() + newline for package in INSTALLER_PACKAGES), 1)
        + b"".join(
            b"      - " + arg.encode() + newline for arg in INSTALLER_CONSOLE_ARGS
        )
    )
    return {
        "sourceSha256": hashlib.sha256(original).hexdigest(),
        "generatedSha256": common.digest(generated),
        "addedKernelArguments": list(INSTALLER_CONSOLE_ARGS),
        "addedPackages": list(INSTALLER_PACKAGES),
        "addedNetworkFile": {
            "destination": "/etc/systemd/network/99-karhu-test-dhcp.network",
            "permissions": "0644",
            "content": "[Match]\nName=en* eth*\n[Network]\nDHCP=yes\n",
            "ownership": "root:root (inline file created by root-run Image Customizer)",
        },
    }


def installer_policy_log(stdout, stderr):
    text = LOG_COLOR.sub("", stdout + "\n" + stderr)
    if re.search(
        r"\b(?:remov(?:ing|ed)|eras(?:ing|ed)|downgrad\w*)" r"[^\n]*\bselinux-policy\b",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"\bsemodule[^\n]*\bfail\w*|\bfailed to resolve (?:AST|typeattributeset)\b",
        text,
        re.IGNORECASE,
    ):
        raise RuntimeError("Installer policy removal/downgrade or semodule failure")
    packages = sorted(
        set(
            re.findall(
                r"Installing/Updating:\s+"
                r"(selinux-policy(?:-[a-z]+)*-[0-9][A-Za-z0-9_.:+-]*"
                r"\.(?:noarch|x86_64))(?=\s|$)",
                text,
            )
        )
    )
    if not any(re.match(r"selinux-policy-[0-9]", p) for p in packages) or not any(
        p.startswith("selinux-policy-devel-") for p in packages
    ):
        raise RuntimeError(
            "Installer log lacks policy and development RPM transactions"
        )
    return packages


def verify_installer_policy(runtime, container):
    gate = runtime.result["installerPolicyGate"] = {"status": "FAIL"}
    runtime.persist()
    records = [
        record
        for record in runtime.result["commands"].values()
        if record["command"] == ["docker", "start", "-a", container]
    ]
    if len(records) != 1 or records[0]["status"] != "PASS":
        raise RuntimeError("Installer command evidence is missing or ambiguous")
    record = records[0]
    streams = []
    gate["streams"] = {}
    for kind in ("stdout", "stderr"):
        path = Path(record[kind])
        info = path.lstat()
        if (
            path.parent != runtime.reports
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > MAX_INSTALLER_LOG
            or common.digest(path) != record[kind + "Sha256"]
        ):
            raise RuntimeError(
                "Installer log is not the bounded recorded command stream"
            )
        streams.append(path.read_text(encoding="utf-8", errors="strict"))
        gate["streams"][kind] = {
            "path": path.name,
            "sha256": record[kind + "Sha256"],
            "bytes": info.st_size,
        }
    gate["selinuxPolicyPackages"] = installer_policy_log(*streams)
    gate["status"] = "PASS"
    runtime.persist()
    print(
        "INSTALLER_POLICY_GATE PASS no-policy-downgrade-or-removal "
        "no-semodule-failure packages=" + ",".join(gate["selinuxPolicyPackages"]),
        flush=True,
    )


def mount_identities(kind, ledger, root):
    identities = {}
    for path, target, writable in ledger["publicExpected"][kind]["mounts"]:
        if path == "/dev":
            continue
        path = Path(path)
        metadata = path.lstat()
        if (
            root not in path.parents
            or path.resolve(strict=True) != path
            or metadata.st_uid != os.getuid()
            or metadata.st_dev != root.stat().st_dev
            or not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode))
            or (stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1)
        ):
            raise RuntimeError("Public cohort bind is not canonical private DATA")
        identities[str(path)] = [
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_uid,
            metadata.st_mode,
        ]
    return identities


def validate_container(value, ledger, container, label):
    kind = ledger["kinds"][container]
    expected = ledger["publicExpected"][kind]
    config, host = value["Config"], value["HostConfig"]
    actual_mounts = sorted(
        (item["Source"], item["Destination"], item["RW"], item["Propagation"])
        for item in value["Mounts"]
    )
    expected_mounts = sorted(
        (path, target, writable, "rprivate")
        for path, target, writable in expected["mounts"]
    )
    if (
        value["Id"] != container
        or value["Image"] != expected["imageId"]
        or config["Image"] != expected["image"]
        or config["Labels"].get(label) != ledger["owner"]
        or (config.get("Cmd") or []) != ledger["commands"][container]
        or config.get("Entrypoint") != expected["entrypoint"]
        or config.get("User", "") != expected["user"]
        or host["NetworkMode"] != expected["network"]
        or host["Privileged"] != expected["privileged"]
        or host["ReadonlyRootfs"] != expected["readonly"]
        or host.get("PidMode", "") != ""
        or host.get("IpcMode", "") != "private"
        or actual_mounts != expected_mounts
        or host.get("CapAdd")
        or host.get("Devices")
    ):
        raise RuntimeError("Public cohort container differs from frozen authority")
    if not expected["privileged"] and (
        host.get("CapDrop") != ["ALL"]
        or host.get("SecurityOpt") != ["no-new-privileges"]
    ):
        raise RuntimeError("Public cohort build lacks its unprivileged contract")
    environment = dict(item.split("=", 1) for item in config.get("Env") or [])
    if (
        len(environment) != len(config.get("Env") or [])
        or any(
            environment.get(key) != value
            for key, value in expected.get("environment", {}).items()
        )
        or ("workdir" in expected and config["WorkingDir"] != expected["workdir"])
    ):
        raise RuntimeError("Public cohort private build environment differs")


def container_arguments(runtime, kind, expected, arguments):
    runtime.ledger.setdefault("publicExpected", {})[kind] = expected
    runtime.persist()
    argv = [
        "docker",
        "create",
        "--network",
        expected["network"],
        "--ipc",
        "private",
        "--label",
        f"{runtime.label}={runtime.ledger['owner']}",
    ]
    if expected["privileged"]:
        argv.append("--privileged")
    else:
        argv += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    if expected["readonly"]:
        argv.append("--read-only")
    if expected["user"]:
        argv += ["--user", expected["user"]]
    for path, target, writable in expected["mounts"]:
        argv += [
            "--mount",
            f"type=bind,source={path},target={target},bind-propagation=rprivate"
            + ("" if writable else ",readonly"),
        ]
    if expected.get("environment"):
        for name, value in expected["environment"].items():
            argv += ["--env", f"{name}={value}"]
    if expected.get("workdir"):
        argv += ["--workdir", expected["workdir"]]
    if len(expected["entrypoint"] or []) != 1:
        raise RuntimeError("Public cohort requires one exact image entrypoint")
    argv += ["--entrypoint", expected["entrypoint"][0], expected["image"]]
    return argv + arguments


def image_identity(runtime, reference):
    values = json.loads(
        runtime.command(
            "public-image-identity-" + str(len(runtime.result["commands"])),
            ["docker", "image", "inspect", reference],
        )
    )
    if len(values) != 1:
        raise RuntimeError("Image reference is not singular")
    value = values[0]
    if (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", value["Id"])
        or value["Architecture"] != "amd64"
        or value["Os"] != "linux"
        or value["Config"].get("Volumes")
    ):
        raise RuntimeError("Public builder image identity or platform differs")
    return value


def run_container(runtime, kind, expected, arguments):
    container = runtime.create(
        kind, container_arguments(runtime, kind, expected, arguments)
    )
    output = runtime.command(kind + "-start", ["docker", "start", "-a", container])
    value = runtime.inspect(container)
    if value["State"]["Running"] or value["State"]["ExitCode"] != 0:
        raise RuntimeError(f"Public cohort operation failed: {kind}")
    return container, output


def remove_completed(runtime, kind, container):
    value = runtime.inspect(container)
    if value["State"]["Running"]:
        raise RuntimeError("Cannot remove a running public cohort container")
    runtime.verify_devices(kind + "DeviceDelta", runtime.host_devices(kind))
    runtime.command(kind + "-remove", ["docker", "rm", container])
    runtime.ledger["ids"].remove(container)
    runtime.ledger.setdefault("removed", []).append(container)
    runtime.persist()
    runtime.verify_devices(
        kind + "AfterRemovalDeviceDelta", runtime.host_devices(kind + "-removed")
    )


def copy_output(runtime, container, inside, destination, maximum):
    runtime.inspect(container)
    argv = ["docker", "cp", f"{container}:{inside}", "-"]
    error_path = runtime.reports / (destination.name + ".copy.stderr")
    record = {"command": argv, "status": "RUNNING", "stderr": error_path.name}
    runtime.result.setdefault("outputCopies", {})[str(destination)] = record
    runtime.persist()
    try:
        with error_path.open("x") as error:
            process = subprocess.Popen(
                argv, env=runtime.env, stdout=subprocess.PIPE, stderr=error
            )
            deadline = threading.Timer(120, process.kill)
            deadline.start()
            try:
                with process.stdout:
                    runtime.copy_regular(
                        process.stdout, destination, destination.name, maximum
                    )
                record["exitCode"] = process.wait(timeout=10)
                if record["exitCode"] != 0:
                    raise RuntimeError("Public cohort output copy failed")
            finally:
                deadline.cancel()
                if process.poll() is None:
                    process.kill()
                    process.wait()
        record.update(
            status="PASS",
            bytes=destination.stat().st_size,
            sha256=public_bases.sha256(destination),
        )
    except Exception as error:
        record.update(status="FAIL", error=repr(error))
        raise
    finally:
        if error_path.exists():
            record["stderrSha256"] = common.digest(error_path)
        runtime.persist()


def extract_rpms(archive_path, destination):
    total, names, rpms = 0, set(), {}
    destination.mkdir(mode=0o700)
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or path.parts[0] != "RPMS"
                or path in names
                or not (member.isdir() or member.isfile())
                or member.sparse
            ):
                raise RuntimeError("Unexpected member in candidate RPM archive")
            names.add(path)
            target = destination.joinpath(*path.parts[1:])
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            total += member.size
            if (
                path.suffix != ".rpm"
                or not 0 < member.size <= MAX_RPM_ARCHIVE
                or total > MAX_RPM_ARCHIVE
            ):
                raise RuntimeError("Candidate RPM payload exceeds its contract")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output, 1024**2)
            if target.stat().st_size != member.size:
                raise RuntimeError("Candidate RPM payload is incomplete")
            rpms[str(target)] = public_bases.sha256(target)
    if not rpms:
        raise RuntimeError("Candidate packaging produced no RPMs")
    return rpms


def verify_clones(metadata, version, release, host_rpm=True):
    if len(metadata) != 2:
        raise RuntimeError("Stock cohort requires two regular COSI images")
    cohorts = []
    for item in metadata:
        identities = [image["fsUuid"] for image in item["images"]]
        if (
            not identities
            or not all(identities)
            or len(set(identities)) != len(identities)
        ):
            raise RuntimeError("COSI has missing or repeated filesystem identities")
        cohorts.append(set(identities))
        services = [
            package
            for package in item["osPackages"]
            if package["name"] == "trident-service"
        ]
        if host_rpm and (
            len(services) != 1
            or services[0]["version"] != version
            or services[0]["release"] != release
        ):
            raise RuntimeError("COSI does not contain exact candidate Trident RPM")
    if (
        cohorts[0] & cohorts[1]
        or metadata[0]["osRelease"] != metadata[1]["osRelease"]
        or metadata[0]["osPackages"] != metadata[1]["osPackages"]
    ):
        raise RuntimeError(
            "COSI clones share identities or differ in OS/package cohort"
        )


def vm_config(runtime, source, destination):
    """Private copy of the VM recipe with a run-owned SSH public key.

    The Makefile copies artifacts/id_rsa.pub into the recipe the same way; the
    candidate tree stays unmodified and the private key never leaves DATA.
    """
    keys = runtime.root / "vm-ssh"
    keys.mkdir(mode=0o700)
    runtime.command(
        "vm-ssh-key",
        ["ssh-keygen", "-q", "-t", "rsa", "-b", "2048", "-N", "", "-C", "trident-vm-test", "-f", str(keys / "id_rsa")],
    )
    if (source / VM_SSH_KEY).exists() or (source / VM_SSH_KEY).is_symlink():
        raise RuntimeError("Candidate VM recipe unexpectedly contains an SSH key")
    shutil.copytree(source, destination, symlinks=True)
    shutil.copyfile(keys / "id_rsa.pub", destination / VM_SSH_KEY)
    return {
        "sourceDirectory": str(source),
        "addedFile": VM_SSH_KEY,
        "publicKeySha256": common.digest(keys / "id_rsa.pub"),
        "privateKey": str(keys / "id_rsa"),
    }


def build_container_archive(runtime, checkout, output, core_reference, version, release):
    """Build the candidate runtime image and save it for container installers.

    The container installer service loads files/trident-container.tar.gz and
    runs trident/trident:latest, so the tag is fixed by the stock recipe.
    """
    result, ledger = runtime.result, runtime.ledger
    tag = "trident/trident:latest"
    ledger["buildPending"] = "public-runtime-image-build"
    runtime.persist()
    runtime.command(
        "public-runtime-image-build",
        [
            "docker",
            "build",
            "--tag",
            tag,
            "--build-arg",
            f"AZL_IMAGE={core_reference}",
            "--label",
            "io.trident.source-revision=" + common.CANDIDATE,
            "-f",
            "packaging/docker/Dockerfile.runtime",
            ".",
        ],
        cwd=checkout,
    )
    ledger.pop("buildPending")
    runtime.persist()
    image = image_identity(runtime, tag)
    if image["Config"]["Labels"].get("io.trident.source-revision") != common.CANDIDATE:
        raise RuntimeError("Runtime image lacks the candidate source label")
    tar = output / "trident-container.tar"
    runtime.command("public-runtime-image-save", ["docker", "save", "--output", str(tar), tag])
    archive = output / CONTAINER_ARCHIVE
    with tar.open("rb") as source, gzip.open(archive, "xb", compresslevel=6) as out:
        shutil.copyfileobj(source, out, 1024 * 1024)
    tar.unlink()
    if archive.stat().st_size > MAX_IMAGE:
        raise RuntimeError("Runtime image archive exceeds the bounded size")
    result["images"][CONTAINER_ARCHIVE] = {
        "path": str(archive),
        "bytes": archive.stat().st_size,
        "sha256": public_bases.sha256(archive),
        "imageId": image["Id"],
        "rpm": f"trident-{version}-{release}",
        "kind": "container-archive",
    }
    runtime.persist()


CERT_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----")


def public_certificate(text):
    """sign.py's `openssl pkcs12 -nokeys` output: Bag Attributes plus exactly one certificate."""
    return len(CERT_BLOCK.findall(text)) == 1 and "PRIVATE" not in text.upper() and "-----BEGIN" in text


def stop_builder_group(runtime, state):
    """Terminate and wait for the builder's whole process group (its own session)."""
    pid_file = Path(state["pidFile"])
    if not pid_file.exists():
        return
    pgid = pid_file.read_text().strip()
    if not re.fullmatch(r"[1-9][0-9]*", pgid):
        raise RuntimeError("Builder process-group receipt is not a PID")

    def members():
        return runtime.command("signed-group", ["pgrep", "-g", pgid], required=False).split()

    for signal_name, wait in (("TERM", 30), ("KILL", 30)):
        if not members():
            break
        runtime.command(f"signed-group-{signal_name}", ["sudo", "-n", "kill", f"-{signal_name}", "--", f"-{pgid}"],
                        required=False)
        deadline = time.monotonic() + wait
        while members() and time.monotonic() < deadline:
            time.sleep(2)
    if members():
        raise RuntimeError(f"Stock builder process group {pgid} is still running")
    state["groupStopped"] = pgid


def signed_cleanup(runtime):
    """Stop the stock builder's unlabeled IC containers and return its root-owned files.

    testimages.py runs `docker run --rm --privileged -v /:/host <IC>` outside the
    owned-container ledger; a killed build can leave those containers and root-owned
    files (createrepo output in TMPDIR rpm copies, IC outputs) behind.
    """
    state = runtime.result.get("signedBuild")
    if not state or not state.get("active"):
        return
    stop_builder_group(runtime, state)
    before = set(state["containersBefore"])
    for container in runtime.command(
        "signed-containers", ["docker", "ps", "-aq", "--no-trunc"]
    ).split():
        if container in before:
            continue
        # Raw inspection: builder containers are deliberately outside the ledger.
        value = json.loads(runtime.command(f"signed-inspect-{container[:12]}", ["docker", "inspect", container]))[0]
        if any(key.startswith(LABEL_KEY_PREFIX) for key in (value["Config"].get("Labels") or {})):
            continue  # ledger-owned cohort containers are handled by the ledger
        if value["Config"]["Image"] != runtime.mic:
            raise RuntimeError(f"Foreign container appeared during the signed build: {container[:12]}")
        runtime.command(f"signed-reap-{container[:12]}", ["docker", "rm", "-f", container])
        state.setdefault("reaped", []).append(container)
    runtime.command(
        "signed-owner",
        ["sudo", "-n", "chown", "-R", "-h", f"{os.getuid()}:{os.getgid()}", "--", *state["paths"]],
    )
    state["active"] = False
    runtime.persist()


def build_signed_cosis(runtime, checkout, output, kinds):
    """Build each signed COSI pair with the stock builder; keys stay in owned TMPDIR."""
    missing = [tool for tool in SIGNING_TOOLS if not shutil.which(tool, path=runtime.env["PATH"])]
    if missing:
        raise RuntimeError(f"Approved signing prerequisites missing: {missing}")
    runtime.command("signed-python-modules", ["python3", "-c", "import yaml, cryptography"], cwd=checkout)
    result = runtime.result
    metadata = {}
    for kind in kinds:
        image, _, _ = SIGNED_COSIS[kind]
        kind_dir = output / ("signed-" + kind)
        kind_dir.mkdir(mode=0o700)
        pid_file = Path(runtime.env["TMPDIR"]) / f"signed-build-{kind}.pgid"
        result["signedBuild"] = {
            "active": True,
            "kind": kind,
            "pidFile": str(pid_file),
            "containersBefore": runtime.command(
                "signed-containers-before", ["docker", "ps", "-aq", "--no-trunc"]
            ).split(),
            "paths": [str(kind_dir), str(checkout / "tests/images" / SIGNED_RECIPE), runtime.env["TMPDIR"]],
        }
        runtime.persist()
        try:
            # Own session, so the builder's descendants (docker CLI, signing tools,
            # sudo) share one process group that cleanup can stop as a whole.
            runtime.command(
                f"signed-build-{kind}",
                ["setsid", "--wait", "sh", "-c", 'echo $$ >"$1"; shift; exec "$@"', "sh", str(pid_file),
                 "timeout", "-k", "60", str(SIGNED_BUILD_SECONDS),
                 "python3", "./tests/images/testimages.py", "build", image,
                 "--output-dir", str(kind_dir), "--no-download", "--clones", "2",
                 "--container", runtime.mic],
                cwd=checkout,
                timeout=SIGNED_BUILD_SECONDS + 180,
            )
        finally:
            signed_cleanup(runtime)
        expected = {f"{image}_0.cosi", f"{image}_1.cosi", "ca_cert.pem"}
        produced = {path.name for path in kind_dir.iterdir()}
        if produced != expected:
            raise RuntimeError(f"Stock signed build output differs: {sorted(produced)}")
        cert = kind_dir / "ca_cert.pem"
        if not public_certificate(cert.read_text()):
            raise RuntimeError("ca_cert.pem is not exactly one bare public certificate")
        result.setdefault("signingCerts", {})[kind] = {"path": str(cert), "sha256": public_bases.sha256(cert)}
        for index in (0, 1):
            path = kind_dir / f"{image}_{index}.cosi"
            item = runtime.read_cosi(path)
            result["images"][path.name] = {
                "path": str(path),
                "bytes": path.stat().st_size,
                "sha256": public_bases.sha256(path),
                "base": "baremetal.vhdx",
                "kind": kind,
                "builder": "testimages.py build (stock signed pipeline)",
                "metadata": item,
            }
            metadata.setdefault(kind, []).append(item)
        runtime.persist()
    return metadata


def is_iso9660(path):
    with path.open("rb") as stream:
        stream.seek(0x8001)
        return stream.read(5) == b"CD001"


def build_azl_installer(runtime, checkout, output, cosi, liveinstaller):
    """Build the attended azl-installer ISO as azl-installer.yml does.

    The pipeline moves the first trident-testimage COSI and liveinstaller into
    the recipe's untracked iso/ slots, then runs the stock builder; the
    Makefile rule instead requires ADO-downloaded regular.cosi (I12).
    """
    recipe = checkout / AZL_INSTALLER_RECIPE
    staged = {}
    for source, slot in ((cosi, "iso/images/trident-testimage.cosi"), (liveinstaller, "iso/bin/liveinstaller")):
        target = recipe / slot
        if target.exists() or target.is_symlink():
            raise RuntimeError(f"Stock ISO input slot already populated: {slot}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        staged[slot] = public_bases.sha256(target)
        if staged[slot] != public_bases.sha256(source):
            raise RuntimeError(f"Staged ISO input differs from its source: {slot}")
    (recipe / "iso/bin/liveinstaller").chmod(0o755)
    output.mkdir(mode=0o700)
    pid_file = Path(runtime.env["TMPDIR"]) / "azl-installer-build.pgid"
    runtime.result["signedBuild"] = {
        "active": True,
        "kind": "azl-installer",
        "pidFile": str(pid_file),
        "containersBefore": runtime.command(
            "azl-installer-containers-before", ["docker", "ps", "-aq", "--no-trunc"]
        ).split(),
        "paths": [str(output), str(recipe), runtime.env["TMPDIR"]],
    }
    runtime.persist()
    try:
        runtime.command(
            "azl-installer-build",
            ["setsid", "--wait", "sh", "-c", 'echo $$ >"$1"; shift; exec "$@"', "sh", str(pid_file),
             "timeout", "-k", "60", str(AZL_INSTALLER_BUILD_SECONDS),
             "python3", "./tests/images/testimages.py", "build", "azl-installer",
             "--output-dir", str(output), "--no-download", "--container", runtime.mic],
            cwd=checkout,
            timeout=AZL_INSTALLER_BUILD_SECONDS + 180,
        )
    finally:
        signed_cleanup(runtime)
    iso = output / "azl-installer.iso"
    if sorted(path.name for path in output.iterdir()) != [iso.name] or not is_iso9660(iso):
        raise RuntimeError("Stock azl-installer build did not produce exactly one ISO9660 image")
    return {"staged": staged, "path": str(iso), "bytes": iso.stat().st_size, "sha256": public_bases.sha256(iso)}


def build(runtime):
    root, result, ledger = runtime.root, runtime.result, runtime.ledger
    checkout = root / "work" / "candidate"
    result["phase"] = "stock-public-inputs"
    runtime.persist()

    def stage_command(name, argv):
        output = runtime.command("public-input-" + name, argv)
        path = runtime.reports / (name + ".log")
        with path.open("x") as stream:
            stream.write(output)
        result.setdefault("stagingLogSha256", {})[path.name] = common.digest(path)
        runtime.persist()

    public_bases.stage_bases(
        root, runtime.reports, stage_command, result, runtime.persist, ubuntu=False
    )
    runtime.command(
        "public-checkout",
        [
            "git",
            "clone",
            "--no-checkout",
            "--no-hardlinks",
            "--single-branch",
            str(runtime.source),
            str(checkout),
        ],
    )
    runtime.command(
        "public-checkout-candidate",
        ["git", "-C", str(checkout), "checkout", "--detach", common.CANDIDATE],
    )
    if (
        runtime.command(
            "public-checkout-head", ["git", "-C", str(checkout), "rev-parse", "HEAD"]
        ).strip()
        != common.CANDIDATE
    ):
        raise RuntimeError("Private checkout did not retain the frozen candidate")
    (root / "artifacts").rename(checkout / "artifacts")
    result["inputRelocation"] = {
        "from": str(root / "artifacts"),
        "to": str(checkout / "artifacts"),
        "reason": "Same owned DATA device; stock recipe paths, no download fallback",
    }
    for item in result["inputs"].values():
        old = item.get("targets", [item.get("target")])
        relocated = []
        for path in old:
            destination = checkout / "artifacts" / Path(path).name
            if (
                destination.stat().st_size != item["bytes"]
                or public_bases.sha256(destination) != item["sha256"]
            ):
                raise RuntimeError("Public input changed during owned relocation")
            relocated.append(str(destination))
        item["stagingTargets"] = old
        if "targets" in item:
            item["targets"] = relocated
        else:
            item["target"] = relocated[0]

    cohort = result.get("cohort", DEFAULT_COHORT)
    builds = recipes_for(cohort)
    recipe_dirs = sorted(
        {name for name, *_ in builds} | ({SIGNED_RECIPE} if cohort.get("signedCosis") else set())
    )

    def recipes():
        # Tracked files only: the stock signed builder leaves its own scratch
        # (.config_<id>.yaml) beside the recipe, which is not a recipe change.
        # Newline listing (quotePath off) keeps the logged receipt text-only for publication.
        listed = runtime.command(
            "public-recipe-files",
            ["git", "-C", str(checkout), "-c", "core.quotePath=false", "ls-files", "--",
             *[f"tests/images/{name}" for name in recipe_dirs]],
        ).splitlines()
        return {name: common.digest(checkout / name) for name in listed if name}

    result["recipes"] = recipes()
    runtime.command(
        "public-cargo-configuration",
        ["make", "-C", str(checkout), "OVERRIDE_RUST_FEED=true", ".cargo/config"],
    )
    cargo = checkout / ".cargo/config"
    if re.search(r"^\s*replace-with\s*=", cargo.read_text(), re.M):
        raise RuntimeError("Private checkout did not select existing public Cargo mode")
    result["publicCargoConfigSha256"] = common.digest(cargo)
    runtime.command("public-core-pull", ["docker", "pull", CORE + ":3.0"])
    core = image_identity(runtime, CORE + ":3.0")
    digests = [
        value
        for value in core["RepoDigests"]
        if re.fullmatch(re.escape(CORE) + r"@sha256:[0-9a-f]{64}", value)
    ]
    if len(digests) != 1:
        raise RuntimeError("Public core digest is not singular")
    result["builderBase"] = {"reference": digests[0], "id": core["Id"]}
    owner = ledger["owner"]
    builder_tag, packager_tag = (
        "trident-public-builder:" + owner,
        "trident-public-packager:" + owner,
    )
    version = runtime.command(
        "public-candidate-version",
        ["python3", str(checkout / "scripts/get-version.py")],
        cwd=checkout,
    ).strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise RuntimeError("Candidate RPM version is not canonical")
    release = f"dev.{os.environ['GITHUB_RUN_ID']}.v{common.CANDIDATE[:12]}.azl3"
    result.update(rpmVersion=version, rpmRelease=release, phase="stock-candidate-build")
    runtime.persist()
    ledger["buildPending"] = "public-builder-build"
    runtime.persist()
    runtime.command(
        "public-builder-build",
        [
            "docker",
            "build",
            "--tag",
            builder_tag,
            "--build-arg",
            f"AZL_IMAGE={digests[0]}",
            "--label",
            "io.trident.source-revision=" + common.CANDIDATE,
            "-f",
            "packaging/docker/Dockerfile.azl-builder",
            ".",
        ],
        cwd=checkout,
    )
    ledger.pop("buildPending")
    runtime.persist()
    builder = image_identity(runtime, builder_tag)
    if (
        builder["RootFS"]["Layers"][: len(core["RootFS"]["Layers"])]
        != core["RootFS"]["Layers"]
        or builder["Config"]["Labels"].get("io.trident.source-revision")
        != common.CANDIDATE
    ):
        raise RuntimeError("Public builder has unexpected source/base ancestry")
    result["builder"] = builder
    private = checkout / ".agent"
    for child in ("home", "cargo", "tmp"):
        (private / child).mkdir(mode=0o700, parents=True)
    build_expected = {
        "image": builder["Id"],
        "imageId": builder["Id"],
        "entrypoint": ["/usr/bin/cargo"],
        "user": f"{os.getuid()}:{os.getgid()}",
        "network": "bridge",
        "privileged": False,
        "readonly": True,
        "mounts": [(str(checkout), "/work", True)],
        "workdir": "/work",
        "environment": {
            "HOME": "/work/.agent/home",
            "CARGO_HOME": "/work/.agent/cargo",
            "TMPDIR": "/work/.agent/tmp",
            "CARGO_BUILD_JOBS": "4",
            "TRIDENT_VERSION": f"{version}-{release}",
        },
    }
    container, actual = run_container(
        runtime, "public-cargo-version", build_expected, ["--version", "--verbose"]
    )
    result["actualCargoVersion"] = actual
    remove_completed(runtime, "public-cargo-version", container)
    container, actual = run_container(
        runtime,
        "public-rustc-version",
        {**build_expected, "entrypoint": ["/usr/bin/rustc"]},
        ["--version", "--verbose"],
    )
    result["actualRustcVersion"] = actual
    remove_completed(runtime, "public-rustc-version", container)
    container, _ = run_container(
        runtime,
        "public-cargo-build",
        build_expected,
        [
            "build",
            "--locked",
            "--release",
            "--target-dir",
            "target/azl3",
            "--features",
            "dangerous-options,grpc-preview",
            "-p",
            "trident",
            "-p",
            "trident-acl-agent",
            "-p",
            "installer",
        ],
    )
    remove_completed(runtime, "public-cargo-build", container)
    (checkout / "bin").mkdir(exist_ok=True)
    result["binaries"] = {}
    for name in ("trident", "trident-acl-agent", "trident-installer"):
        path = checkout / "target/azl3/release" / name
        with path.open("rb") as stream:
            header = stream.read(20)
        if header[:5] != b"\x7fELF\x02" or header[18:20] != b"\x3e\x00":
            raise RuntimeError("Candidate binary is not an amd64 ELF")
        packaged = checkout / "bin" / name
        shutil.copyfile(path, packaged)
        packaged.chmod(0o755)
        result["binaries"][name] = public_bases.sha256(path)
    if image_identity(runtime, builder_tag)["Id"] != builder["Id"]:
        raise RuntimeError("Builder tag changed before packaging")
    ledger["buildPending"] = "public-packager-build"
    runtime.persist()
    runtime.command(
        "public-packager-build",
        [
            "docker",
            "build",
            "--tag",
            packager_tag,
            "--build-arg",
            f"AZL_IMAGE={builder_tag}",
            "--build-arg",
            f"TRIDENT_VERSION={version}-{release}",
            "--build-arg",
            f"RPM_VER={version}",
            "--build-arg",
            f"RPM_REL={release}",
            "-f",
            "packaging/docker/Dockerfile.azl",
            ".",
        ],
        cwd=checkout,
    )
    ledger.pop("buildPending")
    runtime.persist()
    packager = image_identity(runtime, packager_tag)
    if (
        image_identity(runtime, builder_tag)["Id"] != builder["Id"]
        or packager["RootFS"]["Layers"][: len(builder["RootFS"]["Layers"])]
        != builder["RootFS"]["Layers"]
    ):
        raise RuntimeError("Packager no longer derives from exact public builder")
    result["packager"] = packager
    package_expected = {
        **build_expected,
        "image": packager["Id"],
        "imageId": packager["Id"],
        "entrypoint": ["/bin/true"],
        "network": "none",
        "mounts": [],
        "environment": {},
        "workdir": "/work",
    }
    package = runtime.create(
        "public-rpm-copy",
        container_arguments(runtime, "public-rpm-copy", package_expected, []),
    )
    archive = checkout / "bin/trident-rpms.tar.gz"
    copy_output(runtime, package, "/work/trident-rpms.tar.gz", archive, MAX_RPM_ARCHIVE)
    result["rpms"] = extract_rpms(archive, checkout / "bin/RPMS")
    remove_completed(runtime, "public-rpm-copy", package)
    result["phase"] = "stock-image-build"
    output = root / "cohort"
    output.mkdir(mode=0o700)
    result["images"] = {}
    metadata = {}
    for index, (name, config_file, base, filename, image_format, build_kind) in enumerate(
        builds
    ):
        config = checkout / "tests/images" / name
        if build_kind.startswith("vm-") and not (root / "vm-config").exists():
            result["vmConfig"] = vm_config(runtime, config, root / "vm-config")
        if build_kind.startswith("vm-"):
            config = root / "vm-config"
        if build_kind == "installer-overlay":
            generated = root / "installer-console-config"
            result["installerConsoleConfig"] = installer_debug_config(config, generated)
            config = generated
            runtime.persist()
        expected = {
            "image": runtime.mic,
            "imageId": ledger["imageId"],
            "entrypoint": ledger["entrypoint"],
            "user": ledger["imageUser"],
            "network": "bridge",
            "privileged": True,
            "readonly": False,
            "mounts": [
                (str(config), "/inputs/config", False),
                (
                    str(checkout / "artifacts" / base),
                    "/inputs/base.vhdx",
                    False,
                ),
                ("/dev", "/dev", True),
            ],
        }
        kind = f"public-image-{index}"
        container = runtime.create(
            kind,
            container_arguments(
                runtime,
                kind,
                expected,
                [
                    "--config-file",
                    "/inputs/config/" + config_file,
                    "--log-level",
                    "debug",
                    "--build-dir",
                    "/tmp/build",
                    "--image-file",
                    "/inputs/base.vhdx",
                    "--output-image-format",
                    image_format,
                    "--output-image-file",
                    "/tmp/" + filename,
                    "--rpm-source",
                    "/rpms",
                ],
            ),
        )
        runtime.command(
            kind + "-copy-rpms",
            ["docker", "cp", str(checkout / "bin/RPMS"), container + ":/rpms"],
        )
        runtime.command(kind + "-start", ["docker", "start", "-a", container])
        value = runtime.inspect(container)
        if value["State"]["Running"] or value["State"]["ExitCode"] != 0:
            raise RuntimeError("Stock MIC customization failed")
        if build_kind == "installer-overlay":
            verify_installer_policy(runtime, container)
        destination = output / filename
        copy_output(runtime, container, "/tmp/" + filename, destination, MAX_IMAGE)
        result["images"][filename] = {
            "path": str(destination),
            "bytes": destination.stat().st_size,
            "sha256": public_bases.sha256(destination),
            "base": base,
            "kind": build_kind,
        }
        if image_format == "qcow2":
            with destination.open("rb") as stream:
                if stream.read(4) != b"QFI\xfb":
                    raise RuntimeError("VM base output is not a QCOW2 image")
        elif image_format == "cosi":
            item = runtime.read_cosi(destination)
            result["images"][filename]["metadata"] = item
            metadata.setdefault(build_kind, []).append(item)
        else:
            with destination.open("rb") as stream:
                stream.seek(0x8001)
                if stream.read(5) != b"CD001":
                    raise RuntimeError("Stock installer output is not an ISO9660 image")
        remove_completed(runtime, kind, container)
        runtime.persist()
    if cohort.get("signedCosis"):
        signed = build_signed_cosis(runtime, checkout, output, cohort["signedCosis"])
        for kind in cohort["signedCosis"]:
            verify_clones(signed.get(kind, []), version, release, host_rpm=SIGNED_COSIS[kind][2])
    for cosi_kind in cohort["cosis"]:
        verify_clones(
            metadata.get(cosi_kind, []), version, release, host_rpm=COSIS[cosi_kind][4]
        )
    for flavor in cohort.get("vm", []):
        verify_clones(metadata.get(f"vm-{flavor}-update", []), version, release)
    if cohort["containerArchive"]:
        build_container_archive(runtime, checkout, output, digests[0], version, release)
    if (
        recipes() != result["recipes"]
        or common.digest(cargo) != result["publicCargoConfigSha256"]
        or runtime.command(
            "public-checkout-final-status",
            [
                "git",
                "-C",
                str(checkout),
                "status",
                "--porcelain",
                "--untracked-files=no",
            ],
        ).strip()
    ):
        raise RuntimeError("Stock recipes or private tracked source changed")
    result["stockRecipeBytesUnchanged"] = True
    overlay = cohort["installer"] == "overlay"
    result["stockRecipes"] = (
        "Unmodified configs; installer uses pinned minimal-os, COSIs use pinned baremetal"
        if overlay
        else "Unmodified stock configs on pinned public bases; no private installer overlay"
    )
    result["wrapperDifferences"] = [
        "No host-root bind; exact readonly config/base binds and original privileged /dev access",
        "Writable RPM source, scratch and output inside exact owned MIC container layer",
        "Public core resolves once; private nonroot Cargo cache refetches public dependencies",
        "Only validated outputs copied into private DATA, never image payload upload",
    ]
    if overlay:
        result["wrapperDifferences"] += [
            "Installer base alone is minimal-os 3.0.20261116; policy log gate before Storm",
            "Private installer config copy adds three console-journal arguments and modules-load=virtio_net",
            "Private installer config adds only root-owned 0644 99-karhu-test-dhcp.network via inline additionalFiles",
            "Private installer config adds only the cryptsetup package after selinux-policy-devel",
        ]
    if cohort.get("signedCosis"):
        result["wrapperDifferences"].append(
            "Signed usr-verity COSIs built by the candidate's testimages.py build (stock sign.py signing, "
            "--clones 2) with the pinned IC; CA/NSS material only in owned TMPDIR, ca_cert.pem public"
        )
    if cohort["containerArchive"]:
        result["wrapperDifferences"].append(
            "Runtime image built from candidate Dockerfile.runtime with the pinned public core digest"
        )
    result["cohortStatus"] = "PASS"
    runtime.persist()
