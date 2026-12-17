"""Native ARM64 RPM and test-image build on the disposable ARM64 1ES runner.

Mirrors the amd64 public cohort route (public core -> Dockerfile.azl-builder ->
cargo -> Dockerfile.azl packager -> Image Customizer per stock recipe) with
arm64 inputs pinned by digest. Each image is recorded pass/fail and the job
continues, so one recipe failure does not hide the others.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import time

import public_bases
import public_cohort
import public_storm
import source_only as common
import ubuntu_input

LABEL = "com.microsoft.trident.owned-arm64-build"
CORE = "mcr.microsoft.com/azurelinux/base/core:3.0"
# Arm64 child of the same pinned IC index used on amd64 (sha256:7837afd...).
MIC = "mcr.microsoft.com/azurelinux/imagecustomizer@sha256:3b33ebe215b0b61c3909cd0d36073946e21bfe721f11d93e3728b4b3fe0530ae"
MIC_ID = "sha256:420b988b7907652984987fa9c24491621622fce29d6c4f2ffda195f8b071dc3f"
BAREMETAL = {
    "index": public_bases.MCR["baremetal"]["index"],
    "manifest": "1f86c305f1a74e64f3bcefb8c0698e7835875a01184019550df7ae1e57d365b6",
    "sha256": "f1dc5b85a2a8ee71534cb2808f401adbebd4c42f2090ab90906de4dbc4e9398a",
    "bytes": 1010827264,
}
# Dated release directories do not rotate, unlike releases/<ver>/release/ (I25).
UBUNTU = {
    "22.04": {
        "release": "release-20261213",
        "sha256": "da58081ede3524e4807735659f93c34e5ca15a329a382f720bbc4ea0b7d3b0fb",
        "bytes": 676557312,
    },
    "24.04": {
        "release": "release-20261213",
        "sha256": "ea34206e23c020547e9545654f3ac9369bfd6e02b5d29e0686b143a14cbe73a7",
        "bytes": 604539392,
    },
}
# name, recipe dir, config file, base key, IC output format, needs RPMs, needs SSH key
IMAGES = (
    ("trident-installer-arm64", "trident-installer", "base/baseimg.yaml", "core", "iso", True, False),
    ("trident-direct-streaming-installer-arm64", "trident-installer", "base/baseimg-direct-streaming.yaml", "core", "iso", True, False),
    ("trident-testimage-arm64", "trident-testimage", "base/baseimg.yaml", "core", "cosi", True, False),
    ("azurelinux-direct-streaming-testimage-arm64", "azurelinux-direct-streaming-testimage", "base/baseimg.yaml", "core", "baremetal-image", True, False),
    ("trident-vm-grub-testimage-arm64", "trident-vm-testimage", "base/updateimg-grub.yaml", "core", "cosi", True, True),
    ("trident-vm-grub-verity-testimage-arm64", "trident-vm-testimage", "base/updateimg-grub-verity.yaml", "core", "cosi", True, True),
    ("ubuntu-direct-streaming-testimage-2204-arm64", None, None, "ubuntu-22.04", "baremetal-image", False, False),
    ("ubuntu-direct-streaming-testimage-2404-arm64", None, None, "ubuntu-24.04", "baremetal-image", False, False),
)
SUFFIX = {"iso": ".iso", "cosi": ".cosi", "baremetal-image": ".cosi"}
# netlaunch-testing.yml: one scenario per DS image, all using the DS installer ISO.
DS_INSTALLER = "trident-direct-streaming-installer-arm64"
DS_SCENARIOS = (
    ("azurelinux", "azurelinux-direct-streaming-testimage-arm64"),
    ("ubuntu-22.04", "ubuntu-direct-streaming-testimage-2204-arm64"),
    ("ubuntu-24.04", "ubuntu-direct-streaming-testimage-2404-arm64"),
)
DS_STEP_SECONDS = 40 * 60  # "Deploy direct streaming ISO" step timeoutInMinutes: 40
DS_JOB_SECONDS = 50 * 60  # DirectStreamingTesting job timeoutInMinutes: 50
DS_PORT = "4000"  # netlaunchPort
DS_PREFIX = "virtdeploy-"
DS_VM_NAME = "virtdeploy-vm-0"  # DirectStreamingHelper VmName default
# Fixed /tmp paths: Storm's DS helper logs and the virtdeploy VM serial log the
# probe starts writing before Storm runs (vm.xml console log).
DS_FIXED_LOGS = ("/tmp/netlaunch.log", "/tmp/netlaunch-trace.jsonl", "/tmp/serial.log",
                 "/tmp/virtdeploy-vm-0-serial0.log")

VIRSH = ("sudo", "-n", "virsh", "-c", "qemu:///system")
# Repo binaries the stock recipes embed (baseimg-direct-streaming.yaml).
GO_TOOLS_FOR_IMAGES = ("rcp-agent",)
AARCH64_ELF = b"\xb7\x00"
# Architecture profile; configure() rebinds these. arm64 is the default.
ARCH = {
    "name": "arm64", "machine": "aarch64", "elf": AARCH64_ELF, "rpm": ".aarch64.rpm",
    "os_arch": ("aarch64", "arm64"), "virt_deploy": ["--arm"],
}
MAX_LOG_TAIL = 4 * 1024**2


def mic_identity_ok(info):
    # Docker 29's containerd image store reports the manifest digest as Id;
    # the classic store reports the config digest. Both bind the same pin.
    return (
        info.get("Id") in (MIC_ID, MIC.split("@", 1)[1])
        and info.get("Architecture") == ARCH["name"]
        and MIC in info.get("RepoDigests", [])
    )


def elf_is_aarch64(header):
    return header[:5] == b"\x7fELF\x02" and header[18:20] == AARCH64_ELF


def elf_is_target(header):
    return header[:5] == b"\x7fELF\x02" and header[18:20] == ARCH["elf"]


def configure(arch):
    """Select pinned inputs and names for the native build/DS host architecture."""
    global MIC, MIC_ID, BAREMETAL, UBUNTU, IMAGES, DS_INSTALLER, DS_SCENARIOS, ARCH
    if arch == "arm64":
        return
    if arch != "amd64":
        raise ValueError(f"Unsupported architecture: {arch}")
    ARCH = {
        "name": "amd64", "machine": "x86_64", "elf": b"\x3e\x00", "rpm": ".x86_64.rpm",
        "os_arch": ("x86_64", "amd64"), "virt_deploy": [],
    }
    # Same pinned IC index as the amd64 cohort (ubuntu_input.MIC / MIC_AMD64_ID).
    MIC, MIC_ID = ubuntu_input.MIC, ubuntu_input.MIC_AMD64_ID
    BAREMETAL = {key: public_bases.MCR["baremetal"][key] for key in ("index", "manifest", "sha256", "bytes")}
    UBUNTU = {version: dict(pin) for version, pin in public_bases.UBUNTU.items()}
    IMAGES = (
        ("trident-direct-streaming-installer-amd64", "trident-installer", "base/baseimg-direct-streaming.yaml", "core", "iso", True, False),
        ("azurelinux-direct-streaming-testimage-amd64", "azurelinux-direct-streaming-testimage", "base/baseimg.yaml", "core", "baremetal-image", True, False),
        ("ubuntu-direct-streaming-testimage-2204-amd64", None, None, "ubuntu-22.04", "baremetal-image", False, False),
        ("ubuntu-direct-streaming-testimage-2404-amd64", None, None, "ubuntu-24.04", "baremetal-image", False, False),
    )
    DS_INSTALLER = "trident-direct-streaming-installer-amd64"
    DS_SCENARIOS = (
        ("azurelinux", "azurelinux-direct-streaming-testimage-amd64"),
        ("ubuntu-22.04", "ubuntu-direct-streaming-testimage-2204-amd64"),
        ("ubuntu-24.04", "ubuntu-direct-streaming-testimage-2404-amd64"),
    )


def output_kind(path, image_format):
    """Return (ok, details): ISO9660 header, or COSI metadata whose payloads exist."""
    if image_format == "iso":
        with path.open("rb") as stream:
            stream.seek(0x8001)
            return stream.read(5) == b"CD001", {}
    try:
        metadata = ubuntu_input.cosi_metadata(path)
        with tarfile.open(path, "r:*") as archive:
            members = {member.name: member.size for member in archive}
    except (RuntimeError, tarfile.TarError, KeyError, ValueError) as error:
        return False, {"cosiError": repr(error)}
    payloads = [
        image["image"] for image in metadata.get("images", [])
        if isinstance(image, dict) and isinstance(image.get("image"), dict)
    ]
    ok = bool(payloads) and all(
        item.get("path") in members
        and members[item["path"]] == item.get("compressedSize", members[item["path"]])
        for item in payloads
    )
    ok = ok and metadata.get("osArch", ARCH["os_arch"][0]) in ARCH["os_arch"]
    return ok, {"osArch": metadata.get("osArch"), "payloads": len(payloads)}


def select_images(names=None):
    """Return the IMAGES subset to build, in table order; None selects all."""
    if not names:
        return IMAGES
    known = {spec[0] for spec in IMAGES}
    unknown = sorted(set(names) - known)
    if unknown:
        raise ValueError(f"Unknown {ARCH['name']} images: {unknown}")
    return tuple(spec for spec in IMAGES if spec[0] in names)


NETLAUNCH_STOPPED = re.compile(r"INFO\[(\d+)\]\s+netlaunch stopped")
ERROR_LINE = re.compile(r"\b(ERRO|FATA|level=error|level=fatal)\b|error:", re.I)


STORM_TMP_PATHS = (
    re.compile(r"Using Trident config file: (/tmp/host-config-[0-9]+\.yaml)\b"),
    re.compile(r"VM serial log file path: (/tmp/virtdeploy-vm-[0-9]+-serial[0-9]+\.log)\b"),
)


def storm_tmp_paths(storm_log_text):
    """Exact /tmp files this Storm run reported creating; nothing is matched by glob."""
    return sorted({match[1] for pattern in STORM_TMP_PATHS for match in pattern.finditer(storm_log_text)})


def parse_vol_list(text):
    """Volume names from `virsh vol-list <pool>` (libvirt 8.0 has no --name): rows after the dashes."""
    lines = text.splitlines()
    rows = lines[next((i + 1 for i, line in enumerate(lines) if line.strip().startswith("---")), len(lines)):]
    return [row.split()[0] for row in rows if row.strip()]


def netlaunch_observation(storm_log_text):
    """Netlaunch runs in-process in Storm; its stop time and error lines come from Storm's log."""
    storm_log_text = public_cohort.LOG_COLOR.sub("", storm_log_text)
    stopped = NETLAUNCH_STOPPED.search(storm_log_text)
    errors = [line.strip()[:300] for line in storm_log_text.splitlines() if ERROR_LINE.search(line)][:10]
    return {"netlaunchStoppedAtSeconds": int(stopped[1]) if stopped else None, "errorLines": errors}


def echo_tail(path, label, lines=200):
    """Print a sanitized, secret-scanned tail to the job log so the cause survives collection failures."""
    try:
        data = path.read_bytes()
    except OSError as error:
        print(f"DS_EVIDENCE {label}: unreadable ({error!r})", flush=True)
        return
    # Scan the whole file, raw and sanitized, before choosing the tail: a key header
    # outside the tail would otherwise let key-body lines through.
    full, _ = public_storm.sanitized_text(data)
    if b"\x00" in data or public_storm.secret_rules(data) or public_storm.secret_rules(full.encode()):
        print(f"DS_EVIDENCE {label}: refused (binary or secret signature)", flush=True)
        return
    text = "\n".join(full.splitlines()[-lines:])
    print(f"::group::DS_EVIDENCE {label} (last {lines} lines)", flush=True)
    print(text, flush=True)
    print("::endgroup::", flush=True)


def ds_collisions(inventory):
    names = [name for kind in ("domain", "network", "pool") for name in inventory[kind] if name.startswith(DS_PREFIX)]
    return names + (["pool:default"] if "default" in inventory["pool"] else [])


def config_binding(checkout, vm_config, spec):
    """Mount root and config path for a recipe.

    Stock recipes reference repo files relative to themselves (the DS installer
    uses ../../../../bin/rcp-agent), so the whole read-only checkout is mounted
    and the config path keeps its tests/images/<recipe>/ prefix, matching the
    stock builder's host-root bind.
    """
    _, recipe, config_file, *_, needs_ssh = spec
    if not recipe:
        return None, None
    if needs_ssh:
        return vm_config, config_file
    return checkout, f"tests/images/{recipe}/{config_file}"


def ic_arguments(owner, image_format, filename, config_file=None, rpms=False):
    argv = ["docker", "create", "--privileged", "--label", f"{LABEL}={owner}"]
    argv += ["--mount", "type=bind,source=/dev,target=/dev,bind-propagation=rprivate"]
    argv += ["--mount", "type=bind,source={base},target=/inputs/base.vhdx,readonly"]
    if config_file:
        argv += ["--mount", "type=bind,source={config},target=/inputs/config,readonly"]
    # Customize is the IC entrypoint default; convert must be named (as in ubuntu_input).
    argv += [MIC] if config_file else [MIC, "convert"]
    if config_file:
        argv += ["--config-file", "/inputs/config/" + config_file]
    argv += [
        "--log-level", "debug", "--build-dir", "/tmp/build",
        "--image-file", "/inputs/base.vhdx",
        "--output-image-format", image_format,
        "--output-image-file", "/tmp/" + filename,
    ]
    if rpms:
        argv += ["--rpm-source", "/rpms"]
    return argv


class Build:
    def __init__(self, source, reports, images=None, direct_streaming=False):
        self.source, self.reports = source, reports
        self.images = select_images(images)
        self.direct_streaming = direct_streaming
        if direct_streaming:
            missing = {DS_INSTALLER, *(image for _, image in DS_SCENARIOS)} - {spec[0] for spec in self.images}
            if missing:
                raise ValueError(f"Direct streaming needs these images selected: {sorted(missing)}")
        run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
        self.owner = f"{run}-{attempt}"
        self.root = common.tooling_root()
        self.logs = reports / "logs"
        self.allocation = reports / "allocation"
        self.allocation.mkdir(exist_ok=True)
        self.result = {"status": "RUNNING", "owner": self.owner, "steps": [], "images": {}}

    def persist(self):
        (self.reports / "summary.json").write_text(json.dumps(self.result, indent=2) + "\n")

    def command(self, name, argv, cwd=None, timeout=3600, check=True):
        started = time.time()
        log = self.logs / f"{len(self.result['steps']):02d}-{name}.log"
        with log.open("wb") as stream:
            process = subprocess.run(argv, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
        if log.stat().st_size > MAX_LOG_TAIL:
            with log.open("rb") as stream:
                stream.seek(-MAX_LOG_TAIL, os.SEEK_END)
                tail = stream.read()
            log.write_bytes(b"[truncated to last 4 MiB]\n" + tail)
        self.result["steps"].append(
            {"name": name, "exitCode": process.returncode, "seconds": round(time.time() - started), "log": log.name}
        )
        self.persist()
        if check and process.returncode != 0:
            raise RuntimeError(f"{name} failed with exit {process.returncode}")
        return log

    def output(self, argv, cwd=None):
        return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True, timeout=300).stdout

    def inspect(self, reference):
        return json.loads(self.output(["docker", "image", "inspect", reference]))[0]

    def loops(self):
        listing = json.loads(
            self.output(["sudo", "-n", "losetup", "--json", "--list", "--output", "NAME,BACK-FILE,BACK-INO,BACK-MAJ:MIN"])
            or "{}"
        )
        devices = listing.get("loopdevices", [])
        if any(item.get("back-ino") is None or not item.get("back-maj:min") for item in devices):
            raise RuntimeError("Loop inventory lacks backing identity; refusing name-only matching")
        return sorted(
            [item["name"], str(item["back-ino"]), item["back-maj:min"], item.get("back-file")]
            for item in devices
        )

    def preflight(self):
        problems = []
        if os.uname().machine != ARCH["machine"] or os.getuid() == 0:
            problems.append(f"Host is not native {ARCH['machine']} with a nonroot job user")
        info = json.loads(self.output(["docker", "info", "--format", "{{json .}}"]))
        if info["Architecture"] != ARCH["machine"]:
            problems.append(f"Docker daemon is not linux/{ARCH['name']}")
        if not Path(info["DockerRootDir"]).is_relative_to(common.DATA_DISK):
            problems.append("Docker data root is not on the job DATA disk")
        self.result["host"] = {
            "machine": os.uname().machine,
            "kernel": os.uname().release,
            "docker": info["ServerVersion"],
            "dockerRootDir": info["DockerRootDir"],
            "kvm": Path("/dev/kvm").exists(),
        }
        if problems:
            raise RuntimeError("; ".join(problems))

    def stage(self):
        artifacts = self.root / "artifacts"
        artifacts.mkdir()
        work = self.root / "inputs"
        work.mkdir()
        index = public_bases.manifest("baremetal", BAREMETAL["index"], work)
        selected = [
            item["digest"] for item in index["manifests"]
            if item["platform"] == {"architecture": ARCH["name"], "os": "linux"}
        ]
        if selected != ["sha256:" + BAREMETAL["manifest"]]:
            raise RuntimeError(f"Approved MCR {ARCH['name']} platform differs")
        descriptor = public_bases.manifest("baremetal", BAREMETAL["manifest"], work)
        layer = [
            item for item in descriptor["layers"]
            if item["annotations"]["org.opencontainers.image.title"] == "image.vhdx"
        ]
        if [(item["digest"], item["size"]) for item in layer] != [
            ("sha256:" + BAREMETAL["sha256"], BAREMETAL["bytes"])
        ]:
            raise RuntimeError(f"Approved MCR {ARCH['name']} VHDX layer differs")
        core = artifacts / f"core_{ARCH['name']}.vhdx"
        public_bases.download(
            public_bases.REGISTRY + "baremetal/blobs/sha256:" + BAREMETAL["sha256"],
            core, BAREMETAL["bytes"], BAREMETAL["sha256"],
        )
        public_bases.verify_file(core, BAREMETAL, b"vhdxfile")
        bases = {"core": core}
        self.result["inputs"] = {
            "core": {
                "reference": f"mcr.microsoft.com/azurelinux/3.0/image/baremetal@sha256:{BAREMETAL['manifest']}",
                "indexDigest": "sha256:" + BAREMETAL["index"],
                "version": public_bases.VERSION,
                "sha256": BAREMETAL["sha256"],
            }
        }
        key = Path(__file__).parent / "inputs/ubuntu-2404/key.asc"
        if public_bases.sha256(key) != public_bases.KEY_SHA256:
            raise RuntimeError("Canonical public signing key pin differs")
        gnupg = work / "gnupg"
        gnupg.mkdir(mode=0o700)
        gpg = ["gpg", "--no-options", "--no-autostart", "--batch", "--homedir", str(gnupg), "--no-auto-key-retrieve"]
        self.command("canonical-key", gpg + ["--import", str(key)])
        needed = {spec[3] for spec in self.images}
        for version, pin in UBUNTU.items():
            if "ubuntu-" + version not in needed:
                continue
            folder = work / ("ubuntu-" + version)
            folder.mkdir()
            base = f"https://cloud-images.ubuntu.com/releases/server/{version}/{pin['release']}/"
            for name in ("SHA256SUMS", "SHA256SUMS.gpg"):
                public_bases.download(base + name, folder / name, 1024 * 1024)
            log = self.command(
                "canonical-signature-" + version,
                gpg + ["--status-fd", "1", "--verify", str(folder / "SHA256SUMS.gpg"), str(folder / "SHA256SUMS")],
            )
            if not any(
                line.startswith("[GNUPG:] VALIDSIG ") and public_bases.SIGNER in line.split()
                for line in log.read_text().splitlines()
            ):
                raise RuntimeError("Canonical signature did not use the pinned signer")
            name = f"ubuntu-{version}-server-cloudimg-{ARCH['name']}.img"
            sums = [
                line.split()[0] for line in (folder / "SHA256SUMS").read_text().splitlines()
                if line.endswith(" *" + name) or line.endswith("  " + name)
            ]
            if sums != [pin["sha256"]]:
                raise RuntimeError("Signed Ubuntu checksum differs from the dated pin")
            image = folder / name
            public_bases.download(base + name, image, pin["bytes"], pin["sha256"])
            public_bases.verify_file(image, pin, b"QFI\xfb")
            vhdx = artifacts / f"ubuntu_{version.replace('.', '')}_{ARCH['name']}.vhdx"
            self.command(
                "qemu-convert-" + version,
                [
                    "docker", "run", "--rm", "--network", "none", "--read-only",
                    "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--user", f"{os.getuid()}:{os.getgid()}", "--label", f"{LABEL}={self.owner}",
                    "--mount", f"type=bind,source={image},target=/input/image.qcow2,readonly",
                    "--mount", f"type=bind,source={artifacts},target=/output",
                    "--entrypoint", "/usr/bin/qemu-img", MIC,
                    "convert", "-O", "vhdx", "/input/image.qcow2", "/output/" + vhdx.name,
                ],
            )
            image.unlink()
            bases["ubuntu-" + version] = vhdx
            self.result["inputs"]["ubuntu-" + version] = {
                "url": base + name, "sha256": pin["sha256"], "signer": public_bases.SIGNER,
                "sumsSha256": public_bases.sha256(folder / "SHA256SUMS"),
            }
        self.persist()
        return bases

    def checkout(self):
        checkout = self.root / "candidate"
        self.command("checkout", ["git", "clone", "--no-checkout", "--no-hardlinks", str(self.source), str(checkout)])
        self.command("checkout-candidate", ["git", "-C", str(checkout), "checkout", "--detach", common.CANDIDATE])
        if self.output(["git", "-C", str(checkout), "rev-parse", "HEAD"]).strip() != common.CANDIDATE:
            raise RuntimeError("Private checkout did not retain the frozen candidate")
        self.command("cargo-configuration", ["make", "-C", str(checkout), "OVERRIDE_RUST_FEED=true", ".cargo/config"])
        if re.search(r"^\s*replace-with\s*=", (checkout / ".cargo/config").read_text(), re.M):
            raise RuntimeError("Checkout did not select public Cargo mode")
        return checkout

    def rpms(self, checkout):
        self.command("core-pull", ["docker", "pull", "--platform", f"linux/{ARCH['name']}", CORE])
        core = self.inspect(CORE)
        if core["Architecture"] != ARCH["name"]:
            raise RuntimeError(f"Public core is not linux/{ARCH['name']}")
        digest = [value for value in core["RepoDigests"] if value.startswith("mcr.microsoft.com/azurelinux/base/core@sha256:")]
        if len(digest) != 1:
            raise RuntimeError("Public core digest is not singular")
        self.result["builderBase"] = digest[0]
        version = self.output(["python3", str(checkout / "scripts/get-version.py")], cwd=checkout).strip()
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise RuntimeError("Candidate RPM version is not canonical")
        release = f"dev.{os.environ['GITHUB_RUN_ID']}.v{common.CANDIDATE[:12]}.azl3"
        builder, packager = f"trident-arm64-builder:{self.owner}", f"trident-arm64-packager:{self.owner}"
        self.command(
            "builder-build",
            ["docker", "build", "--tag", builder, "--label", f"{LABEL}={self.owner}",
             "--build-arg", f"AZL_IMAGE={digest[0]}", "-f", "packaging/docker/Dockerfile.azl-builder", "."],
            cwd=checkout,
        )
        private = checkout / ".agent"
        for child in ("home", "cargo", "tmp"):
            (private / child).mkdir(mode=0o700, parents=True)
        self.command(
            "cargo-build",
            ["docker", "run", "--rm", "--label", f"{LABEL}={self.owner}",
             "--user", f"{os.getuid()}:{os.getgid()}", "--read-only",
             "--mount", f"type=bind,source={checkout},target=/work", "--workdir", "/work",
             "-e", "HOME=/work/.agent/home", "-e", "CARGO_HOME=/work/.agent/cargo",
             "-e", "TMPDIR=/work/.agent/tmp", "-e", f"TRIDENT_VERSION={version}-{release}",
             "--entrypoint", "/usr/bin/cargo", builder,
             "build", "--locked", "--release", "--target-dir", "target/azl3",
             "--features", "dangerous-options,grpc-preview",
             "-p", "trident", "-p", "trident-acl-agent", "-p", "installer"],
            timeout=5400,
        )
        (checkout / "bin").mkdir(exist_ok=True)
        self.result["binaries"] = {}
        for name in ("trident", "trident-acl-agent", "trident-installer"):
            path = checkout / "target/azl3/release" / name
            with path.open("rb") as stream:
                if not elf_is_target(stream.read(20)):
                    raise RuntimeError(f"Candidate binary is not a {ARCH['machine']} ELF")
            shutil.copyfile(path, checkout / "bin" / name)
            (checkout / "bin" / name).chmod(0o755)
            self.result["binaries"][name] = public_bases.sha256(path)
        self.command(
            "packager-build",
            ["docker", "build", "--tag", packager, "--label", f"{LABEL}={self.owner}",
             "--build-arg", f"AZL_IMAGE={builder}", "--build-arg", f"TRIDENT_VERSION={version}-{release}",
             "--build-arg", f"RPM_VER={version}", "--build-arg", f"RPM_REL={release}",
             "-f", "packaging/docker/Dockerfile.azl", "."],
            cwd=checkout,
        )
        container = self.output(["docker", "create", "--label", f"{LABEL}={self.owner}", packager, "/bin/true"]).strip()
        archive = checkout / "bin/trident-rpms.tar.gz"
        self.command("rpm-copy", ["docker", "cp", container + ":/work/trident-rpms.tar.gz", str(archive)])
        self.command("rpm-copy-remove", ["docker", "rm", container])
        rpms = public_cohort.extract_rpms(archive, checkout / "bin/RPMS")
        if not any(name.endswith(ARCH["rpm"]) for name in rpms):
            raise RuntimeError(f"Packager produced no {ARCH['machine']} RPMs")
        self.result.update(rpmVersion=version, rpmRelease=release, rpms={Path(k).name: v for k, v in rpms.items()})
        self.persist()
        return checkout / "bin/RPMS"

    def stage_go_tools(self, checkout):
        """Stage this job's own arm64 Go tools, as the pipeline downloads BuildingTools_arm64."""
        staged = {}
        for name in GO_TOOLS_FOR_IMAGES:
            source = self.source / "bin" / name
            if not source.is_file() or source.is_symlink():
                continue
            with source.open("rb") as stream:
                if not elf_is_target(stream.read(20)):
                    raise RuntimeError(f"Go tool {name} is not a {ARCH['machine']} ELF")
            target = checkout / "bin" / name
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(0o755)
            staged[name] = public_bases.sha256(target)
        self.result["goToolsStaged"] = staged
        self.persist()

    def inventory(self):
        def names(*argv):
            return sorted(line.strip() for line in self.output([*VIRSH, *argv]).splitlines() if line.strip())

        return {
            "domain": names("list", "--all", "--name"),
            "network": names("net-list", "--all", "--name"),
            "pool": names("pool-list", "--all", "--name"),
        }

    def run_direct_streaming(self):
        ds = self.result["directStreaming"] = {
            os_name: {"status": "NOT_RUN", "image": image} for os_name, image in DS_SCENARIOS
        }
        images = self.result["images"]
        iso = images.get(DS_INSTALLER, {}).get("path")
        baseline = self.inventory()
        # virt-deploy deletes and recreates colliding resources (including pool
        # volumes), so only a namespace-free host is safe to hand to it.
        collisions = ds_collisions(baseline)
        if collisions:
            for entry in ds.values():
                entry.update(status="BLOCKED", error=f"Pre-existing libvirt resources virt-deploy would replace: {collisions}")
            self.persist()
            return
        existing = self.tmp_artifacts()
        if existing:
            # Never overwrite or later delete fixed-path files this job did not create.
            for entry in ds.values():
                entry.update(status="BLOCKED", error=f"Pre-existing fixed DS paths: {existing}")
            self.persist()
            return
        self.result["dsBaseline"] = baseline
        self.result["dsStarted"] = int(time.time())
        self.result["dsTmpBaseline"] = existing
        self.persist()
        out = self.root / "out"
        # libvirt-qemu and netlaunch need search access to the ISO and COSIs only.
        self.grant_search([self.root, out])
        logs = self.root / "ds-logs"
        logs.mkdir(exist_ok=True)
        env_prefix = ["env", "LIBVIRT_DEFAULT_URI=qemu:///system"]
        for os_name, image in DS_SCENARIOS:
            entry = ds[os_name]
            cosi = images.get(image, {}).get("path")
            if not iso or not cosi:
                entry.update(status="BLOCKED", error="Installer ISO or COSI did not build")
                continue
            started = time.time()
            try:
                self.command(
                    f"ds-{os_name}-virt-deploy",
                    [*env_prefix, "python3", "./tools/virt-deploy", "create", "--mem", "12", "--disks", "32,32", *ARCH["virt_deploy"]],
                    cwd=self.source, timeout=900,
                )
                scenario_logs = logs / os_name
                scenario_logs.mkdir()
                probe = entry["probe"] = self.probe_domain(DS_VM_NAME, scenario_logs)
                self.persist()
                if not probe["stormEquivalent"]["ok"]:
                    entry.update(status="FAIL", classification="env/tool", seconds=round(time.time() - started),
                                 error="Domain cannot start paused (Storm's libvirt.go sequence): "
                                       + probe["stormEquivalent"]["error"])
                    continue
                digest = self.output(["python3", "./scripts/cosi-sha384.py", cosi], cwd=self.source).strip()
                log = self.command(
                    f"ds-{os_name}-storm",
                    ["sudo", "-n", "timeout", "-k", "60", str(DS_STEP_SECONDS), "./bin/storm-trident",
                     "helper", "direct-streaming", "-a",
                     "--log-dir", str(scenario_logs),
                     "--netlaunch-config-file", "./tools/vm-netlaunch.yaml",
                     "--cosi-file", cosi, "--cosi-metadata-sha384", digest,
                     "--iso-file", iso, "--port", DS_PORT, "--enable-secure-boot",
                     "--timeout-in-seconds", "2400"],
                    cwd=self.source, timeout=DS_STEP_SECONDS + 180, check=False,
                )
                exit_code = self.result["steps"][-1]["exitCode"]
                seconds = round(time.time() - started)
                entry.update(exitCode=exit_code, seconds=seconds, log=log.name,
                             overPipelineJobBudget=seconds > DS_JOB_SECONDS,
                             **netlaunch_observation(log.read_text(errors="replace")))
                entry["tmpArtifacts"] = storm_tmp_paths(log.read_text(errors="replace"))
                if exit_code != 0 and entry["netlaunchStoppedAtSeconds"] is not None:
                    entry["netlaunchExitedWhileStormWaiting"] = True
                if exit_code == 0:
                    entry["status"] = "PASS"
                elif exit_code in (124, 137):
                    entry.update(status="FAIL", error="TCG run exceeded the pipeline's 40-minute step timeout")
                else:
                    entry.update(status="FAIL", error=f"storm-trident helper direct-streaming exit {exit_code}")
            except Exception as error:
                entry.update(status="FAIL", error=repr(error), seconds=round(time.time() - started))
            finally:
                self.ds_cleanup(logs / os_name, os_name)
            self.persist()
        self.revoke_search()

    def tmp_artifacts(self):
        """Storm's fixed /tmp logs plus the exact /tmp paths its logs reported (never globbed)."""
        reported = [path for entry in self.result.get("directStreaming", {}).values()
                    for path in entry.get("tmpArtifacts", [])]
        candidates = [*DS_FIXED_LOGS, *reported]
        return sorted({path for path in candidates if Path(path).exists() or Path(path).is_symlink()})

    def probe_domain(self, name, scenario_logs):
        """Fast start check before Storm's 40-minute wait.

        plain: start --paused as virt-deploy left it (its NVRAM is the x86 OVMF copy, I29).
        stormEquivalent: tools/storm/utils/libvirt.go:79-95 (undefine --nvram, define, start
        paused, destroy), which recreates NVRAM from the domain's AAVMF template; this gates Storm.
        """
        def virsh(*argv):
            process = subprocess.run([*VIRSH, *argv], capture_output=True, text=True, timeout=300)
            return process.returncode, process.stderr.strip()[-2000:], process.stdout

        def step(record, *argv):
            code, error, _ = virsh(*argv)
            record["steps"].append({"argv": list(argv), "exitCode": code, "stderr": error})
            if code:
                record.update(ok=False, error=f"virsh {' '.join(argv)}: exit {code}: {error}")
            return code == 0

        code, error, xml = virsh("dumpxml", name)
        result = {"dumpxmlExitCode": code}
        if code:
            failed = {"ok": False, "error": f"dumpxml: {error}", "steps": []}
            return {**result, "plain": failed, "stormEquivalent": failed}
        domain_xml = scenario_logs / "probe-domain.xml"
        domain_xml.write_text(xml)
        plain = {"ok": True, "error": "", "steps": []}
        if step(plain, "start", "--paused", name):
            step(plain, "destroy", name)
        storm = {"ok": True, "error": "", "steps": []}

        def shut_off():
            code, _, state = virsh("domstate", name)
            return code == 0 and state.strip() == "shut off"

        if not shut_off():
            virsh("destroy", name)
        if not shut_off():
            # Undefining an active domain would leave it transient; never do that.
            storm.update(ok=False, error="Domain not shut off after the plain probe; Storm-equivalent probe skipped")
        else:
            for argv in (("undefine", "--nvram", name), ("define", str(domain_xml)), ("start", "--paused", name)):
                if not step(storm, *argv):
                    break
            else:
                step(storm, "destroy", name)
        subprocess.run(["sudo", "-n", "cp", "--", f"/var/log/libvirt/qemu/{name}.log",
                        str(scenario_logs / f"probe-qemu-{name}.log")], capture_output=True, timeout=120)
        subprocess.run(["sudo", "-n", "chown", "-R", "-h", f"{os.getuid()}:{os.getgid()}", "--", str(scenario_logs)],
                       capture_output=True, timeout=120)
        for record, label in ((plain, "plain"), (storm, "storm-equivalent")):
            text, _ = public_storm.sanitized_text(record["error"][:500].encode())
            if public_storm.secret_rules(text.encode()):
                text = "[refused: secret signature]"
            print(f"DS_PROBE {name} {label}: {'PASS' if record['ok'] else 'FAIL ' + text}", flush=True)
        echo_tail(scenario_logs / f"probe-qemu-{name}.log", f"probe qemu {name}")
        return {**result, "plain": plain, "stormEquivalent": storm}

    def ds_cleanup(self, scenario_logs=None, label="cleanup"):
        """Collect evidence first, then remove only resources absent from the pre-run baseline."""
        baseline = self.result.get("dsBaseline")
        if baseline is None:
            return
        problems = []

        def attempt(description, action):
            try:
                action()
            except Exception as error:
                problems.append(f"{description}: {error!r}")

        new_tmp = [path for path in self.tmp_artifacts() if path not in self.result.get("dsTmpBaseline", [])]
        if scenario_logs is not None:
            scenario_logs.mkdir(parents=True, exist_ok=True)
            for path in new_tmp:
                attempt(f"copy {path}", lambda path=path: subprocess.run(
                    ["sudo", "-n", "cp", "--", path, str(scenario_logs / Path(path).name)],
                    check=True, capture_output=True, timeout=120))
        ds_logs = self.root / "ds-logs"
        if ds_logs.exists():
            attempt("ds-logs ownership", lambda: subprocess.run(
                ["sudo", "-n", "chown", "-R", "-h", f"{os.getuid()}:{os.getgid()}", "--", str(ds_logs)],
                check=True, capture_output=True, timeout=300))
        current = self.inventory()
        new_domains = sorted(set(current["domain"]) - set(baseline["domain"]))
        if scenario_logs is not None:
            # qemu's own stderr for the guest and libvirtd's journal explain failures that
            # Storm records but only prints after its wait finishes.
            for domain in new_domains:
                if re.fullmatch(r"virtdeploy-vm-[0-9]+", domain):
                    qemu_log = f"/var/log/libvirt/qemu/{domain}.log"
                    attempt(f"copy {qemu_log}", lambda qemu_log=qemu_log: subprocess.run(
                        ["sudo", "-n", "cp", "--", qemu_log, str(scenario_logs / f"qemu-{Path(qemu_log).name}")],
                        check=True, capture_output=True, timeout=120))
            def journal():
                process = subprocess.run(
                    ["sudo", "-n", "journalctl", "--no-pager", "-o", "short-iso", "-u", "libvirtd", "-u", "virtqemud",
                     "--since", f"@{int(self.result.get('dsStarted', time.time() - 3600))}"],
                    capture_output=True, timeout=120)
                (scenario_logs / "libvirtd-journal.log").write_bytes(process.stdout[-MAX_LOG_TAIL:])

            attempt("libvirtd journal", journal)
            attempt("ds-logs ownership (evidence)", lambda: subprocess.run(
                ["sudo", "-n", "chown", "-R", "-h", f"{os.getuid()}:{os.getgid()}", "--", str(scenario_logs)],
                check=True, capture_output=True, timeout=300))
            for path in sorted(scenario_logs.glob("*")):
                if path.is_file() and path.suffix in (".log", ".jsonl"):
                    echo_tail(path, f"{label} {path.name}")
        if scenario_logs is not None and scenario_logs.exists():
            for path in sorted(scenario_logs.rglob("*")):
                if path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_LOG_TAIL:
                    attempt(f"publish {path.name}", lambda path=path: shutil.copyfile(
                        path, self.logs / f"ds-{label}-{path.name}.log"))

        def virsh(*argv, check=True):
            process = subprocess.run([*VIRSH, *argv], capture_output=True, text=True, timeout=120)
            if check and process.returncode != 0:
                raise RuntimeError(f"virsh {' '.join(argv)}: exit {process.returncode}: {process.stderr.strip()[:300]}")
            return process.stdout

        for domain in new_domains:
            if not domain.startswith(DS_PREFIX):
                problems.append(f"Unexpected libvirt domain appeared: {domain}")
                continue
            virsh("destroy", domain, check=False)
            attempt(f"undefine {domain}", lambda domain=domain: virsh("undefine", "--nvram", domain))
        for pool in sorted(set(current["pool"]) - set(baseline["pool"])):
            if pool == "default":
                # virtdeploy defines it over /var/lib/libvirt/images; never delete that directory.
                virsh("pool-destroy", pool, check=False)
                attempt("undefine pool default", lambda: virsh("pool-undefine", pool))
                continue
            if not pool.startswith(DS_PREFIX):
                problems.append(f"Unexpected libvirt pool appeared: {pool}")
                continue
            virsh("pool-start", pool, check=False)  # vol-list needs an active pool
            target = []
            attempt(f"pool target {pool}", lambda pool=pool: target.append(
                re.search(r"<path>([^<]+)</path>", virsh("pool-dumpxml", pool))[1]))
            volumes = []
            attempt(f"list volumes {pool}", lambda pool=pool: volumes.extend(parse_vol_list(virsh("vol-list", pool))))
            for volume in volumes:
                attempt(f"delete volume {volume}", lambda volume=volume, pool=pool: virsh("vol-delete", volume, "--pool", pool))
            virsh("pool-destroy", pool, check=False)
            attempt(f"delete pool {pool}", lambda pool=pool: virsh("pool-delete", pool))
            attempt(f"undefine pool {pool}", lambda pool=pool: virsh("pool-undefine", pool))
            for path in target:
                if subprocess.run(["sudo", "-n", "test", "-e", path], timeout=60).returncode == 0:
                    problems.append(f"Pool directory still present after cleanup: {path}")
        for network in sorted(set(current["network"]) - set(baseline["network"])):
            if not network.startswith(DS_PREFIX):
                problems.append(f"Unexpected libvirt network appeared: {network}")
                continue
            virsh("net-destroy", network, check=False)
            attempt(f"undefine network {network}", lambda network=network: virsh("net-undefine", network))
        for path in new_tmp:
            attempt(f"remove {path}", lambda path=path: subprocess.run(
                ["sudo", "-n", "rm", "-f", "--", path], check=True, capture_output=True, timeout=120))
        if self.inventory() != baseline:
            problems.append("libvirt inventory differs from the pre-run baseline after cleanup")
        self.result.setdefault("dsCleanup", {})[label] = problems or "PASS"
        self.persist()
        if problems:
            raise RuntimeError("; ".join(problems))
    def grant_search(self, directories):
        granted = self.result.setdefault("searchGrant", [])
        for directory in directories:
            directory.mkdir(exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError(f"Refusing search grant on foreign path: {directory}")
            mode = stat.S_IMODE(info.st_mode)
            granted.append({"path": str(directory), "mode": mode})
            self.persist()
            os.chmod(directory, mode | stat.S_IXOTH)

    def revoke_search(self):
        for item in reversed(self.result.get("searchGrant", [])):
            path = Path(item["path"])
            if path.exists() and not path.is_symlink():
                os.chmod(path, item["mode"])
                if stat.S_IMODE(path.lstat().st_mode) != item["mode"]:
                    raise RuntimeError(f"Search grant not revoked: {path}")
        self.result["searchGrant"] = []
        self.persist()

    def vm_config(self, checkout):
        config = self.root / "vm-config"
        shutil.copytree(checkout / "tests/images/trident-vm-testimage", config, symlinks=True)
        key = self.root / "vm-ssh" / "id_rsa"
        key.parent.mkdir(mode=0o700)
        self.command("vm-ssh-key", ["ssh-keygen", "-q", "-t", "rsa", "-b", "4096", "-N", "", "-f", str(key)])
        target = config / public_cohort.VM_SSH_KEY
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(key.with_suffix(".pub"), target)
        return config

    def image(self, checkout, bases, rpms, spec, vm_config):
        name, _, _, base, image_format, needs_rpms, _ = spec
        filename = name + SUFFIX[image_format]
        config, config_file = config_binding(checkout, vm_config, spec)
        argv = ic_arguments(self.owner, image_format, filename, config_file, needs_rpms)
        argv = [part.format(base=bases[base], config=config) for part in argv]
        container = self.output(argv).strip()
        try:
            if needs_rpms:
                self.command(name + "-copy-rpms", ["docker", "cp", str(rpms), container + ":/rpms"])
            log = self.command(name + "-build", ["docker", "start", "-a", container], timeout=3600, check=False)
            exit_code = json.loads(self.output(["docker", "inspect", container]))[0]["State"]["ExitCode"]
            semodule = log.read_text(errors="replace").count("semodule:  Failed")
            entry = {"exitCode": exit_code, "semoduleFailedLines": semodule, "log": log.name, "base": base}
            if exit_code == 0:
                destination = self.root / "out" / filename
                destination.parent.mkdir(exist_ok=True)
                self.command(name + "-copy-out", ["docker", "cp", container + ":/tmp/" + filename, str(destination)])
                entry.update(bytes=destination.stat().st_size, sha256=public_bases.sha256(destination))
                ok, details = output_kind(destination, image_format)
                entry.update(details, status="PASS" if ok else "FAIL")
                if not ok:
                    entry["error"] = "Output does not validate as the requested format"
                if self.direct_streaming and entry["status"] == "PASS":
                    destination.chmod(0o644)
                    entry["path"] = str(destination)
                else:
                    destination.unlink()
            else:
                entry.update(status="FAIL", error=f"Image Customizer exit {exit_code}")
        finally:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=300)
        return entry

    def run(self):
        # IC attaches loop devices; a killed container cannot detach them itself.
        self.result["loopBaseline"] = self.loops()
        self.persist()
        self.preflight()
        setup = {"setup": {}}
        if not common.allocate_tooling(self.allocation, os.environ.copy(), setup):
            raise RuntimeError("Owned DATA allocation failed: " + str(setup.get("blocked")))
        if Path(setup["root"]) != self.root:
            raise RuntimeError("Owned DATA allocation returned an unexpected root")
        self.command("mic-pull", ["docker", "pull", MIC])
        mic = self.inspect(MIC)
        if not mic_identity_ok(mic):
            raise RuntimeError(f"Image Customizer {ARCH['name']} identity differs from pin")
        self.result["mic"] = {"reference": MIC, "id": mic["Id"], "architecture": mic["Architecture"]}
        bases = self.stage()
        checkout = self.checkout()
        try:
            rpms = self.rpms(checkout)
            self.result["rpmStatus"] = "PASS"
        except Exception as error:
            rpms = None
            self.result.update(rpmStatus="FAIL", rpmError=repr(error))
        self.stage_go_tools(checkout)
        vm_config, vm_error = None, None
        self.result["selectedImages"] = [spec[0] for spec in self.images]
        if any(spec[6] for spec in self.images):
            try:
                vm_config = self.vm_config(checkout)
            except Exception as error:
                vm_error = repr(error)
        for spec in self.images:
            name, needs_rpms, needs_ssh = spec[0], spec[5], spec[6]
            if needs_rpms and rpms is None:
                self.result["images"][name] = {"status": "BLOCKED", "error": f"{ARCH['name']} RPM build failed"}
                continue
            if needs_ssh and vm_error:
                self.result["images"][name] = {"status": "FAIL", "error": "VM recipe copy failed: " + vm_error}
                continue
            try:
                self.result["images"][name] = self.image(checkout, bases, rpms, spec, vm_config)
            except Exception as error:
                self.result["images"][name] = {"status": "FAIL", "error": repr(error)}
            self.persist()
        if self.direct_streaming:
            self.run_direct_streaming()
        if self.output(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=no"]).strip():
            raise RuntimeError("Candidate tracked source changed during the build")
        statuses = [item["status"] for item in self.result["images"].values()]
        statuses += [item["status"] for item in self.result.get("directStreaming", {}).values()]
        self.result["status"] = (
            "PASS" if self.result["rpmStatus"] == "PASS" and set(statuses) == {"PASS"} else "FAIL"
        )

    def cleanup(self):
        problems = []
        listing = ["docker", "ps", "-aq", "--filter", f"label={LABEL}={self.owner}"]
        try:
            ids = self.output(listing).split()
            if ids:
                subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=600)
            if self.output(listing).split():
                problems.append("owned containers remain")
        except (OSError, subprocess.SubprocessError) as error:
            problems.append("owned container inventory unavailable: " + repr(error))
        try:
            self.ds_cleanup()
        except Exception as error:
            problems.append("direct-streaming libvirt cleanup: " + repr(error))
        try:
            self.revoke_search()
        except Exception as error:
            problems.append("search grant revoke: " + repr(error))
        baseline = self.result.get("loopBaseline")
        if baseline is None:
            self.result["loopCleanup"] = "No baseline recorded before any build step; nothing detached"
        else:
            known = {tuple(item[:3]) for item in baseline}
            # Only the exact per-job Docker allocation made by docker_storage.py.
            job_docker = str(common.DATA_DISK / f"trident-docker-data-{self.owner}")
            owned_roots = [str(self.root), job_docker]

            def job_owned(item):
                back = (item[3] or "").removesuffix(" (deleted)")
                return any(back == root or back.startswith(root + "/") for root in owned_roots)

            added = [item for item in self.loops() if tuple(item[:3]) not in known]
            detached = [item for item in added if job_owned(item)]
            for name, *_ in detached:
                subprocess.run(["sudo", "-n", "losetup", "--detach", name], capture_output=True, timeout=120)
            remaining = [item for item in self.loops() if tuple(item[:3]) not in known]
            self.result["loopCleanup"] = {"detached": detached, "remaining": remaining}
            if remaining:
                # Unattributed devices are left untouched and reported.
                problems.append("new loop devices remain attached")
        try:
            self.result["dataCleanup"] = common.cleanup_tooling(self.allocation)
        except Exception as error:
            problems.append("owned DATA cleanup refused: " + repr(error))
        if self.root.exists() or self.root.is_symlink():
            problems.append("owned DATA root remains")
        self.result["cleanup"] = "PASS" if not problems else "FAIL: " + "; ".join(problems)
        self.persist()
        if problems:
            raise RuntimeError(self.result["cleanup"])


def publish(reports):
    published = reports / "published"
    published.mkdir()
    refused = []
    for path in sorted([reports / "summary.json", *(reports / "logs").glob("*.log")]):
        if not path.exists():
            continue
        data = public_storm.read_report(path)
        try:
            data.decode("utf-8")
            binary = b"\x00" in data
        except UnicodeDecodeError:
            binary = True
        text, _ = public_storm.sanitized_text(data)
        if binary or public_storm.secret_rules(data) or public_storm.secret_rules(text.encode()):
            refused.append(path.name)
            continue
        (published / path.name).write_text(text)
    (published / "refused.json").write_text(json.dumps(refused) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--action", choices=("build", "cleanup", "publish"), default="build")
    parser.add_argument("--images", type=lambda value: [item for item in value.split(",") if item])
    parser.add_argument("--direct-streaming", action="store_true")
    parser.add_argument("--arch", choices=("arm64", "amd64"), default="arm64")
    args = parser.parse_args()
    configure(args.arch)
    if args.action == "publish":
        publish(args.reports)
        return
    if args.action == "cleanup":
        build = Build(args.source, args.reports)
        summary = args.reports / "summary.json"
        if summary.exists():
            build.result = json.loads(summary.read_text())
        build.cleanup()
        return
    (args.reports / "logs").mkdir(parents=True, exist_ok=True)
    build = Build(args.source, args.reports, args.images, args.direct_streaming)
    try:
        build.run()
    except Exception as error:
        build.result.update(status="FAIL", error=repr(error))
    finally:
        build.cleanup()
    print(json.dumps({k: build.result.get(k) for k in ("status", "rpmStatus", "error")}))
    for name, item in build.result["images"].items():
        print(f"IMAGE {name}: {item['status']} {item.get('error', '')}")
    for name, item in build.result.get("directStreaming", {}).items():
        print(f"DIRECT-STREAMING {name}: {item['status']} {item.get('seconds', '')}s {item.get('error', '')}")
    if build.result["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
