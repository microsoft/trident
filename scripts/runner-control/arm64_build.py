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
# Repo binaries the stock recipes embed (baseimg-direct-streaming.yaml).
GO_TOOLS_FOR_IMAGES = ("rcp-agent",)
AARCH64_ELF = b"\xb7\x00"
MAX_LOG_TAIL = 4 * 1024**2


def mic_identity_ok(info):
    # Docker 29's containerd image store reports the manifest digest as Id;
    # the classic store reports the config digest. Both bind the same pin.
    return (
        info.get("Id") in (MIC_ID, MIC.split("@", 1)[1])
        and info.get("Architecture") == "arm64"
        and MIC in info.get("RepoDigests", [])
    )


def elf_is_aarch64(header):
    return header[:5] == b"\x7fELF\x02" and header[18:20] == AARCH64_ELF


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
    ok = ok and metadata.get("osArch", "aarch64") in ("aarch64", "arm64")
    return ok, {"osArch": metadata.get("osArch"), "payloads": len(payloads)}


def select_images(names=None):
    """Return the IMAGES subset to build, in table order; None selects all."""
    if not names:
        return IMAGES
    known = {spec[0] for spec in IMAGES}
    unknown = sorted(set(names) - known)
    if unknown:
        raise ValueError(f"Unknown arm64 images: {unknown}")
    return tuple(spec for spec in IMAGES if spec[0] in names)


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
    def __init__(self, source, reports, images=None):
        self.source, self.reports = source, reports
        self.images = select_images(images)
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
        if os.uname().machine != "aarch64" or os.getuid() == 0:
            problems.append("Host is not native aarch64 with a nonroot job user")
        info = json.loads(self.output(["docker", "info", "--format", "{{json .}}"]))
        if info["Architecture"] != "aarch64":
            problems.append("Docker daemon is not linux/arm64")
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
            if item["platform"] == {"architecture": "arm64", "os": "linux"}
        ]
        if selected != ["sha256:" + BAREMETAL["manifest"]]:
            raise RuntimeError("Approved MCR arm64 platform differs")
        descriptor = public_bases.manifest("baremetal", BAREMETAL["manifest"], work)
        layer = [
            item for item in descriptor["layers"]
            if item["annotations"]["org.opencontainers.image.title"] == "image.vhdx"
        ]
        if [(item["digest"], item["size"]) for item in layer] != [
            ("sha256:" + BAREMETAL["sha256"], BAREMETAL["bytes"])
        ]:
            raise RuntimeError("Approved MCR arm64 VHDX layer differs")
        core = artifacts / "core_arm64.vhdx"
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
            name = f"ubuntu-{version}-server-cloudimg-arm64.img"
            sums = [
                line.split()[0] for line in (folder / "SHA256SUMS").read_text().splitlines()
                if line.endswith(" *" + name) or line.endswith("  " + name)
            ]
            if sums != [pin["sha256"]]:
                raise RuntimeError("Signed Ubuntu checksum differs from the dated pin")
            image = folder / name
            public_bases.download(base + name, image, pin["bytes"], pin["sha256"])
            public_bases.verify_file(image, pin, b"QFI\xfb")
            vhdx = artifacts / f"ubuntu_{version.replace('.', '')}_arm64.vhdx"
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
        self.command("core-pull", ["docker", "pull", "--platform", "linux/arm64", CORE])
        core = self.inspect(CORE)
        if core["Architecture"] != "arm64":
            raise RuntimeError("Public core is not linux/arm64")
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
                if not elf_is_aarch64(stream.read(20)):
                    raise RuntimeError("Candidate binary is not an aarch64 ELF")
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
        if not any(name.endswith(".aarch64.rpm") for name in rpms):
            raise RuntimeError("Packager produced no aarch64 RPMs")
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
                if not elf_is_aarch64(stream.read(20)):
                    raise RuntimeError(f"Go tool {name} is not an aarch64 ELF")
            target = checkout / "bin" / name
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(0o755)
            staged[name] = public_bases.sha256(target)
        self.result["goToolsStaged"] = staged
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
            raise RuntimeError("Image Customizer arm64 identity differs from pin")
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
                self.result["images"][name] = {"status": "BLOCKED", "error": "arm64 RPM build failed"}
                continue
            if needs_ssh and vm_error:
                self.result["images"][name] = {"status": "FAIL", "error": "VM recipe copy failed: " + vm_error}
                continue
            try:
                self.result["images"][name] = self.image(checkout, bases, rpms, spec, vm_config)
            except Exception as error:
                self.result["images"][name] = {"status": "FAIL", "error": repr(error)}
            self.persist()
        if self.output(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=no"]).strip():
            raise RuntimeError("Candidate tracked source changed during the build")
        statuses = [item["status"] for item in self.result["images"].values()]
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
        baseline = self.result.get("loopBaseline")
        if baseline is None:
            self.result["loopCleanup"] = "No baseline recorded before any build step; nothing detached"
        else:
            known = {tuple(item[:3]) for item in baseline}
            added = [item for item in self.loops() if tuple(item[:3]) not in known]
            for name, *_ in added:
                subprocess.run(["sudo", "-n", "losetup", "--detach", name], capture_output=True, timeout=120)
            remaining = [item for item in self.loops() if tuple(item[:3]) not in known]
            self.result["loopCleanup"] = {"detached": added, "remaining": remaining}
            if remaining:
                problems.append("job loop devices remain attached")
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
    args = parser.parse_args()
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
    build = Build(args.source, args.reports, args.images)
    try:
        build.run()
    except Exception as error:
        build.result.update(status="FAIL", error=repr(error))
    finally:
        build.cleanup()
    print(json.dumps({k: build.result.get(k) for k in ("status", "rpmStatus", "error")}))
    for name, item in build.result["images"].items():
        print(f"IMAGE {name}: {item['status']} {item.get('error', '')}")
    if build.result["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
