"""One base_vm-host discriminator; no product/image builds or identity changes."""

import argparse
from collections import Counter
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import urllib.request
import xml.etree.ElementTree as ET

import coverage_replay as replay
import host_devices
import host_metadata
import source_only as common
from ubuntu_input import save

ADO_SOURCE = "77ed0013b402620438c3d9d30042d256dbd3c6ac"
BUILD = 1279999
NAMESPACE = "trident-e2e-base_vm-host"
UMI = "e2fd61e6-b160-4f02-a5ac-3d949a4fe01d"
ORG = "https://dev.azure.com/mariner-org"
FEED_PROJECT = "36d030d6-1d99-4ebd-878b-09af1f4f722f"
FEED_VERSION = "3.0.20261116"
ROOT_FREE = 20 * 1024**3
FIRMWARE_ROOT = Path("/usr/share/OVMF")
PACKAGES = (
    "bridge-utils",
    "virt-manager",
    "qemu-efi",
    "qemu-kvm",
    "libvirt-daemon-system",
    "libvirt-clients",
    "python3-libvirt",
    "ovmf",
    "openssl",
    "python3-netifaces",
    "python3-docker",
    "python3-bcrypt",
    "python3-jinja2",
    "zstd",
    "imagemagick",
    # Existing cloud-agent/setup-functional.sh host prerequisites, not new policy.
    "qemu-utils",
    "swtpm",
    "swtpm-tools",
    "xorriso",
    "python3-pip",
)
TOOLS = {
    "virsh": ["--version"],
    "qemu-system-x86_64": ["--version"],
    "qemu-img": ["--version"],
    "swtpm": ["--version"],
    "swtpm_setup": ["--version"],
    "virt-install": ["--version"],
    "xorrisofs": ["--version"],
    "zstd": ["--version"],
    "convert": ["--version"],
    "openssl": ["version"],
}
PINS = {
    "go-tools": {
        "miniproxy": (
            4536664,
            "44d82f149be23467f6dbf3f08cd64836272bf106d8dae38b3a201f1db43db55e",
        ),
        "mkcosi": (
            18803725,
            "d2e8225f88b089a77cf6df123b72d7f7e35ae8c4528314b075ad6e5ca618823c",
        ),
        "netlaunch": (
            32740955,
            "871f4ab1b86ebc2719e6d3f970afc6f8170b0ab5dc5eb2cc1760c6b86d420e53",
        ),
        "netlisten": (
            22073054,
            "7a8ff7fec3a22dfe18f1ce99df0f7cac0b5a3ce06a00d6b1b9785d4dead7a545",
        ),
        "rcp-agent": (
            12411241,
            "050647f3cde22b407e0eeab447c589c166e113f91a49c3a3fcda612417220462",
        ),
        "storm-trident": (
            61808276,
            "71e995357107176111da82575e35d590575bf2600b02dfc6d43a4f976a9415a8",
        ),
        "virtdeploy": (
            27808335,
            "ad7545058be47e164d3879a85bbfc449273c60f317eab8ac669462c7451aa3ba",
        ),
    },
    "trident-installer": {
        "trident-installer.iso": (
            262889472,
            "1ee17d43dd97786961d0826a9bb1fe588e18af85d04b533d97b2bd35c6904c9a",
        ),
    },
    "trident-testimage": {
        "trident-testimage_0.cosi": (
            176872448,
            "da4d8972961cc2cbf3b17726d2f0caf0304d39ad8b9b6fc544d02a5bcb8d014c",
        ),
        "trident-testimage_1.cosi": (
            176999936,
            "1eefc78fdc22eda7b1d25148877590c8521b1313744562f0c1beee7a4da9cc11",
        ),
    },
    "trident-usrverity-testimage": {
        "ca_cert.pem": (
            1335,
            "ac14824787e520bbe0cd04c3d3814007361b34f0e551cc62c8130b76ceed41db",
        ),
    },
}
EXPECTED = (
    "install-vm-deps",
    "prepare-hc",
    "prepare-test-images",
    "setup-test-host",
    "install-os",
    "check-trident-ssh",
    "validate-install",
    "validate-host-diagnostics",
    "collect-container-logs",
    "capture-install-screenshot",
    "collect-install-boot-metrics",
    "ab-update-1-sync-hc",
    "ab-update-1-update-hc",
    "ab-update-1-upload-new-hc",
    "ab-update-1-ab-update",
    "validate-ab-update-1",
    "collect-ab-update-boot-metrics",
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


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def verify(path, pin):
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or (metadata.st_size, digest(path)) != tuple(
        pin
    ):
        raise RuntimeError(f"Original ADO artifact identity differs: {path.name}")
    return {"bytes": metadata.st_size, "sha256": pin[1]}


def junit(path):
    cases = ET.parse(path).findall(".//testcase")
    rows = [
        {
            "name": case.get("name"),
            "status": (
                "FAIL"
                if case.find("failure") is not None or case.find("error") is not None
                else "SKIP" if case.find("skipped") is not None else "PASS"
            ),
        }
        for case in cases
    ]
    counts = dict(Counter(row["status"] for row in rows))
    return {
        "cases": rows,
        "counts": counts,
        "complete": Counter(row["name"] for row in rows) == Counter(EXPECTED),
        "status": (
            "PASS"
            if Counter(row["name"] for row in rows) == Counter(EXPECTED)
            and counts == {"PASS": 35, "SKIP": 1}
            and next(row for row in rows if row["name"] == "collect-container-logs")[
                "status"
            ]
            == "SKIP"
            else "FAIL"
        ),
    }


def scenario_command(work, reports):
    return [
        str(work / "bin/storm-trident"),
        "run",
        "base_vm-host",
        "-o",
        str(reports / "storm"),
        "-j",
        str(reports / "storm-e2e.junit.xml"),
        "--",
        "--pipeline-run",
        "--iso",
        str(reports / "trident-installer.iso"),
        "--signing-cert",
        str(work / "ca_cert.pem"),
        "--sysext-acr",
        "maritimusdev",
        "--oci-image-url",
        "",
        "--sysext-repo",
        "",
        "--sysext-tag",
        ".1",
        "--sysext-file",
        str(work / "test-sysext-1.raw"),
    ]


def publish(reports):
    """Project bounded text evidence only; never upload the runtime tree."""
    summary = reports / "summary.json"
    if summary.is_symlink() or summary.stat().st_size > 2 * 1024**2:
        raise RuntimeError("Publication summary identity/size rejected")
    result = json.loads(summary.read_text())
    destination = reports / "published"
    destination.mkdir(mode=0o700)
    selected = {
        "summary.json",
        "tooling-allocation.json",
        "before-mountinfo.txt",
        "cleanup-mountinfo.txt",
        "alwaysCleanup-mountinfo.txt",
        f"{NAMESPACE}-pool.xml",
        f"{NAMESPACE}-nvram-pool.xml",
    }
    for record in result["commands"].values():
        name = record["log"]
        if Path(name).name != name or not name.endswith(".log"):
            raise RuntimeError("Command log publication path rejected")
        selected.add(name)
    if len(selected) > 200:
        raise RuntimeError("Publication exceeds bounded evidence file count")
    manifest = {
        "policy": "Only projected bounded text; no ADO images, guest disks, binaries or archives",
        "files": {},
    }
    for name in sorted(selected):
        source = reports / name
        if not source.exists():
            continue
        metadata = source.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise RuntimeError("Publication source must be an owned regular file")
        limit = 2 * 1024**2 if name == "summary.json" else 256 * 1024
        with source.open("rb") as stream:
            data = stream.read(limit)
            if metadata.st_size > limit:
                stream.seek(-limit // 2, os.SEEK_END)
                data = (
                    data[: limit // 2]
                    + b"\n[TRUNCATED; original size and SHA256 in publication-manifest.json]\n"
                    + stream.read(limit // 2)
                )
        # All selected producers emit text. Refuse a binary even under a log name.
        if b"\x00" in data:
            raise RuntimeError("Binary publication source rejected")
        # A byte-boundary truncation can bisect a valid UTF-8 log character.
        data = data.decode(
            "utf-8", errors="replace" if metadata.st_size > limit else "strict"
        ).encode("utf-8")
        (destination / name).write_bytes(data)
        manifest["files"][name] = {
            "originalBytes": metadata.st_size,
            "originalSha256": digest(source),
            "publishedBytes": len(data),
            "truncated": metadata.st_size > limit,
        }
    junit_path = reports / "storm-e2e.junit.xml"
    if junit_path.exists():
        if junit_path.is_symlink() or junit_path.stat().st_size > 8 * 1024**2:
            raise RuntimeError("Raw JUnit exceeds publication parsing bound")
        tree = ET.Element("testsuites")
        suite = ET.SubElement(tree, "testsuite", name="base_vm-host")
        rows = ET.parse(junit_path).findall(".//testcase")
        if len(rows) > 64:
            raise RuntimeError("JUnit exceeds original scenario case bound")
        for case in rows:
            output = ET.SubElement(
                suite,
                "testcase",
                {
                    key: value[:512]
                    for key, value in case.attrib.items()
                    if key in ("name", "classname", "time")
                },
            )
            for kind in ("failure", "error", "skipped"):
                node = case.find(kind)
                if node is not None:
                    child = ET.SubElement(output, kind)
                    child.set("message", node.get("message", "")[:4096])
                    child.text = (node.text or "")[:4096]
        (destination / junit_path.name).write_bytes(ET.tostring(tree))
        manifest["files"][junit_path.name] = {
            "originalBytes": junit_path.stat().st_size,
            "originalSha256": digest(junit_path),
            "projection": "Case identity/status/time and bounded failure/skip text; system-out removed",
        }
    save(destination / "publication-manifest.json", manifest)


class Driver:
    def __init__(self, source, reports, cleanup_only=False):
        self.source, self.reports = source, reports
        self.path = reports / "summary.json"
        self.result = (
            json.loads(self.path.read_text())
            if cleanup_only
            else {
                "status": "NOT-RUN",
                "control": os.environ["GITHUB_SHA"],
                "candidate": common.CANDIDATE,
                "adoBuild": BUILD,
                "adoSource": ADO_SOURCE,
                "phase": "initializing",
                "commands": {},
                "scope": "One original ADO base_vm-host CI discriminator, not candidate certification",
            }
        )
        if (
            self.result["control"] != os.environ["GITHUB_SHA"]
            or self.result["candidate"] != common.CANDIDATE
            or self.result["adoSource"] != ADO_SOURCE
        ):
            raise RuntimeError("Retained discriminator context identity differs")
        self.root = common.tooling_root()
        self.work = self.root / "work"
        self.env = {
            key: os.environ[key]
            for key in (
                "PATH",
                "RUNNER_TEMP",
                "GITHUB_RUN_ID",
                "GITHUB_RUN_ATTEMPT",
                "GITHUB_SHA",
            )
        }
        self.env.update(
            LANG="C", LC_ALL="C", LIBVIRT_DEFAULT_URI="qemu:///system", TEST_RING="ci"
        )

    def persist(self):
        save(self.path, self.result)

    def isolated(self, env):
        env = common.isolated_environment(self.root, env)
        env.update(
            AZURE_CONFIG_DIR=str(self.root / "azure"),
            AZURE_EXTENSION_DIR=str(self.root / "azure-extensions"),
            AZURE_CORE_COLLECT_TELEMETRY="no",
            AZURE_EXTENSION_USE_DYNAMIC_INSTALL="no",
            PIP_NO_CACHE_DIR="1",
            PYTHONDONTWRITEBYTECODE="1",
        )
        return env

    def command(self, name, args, *, required=True):
        record = common.run(
            self.work if self.work.exists() else self.source,
            self.reports,
            name,
            list(map(str, args)),
            self.env,
        )
        self.result["commands"][name] = record
        self.persist()
        if required and record["status"] != "PASS":
            raise RuntimeError(f"{name} {record['status']}; see retained log")
        return (self.reports / f"{name}.log").read_text()

    def functional(self):
        spec = importlib.util.spec_from_file_location(
            "functional", self.source / "scripts/cloud-agent/run-functional.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.ROOT = self.work

        # Use the actual candidate helper with the original ADO cleanup binary.
        def command(*args, capture=False, capture_errors=False):
            output = self.command(f"resource-{len(self.result['commands'])}", args)
            return output.strip() if capture else None

        module.command = command
        return module

    def devices(self, label):
        text = Path("/proc/self/mountinfo").read_text()
        (self.reports / f"{label}-mountinfo.txt").write_text(text)
        loops = json.loads(
            self.command(
                f"{label}-loops",
                [
                    "losetup",
                    "--json",
                    "--list",
                    "--output",
                    "NAME,BACK-FILE,RO,AUTOCLEAR",
                ],
            )
        )["loopdevices"]
        return {"mounts": host_devices.mountinfo(text), "loops": loops}

    def metadata(self, label):
        values = {
            "kernel": platform.uname()._asdict(),
            "image": host_metadata.image_reference(),
            "executables": {},
            "firmware": {},
        }
        for tool, args in TOOLS.items():
            executable = shutil.which(tool, path=self.env["PATH"])
            values["executables"][tool] = {"path": executable}
            if executable:
                values["executables"][tool].update(
                    sha256=digest(Path(executable)),
                    version=self.command(
                        f"{label}-{tool}", [executable, *args], required=False
                    ),
                )
        firmware_version = self.command(
            f"{label}-sudo-firmware",
            [
                "sudo",
                "-n",
                "python3",
                "-c",
                "from importlib.metadata import version; print(version('virt-firmware'))",
            ],
            required=False,
        ).strip()
        firmware_path = self.command(
            f"{label}-sudo-firmware-path",
            ["sudo", "-n", "sh", "-c", "command -v virt-fw-vars"],
            required=False,
        ).strip()
        help_text = self.command(
            f"{label}-sudo-firmware-help",
            ["sudo", "-n", "virt-fw-vars", "--help"],
            required=False,
        )
        values["sudoFirmware"] = {
            "version": firmware_version,
            "path": firmware_path,
            "requiredFlags": all(
                flag in help_text
                for flag in ("--inplace", "--set-boot-uri", "--set-true")
            ),
        }
        if firmware_path and Path(firmware_path).is_file():
            values["sudoFirmware"].update(
                sha256=digest(Path(firmware_path)),
                uid=Path(firmware_path).stat().st_uid,
            )
        values["packages"] = self.command(
            f"{label}-packages",
            ["dpkg-query", "-W", "-f=${binary:Package}\\t${Version}\\n", *PACKAGES],
            required=False,
        )
        for filename in ("OVMF_CODE_4M.ms.fd", "OVMF_VARS_4M.ms.fd"):
            path = FIRMWARE_ROOT / filename
            values["firmware"][str(path)] = (
                {"bytes": path.stat().st_size, "sha256": digest(path)}
                if path.is_file()
                else {"status": "MISSING"}
            )
        self.result[label] = values
        self.persist()
        return values

    def access(self):
        self.command(
            "identity-umi-login",
            [
                "az",
                "login",
                "--identity",
                "--client-id",
                UMI,
                "--allow-no-subscriptions",
                "--output",
                "none",
                "--only-show-errors",
            ],
        )
        # Never route a bearer token into a retained command record or subprocess argv.
        token = subprocess.check_output(
            [
                "az",
                "account",
                "get-access-token",
                "--resource",
                "499b84ac-1321-427f-aa17-267ca6975798",
                "--query",
                "accessToken",
                "--output",
                "tsv",
                "--only-show-errors",
            ],
            cwd=self.work,
            env=self.env,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if not token or any(char.isspace() for char in token):
            raise RuntimeError("UMI token acquisition returned no single token")
        packages = {}
        for name in ("baremetal_vhdx-3.0-stable", "qemu_guest_vhdx-3.0-stable"):
            url = (
                f"https://feeds.dev.azure.com/mariner-org/{FEED_PROJECT}"
                f"/_apis/packaging/feeds/AzureLinuxArtifacts/packages"
                f"?packageNameQuery={name}&includeAllVersions=true&api-version=7.1"
            )
            request = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {token}"}
            )
            # Package metadata endpoint is fixed; a redirect must not forward credentials.
            opener = urllib.request.build_opener(host_metadata.NoRedirects())
            with opener.open(request, timeout=60) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise RuntimeError("Feed metadata exceeds bounded response")
            rows = json.loads(raw)["value"]
            matches = [
                version
                for item in rows
                if item["name"] == name
                for version in item["versions"]
                if version["version"] == FEED_VERSION
            ]
            if len(matches) != 1:
                raise RuntimeError(f"Exact feed version not accessible: {name}")
            packages[name] = {
                key: matches[0][key]
                for key in ("id", "version", "normalizedVersion", "publishDate")
                if key in matches[0]
            }
        del token
        self.result["feedAccess"] = {
            "status": "PASS",
            "umi": UMI,
            "version": FEED_VERSION,
            "packages": packages,
            "scope": "Exact metadata only; not a new VHDX byte download",
        }
        self.persist()

    def inputs(self):
        self.command(
            "ado-extension",
            [
                "az",
                "extension",
                "add",
                "--name",
                "azure-devops",
                "--version",
                "1.0.2",
                "--yes",
                "--only-show-errors",
            ],
        )
        records = self.result["inputs"] = {}
        for artifact, files in PINS.items():
            directory = self.root / "downloads" / artifact
            self.command(
                f"download-{artifact}",
                [
                    "az",
                    "pipelines",
                    "runs",
                    "artifact",
                    "download",
                    "--org",
                    ORG,
                    "--project",
                    "ECF",
                    "--run-id",
                    str(BUILD),
                    "--artifact-name",
                    artifact,
                    "--path",
                    directory,
                    "--only-show-errors",
                ],
            )
            for name, pin in files.items():
                matches = list(directory.rglob(name))
                if len(matches) != 1:
                    raise RuntimeError(
                        f"Ambiguous/missing original artifact file: {name}"
                    )
                path = matches[0]
                if path.resolve(strict=True) != path or directory not in path.parents:
                    raise RuntimeError("Downloaded input contains a symlink")
                records[name] = {"artifact": artifact, **verify(path, pin)}
                if artifact == "go-tools":
                    target = self.work / "bin" / name
                elif name.endswith(".iso"):
                    # The libvirt QEMU UID needs a traversable original ISO path,
                    # never traverse the private credential/tooling root (0700).
                    target = self.reports / name
                elif name.endswith(".cosi"):
                    target = (
                        self.work
                        / "artifacts/test-image"
                        / (
                            "regular.cosi"
                            if name.endswith("_0.cosi")
                            else "regular_v2.cosi"
                        )
                    )
                else:
                    target = self.work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                verify(target, pin)
                if artifact == "go-tools":
                    target.chmod(0o755)
            self.persist()
        images = self.work / "artifacts/test-image"
        for source, target in (
            ("regular.cosi", "regular_v3.cosi"),
            ("regular_v2.cosi", "regular_v4.cosi"),
        ):
            os.link(images / source, images / target)

    def prepare_vm_host(self):
        self.command(
            "vm-host-packages",
            [
                "sudo",
                "-n",
                "env",
                "NEEDRESTART_MODE=a",
                "apt-get",
                "-y",
                "install",
                *PACKAGES,
            ],
        )
        self.command(
            "vm-host-firmware",
            [
                "sudo",
                "-n",
                "-E",
                "pip3",
                "install",
                "--retries",
                "5",
                "--timeout",
                "60",
                "virt-firmware==26.2",
            ],
        )
        username = self.command("job-user", ["id", "-un"]).strip()
        if not username or any(char.isspace() for char in username):
            raise RuntimeError("Cannot identify the current disposable-runner user")
        self.command(
            "vm-host-group", ["sudo", "-n", "usermod", "-aG", "libvirt", username]
        )
        directory = Path(self.env["HOME"]) / ".config/libvirt"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "libvirt.conf").write_text('uri_default = "qemu:///system"')
        override = self.root / "tmp/libvirt-socket-override.conf"
        override.write_text("[Socket]\nSocketMode=0666\n")
        self.command(
            "vm-host-override-directory",
            [
                "sudo",
                "-n",
                "mkdir",
                "-p",
                "/etc/systemd/system/libvirtd.socket.d",
            ],
        )
        self.command(
            "vm-host-override",
            [
                "sudo",
                "-n",
                "cp",
                str(override),
                "/etc/systemd/system/libvirtd.socket.d/mode.conf",
            ],
        )
        for verb, unit in (
            ("daemon-reload", None),
            ("stop", "libvirtd.service"),
            ("restart", "libvirtd.socket"),
            ("start", "libvirtd.service"),
        ):
            self.command(
                f"vm-host-{verb}",
                ["sudo", "-n", "systemctl", verb, *([unit] if unit else [])],
            )

    def execute(self):
        self.result["before"] = replay.state(self.source)
        self.persist()
        if (
            self.result["before"]["candidate"] != common.CANDIDATE
            or self.result["before"]["source"]
        ):
            raise RuntimeError("Expected clean immutable candidate")
        if (
            platform.system() != "Linux"
            or platform.machine() != "x86_64"
            or os.getuid() == 0
        ):
            raise RuntimeError(
                "Requires non-root Linux x64 on approved disposable 1ES pool"
            )
        if os.environ.get("APPROVED_DISPOSABLE_1ES") != "ado-parity-1279999":
            raise RuntimeError("Missing explicit disposable 1ES workflow contract")
        release = Path("/etc/os-release").read_text()
        if (
            "\nID=ubuntu\n" not in f"\n{release}"
            or '\nVERSION_ID="22.04"\n' not in f"\n{release}"
        ):
            raise RuntimeError("Pinned workflow requires existing Ubuntu22.04")
        missing = [
            name
            for name in ("az", "sudo", "findmnt", "losetup", "dpkg-query", "ip")
            if not shutil.which(name, path=self.env["PATH"])
        ]
        if missing:
            raise RuntimeError(f"Missing native prerequisites: {missing}")
        if not common.allocate_tooling(
            self.reports, self.env, self.result.setdefault("allocation", {"setup": {}})
        ):
            raise RuntimeError(
                f"Qualified private DATA allocation blocked: {self.result['allocation'].get('blocked')}"
            )
        self.env = self.isolated(self.env)
        self.result["phase"] = "access"
        self.persist()
        self.access()
        self.result["phase"] = "host-prerequisites"
        self.result["beforeDevices"] = self.devices("before")
        self.metadata("beforeSetupHost")
        self.result["rootFreeBytes"] = shutil.disk_usage("/").free
        mem = dict(
            line.split(":", 1)
            for line in Path("/proc/meminfo").read_text().splitlines()
        )
        self.result["availableMemoryKiB"] = int(mem["MemAvailable"].split()[0])
        self.persist()
        if (
            self.result["rootFreeBytes"] < ROOT_FREE
            or self.result["availableMemoryKiB"] < 14 * 1024**2
        ):
            raise RuntimeError(
                "Original root-disk pools need20GiB free and12GiB VM plus2GiB host headroom"
            )
        if not stat.S_ISCHR(Path("/dev/kvm").stat().st_mode):
            raise RuntimeError("Native KVM character device missing")
        self.command("sudo-availability", ["sudo", "-n", "true"])
        # This is the stock pipeline VM package/firmware setup, plus existing
        # cloud-agent TPM/ISO prerequisites, before recording a complete inventory.
        # Storm still runs its own install-vm-deps unchanged and is not root-run.
        self.prepare_vm_host()
        native = self.metadata("preflightHost")
        if (
            any(not entry["path"] for entry in native["executables"].values())
            or any(
                item.get("status") == "MISSING" for item in native["firmware"].values()
            )
            or self.result["commands"]["preflightHost-sudo-firmware"]["status"]
            != "PASS"
        ):
            raise RuntimeError("Aggregate native VM prerequisites remain incomplete")
        if (
            native["sudoFirmware"]["version"] != "26.2"
            or native["sudoFirmware"].get("uid") != 0
            or not native["sudoFirmware"]["requiredFlags"]
        ):
            raise RuntimeError(
                "Root-resolved virt-firmware26.2 identity/CLI contract differs"
            )
        if (
            native["image"]["status"] != "ok"
            or not native["image"]["immutable_version_available"]
        ):
            raise RuntimeError("Disposable 1ES IMDS image provenance unavailable")
        self.result["phase"] = "inputs"
        self.persist()
        self.inputs()
        self.command(
            "storm-help",
            [self.work / "bin/storm-trident", "run", "base_vm-host", "--", "--help"],
        )
        functional = self.functional()
        before = functional.inventory()
        fixture = functional.FunctionalRun(self.reports, NAMESPACE, before=before)
        fixture.prepare()
        # The unchanged binary uses this fixed CIDR. Reject overlaps; never
        # reinterpret the command using newer, unsupported network flags.
        routes = json.loads(
            self.command("routes", ["ip", "-j", "-4", "route", "show", "table", "all"])
        )
        network = ipaddress.ip_network("192.168.242.0/24")
        occupied = [
            ipaddress.ip_network(row["dst"], strict=False)
            for row in routes
            if row.get("dst") not in (None, "default")
        ]
        for name in before["network"]:
            xml = self.command(
                f"network-{name}",
                ["virsh", "-c", "qemu:///system", "net-dumpxml", name],
            )
            for address in ET.fromstring(xml).findall("ip"):
                if address.get("address") and address.get("netmask"):
                    occupied.append(
                        ipaddress.ip_network(
                            f"{address.get('address')}/{address.get('netmask')}",
                            strict=False,
                        )
                    )
        if any(
            item.version == network.version and item.overlaps(network)
            for item in occupied
        ):
            raise RuntimeError(
                "Original CI192.168.242/24 conflicts with existing host network"
            )
        self.result["guest"] = {"armed": True, "before": before, "namespace": NAMESPACE}
        self.result["phase"] = "scenario"
        self.persist()
        self.command(
            "scenario", scenario_command(self.work, self.reports), required=False
        )
        path = self.reports / "storm-e2e.junit.xml"
        self.result["junit"] = (
            junit(path)
            if path.is_file()
            else {"status": "FAIL", "reason": "Missing JUnit"}
        )
        self.result["scenarioStatus"] = self.result["status"] = (
            "PASS"
            if self.result["junit"]["status"] == "PASS"
            and self.result["commands"]["scenario"]["status"] == "PASS"
            else "FAIL"
        )
        self.result["afterInputIdentities"] = {
            "iso": verify(
                self.reports / "trident-installer.iso",
                PINS["trident-installer"]["trident-installer.iso"],
            ),
            "regular": verify(
                self.work / "artifacts/test-image/regular.cosi",
                PINS["trident-testimage"]["trident-testimage_0.cosi"],
            ),
            "regular_v2": verify(
                self.work / "artifacts/test-image/regular_v2.cosi",
                PINS["trident-testimage"]["trident-testimage_1.cosi"],
            ),
        }
        self.metadata("afterScenarioHost")
        for pattern in ("logstream-full.log", "*metrics.jsonl"):
            for path in self.work.glob(pattern):
                if path.is_file() and not path.is_symlink():
                    shutil.copyfile(path, self.reports / path.name)
        self.persist()

    def cleanup(self, label):
        self.result[label] = {"status": "RUNNING"}
        self.persist()
        try:
            if self.result.get("guest", {}).get("armed"):
                guest = self.result["guest"]
                functional = self.functional()
                fixture = functional.FunctionalRun(
                    self.reports, NAMESPACE, before=guest["before"], armed=True
                )
                self.result[label]["guest"] = fixture.cleanup()
                guest["armed"], guest["cleaned"] = False, True
                self.persist()
            elif self.result.get("guest", {}).get("cleaned"):
                functional = self.functional()
                if functional.inventory() != self.result["guest"]["before"] or any(
                    Path(target).exists() or Path(target).is_symlink()
                    for target in functional.pool_targets(NAMESPACE).values()
                ):
                    raise RuntimeError("Previously cleaned guest resources reappeared")
                self.result[label]["guest"] = {
                    "status": "already absent; inventory reverified"
                }
            if "beforeDevices" in self.result:
                after = self.devices(label)
                self.result[label]["devices"] = host_devices.compare(
                    self.result["beforeDevices"],
                    after,
                    disposable_1es=os.environ.get("APPROVED_DISPOSABLE_1ES")
                    == "ado-parity-1279999",
                )
                self.persist()
                if self.result[label]["devices"]["status"] != "PASS":
                    raise RuntimeError(
                        "Strict loop/mount delta guard failed; no unmount/detach"
                    )
            if "before" in self.result:
                self.result[label]["postState"] = replay.state(self.source)
                self.result[label]["postStateVerified"] = (
                    self.result[label]["postState"] == self.result["before"]
                )
                if not self.result[label]["postStateVerified"]:
                    raise RuntimeError(
                        "Source/security/global/shared-parent invariants changed"
                    )
            self.result[label]["tooling"] = common.cleanup_tooling(self.reports)
            if "before" in self.result:
                self.result[label]["afterState"] = replay.state(self.source)
                self.result[label]["afterStateVerified"] = (
                    self.result[label]["afterState"] == self.result["before"]
                )
                if not self.result[label]["afterStateVerified"]:
                    raise RuntimeError("Post-cleanup invariants changed")
            self.result[label]["status"] = "PASS"
        except Exception as error:
            self.result[label].update(status="FAIL", error=repr(error))
            if self.result["status"] == "PASS":
                self.result["status"] = "FAIL"
            raise
        finally:
            self.persist()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--cleanup-only", action="store_true")
    parser.add_argument("--publish-only", action="store_true")
    args = parser.parse_args(argv)
    reports = args.reports.resolve()
    expected = Path(os.environ["RUNNER_TEMP"]) / (
        f"trident-ado-parity-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    if reports != expected or reports.is_symlink():
        raise RuntimeError("Reports path must match this run and attempt")
    reports.mkdir(exist_ok=True)
    if args.publish_only:
        if args.cleanup_only:
            raise RuntimeError("Publication and cleanup are separate operations")
        publish(reports)
        return
    driver = Driver(args.source.resolve(), reports, args.cleanup_only)
    try:
        if not args.cleanup_only:
            driver.execute()
    except Exception as error:
        driver.result.update(
            status="FAIL" if driver.result["phase"] == "scenario" else "BLOCKED",
            error=repr(error),
        )
        driver.persist()
        raise
    finally:
        driver.cleanup("alwaysCleanup" if args.cleanup_only else "cleanup")
    if driver.result["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
