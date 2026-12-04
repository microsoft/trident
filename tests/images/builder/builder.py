import errno
import logging
import os
from pathlib import Path
import shutil
import subprocess

import yaml

log = logging.getLogger(__name__)


def _copy_file(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and os.path.samefile(source, destination):
        return
    subprocess.run(
        [
            "cp",
            "--reflink=auto",
            "--sparse=always",
            "--preserve=mode,timestamps",
            "--",
            str(source),
            str(destination),
        ],
        check=True,
    )


def _link_file(source, destination):
    try:
        os.link(source.resolve(), destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        _copy_file(source, destination)


def _stage_rpms(source, destination, distro, architecture):
    destination.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError("The isolated RPM directory must not be a symlink.")
    for path in destination.rglob("*.rpm"):
        path.unlink()
    count = 0
    for path in source.rglob("*.rpm"):
        if any(
            f".{other}." in path.name for other in ["azl3", "azl4"] if other != distro
        ):
            continue
        if not path.name.endswith((f".{architecture}.rpm", ".noarch.rpm")):
            continue
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        _link_file(path, target)
        count += 1
    return count


def _stage_ssh_key(root, workspace, image, output_dir, dry_run=False):
    if not image.ssh_key:
        return
    staged = root / image.full_yaml_path().parent / image.ssh_key
    private = root / "artifacts/id_rsa"
    if dry_run and not private.exists() and not staged.exists():
        private = workspace / "artifacts/dry-run-id_rsa"
    public = private.with_suffix(".pub")
    if not staged.exists():
        if not private.exists():
            private.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    "ssh-keygen",
                    "-t",
                    "rsa",
                    "-b",
                    "2048",
                    "-f",
                    str(private),
                    "-q",
                    "-N",
                    "",
                ],
                check=True,
            )
        actual = subprocess.check_output(["ssh-keygen", "-y", "-f", str(private)])
        if public.exists():
            assert (
                public.read_bytes().split()[:2] == actual.split()[:2]
            ), "SSH key pair does not match."
        else:
            public.write_bytes(actual)
        staged = public
    destination = workspace / image.full_yaml_path().parent / image.ssh_key
    _copy_file(staged, destination)
    if dry_run:
        return
    if private.exists():
        actual = subprocess.check_output(["ssh-keygen", "-y", "-f", str(private)])
        if staged.read_bytes().split()[:2] == actual.split()[:2]:
            _copy_file(private, output_dir / f"key_{image.name}_private.pem")
            (output_dir / f"key_{image.name}_private.pem").chmod(0o600)
            _copy_file(staged, output_dir / f"key_{image.name}_public.pub")
            return
    log.warning(
        "Using the staged public SSH key; retain its corresponding private key."
    )


def _stage_live_assets(root, workspace, image):
    if image.tailor_image not in {"trident-mos", "trident-streaming-installer"} or (
        image.tailor_image == "trident-mos" and "_container_" in image.tailor_cell
    ):
        return
    common = workspace / "tests/images/tailor/common/files"
    binary = root / "bin/rcp-agent"
    _copy_file(binary, workspace / "bin/rcp-agent")
    _copy_file(binary, common / "rcp-agent")
    _copy_file(binary, workspace / "tests/images/tailor/trident-mos/files/rcp-agent")
    service = root / "tools/cmd/rcp-agent/rcp-agent.service"
    _copy_file(service, workspace / "tools/cmd/rcp-agent/rcp-agent.service")
    _copy_file(service, common / "rcp-agent.service")
    if image.tailor_image != "trident-mos":
        return
    for name in ["trident-install.service", "tridentd.socket", "tridentd.service"]:
        _copy_file(root / "packaging/systemd" / name, common / "mos/systemd" / name)
    _copy_file(service, common / "mos/systemd/rcp-agent.service")
    for suffix in ["if", "fc", "te"]:
        name = f"trident.{suffix}"
        _copy_file(
            root / "packaging/selinux-policy-trident" / name,
            common / "mos/selinux-policy" / name,
        )
    shutil.copytree(
        root / "packaging/static-pcrlock-files",
        common / "mos/static-pcrlock-files",
        dirs_exist_ok=True,
    )


def build_image(
    *,
    container_image,
    image,
    output_dir,
    artifacts,
    clones=1,
    image_architecture=None,
    dry_run=False,
    force=False,
):
    """Build a public alias through Tailor using a distro-isolated local workspace."""
    import fcntl

    root = Path.cwd()
    if image_architecture and image_architecture != image.architecture.value:
        raise ValueError(
            f"{image.name} requires architecture {image.architecture.value}."
        )
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    distro = "azl4" if "_azl4_" in image.tailor_cell else "azl3"
    architecture = "aarch64" if image.architecture.value == "arm64" else "x86_64"
    workspace = root / "artifacts/tailor-local" / f"{distro}-{image.architecture.value}"
    workspace.mkdir(parents=True, exist_ok=True)
    with (workspace / ".build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = root / "tests/images/tailor"
        target = workspace / "tests/images/tailor"
        shutil.copytree(
            original,
            target,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".tailor", "*.ic.yaml"),
        )
        base = root / image.base_image.path
        if not base.is_file():
            raise FileNotFoundError(
                f"Stage the genuine base input at {image.base_image.path}."
            )
        base_target = workspace / image.base_image.path
        base_target.parent.mkdir(parents=True, exist_ok=True)
        if not base_target.exists() or not os.path.samefile(base, base_target):
            base_target.unlink(missing_ok=True)
            _link_file(base, base_target)
        rpm_count = _stage_rpms(
            root / "bin/RPMS", workspace / "bin/RPMS", distro, architecture
        )
        _stage_rpms(
            root / "artifacts/rpm-overrides",
            workspace / "artifacts/rpm-overrides",
            distro,
            architecture,
        )
        if image.requires_trident and not rpm_count:
            raise FileNotFoundError(
                f"Stage matching {distro}/{architecture} Trident RPMs in bin/RPMS."
            )
        _stage_ssh_key(root, workspace, image, output_dir, dry_run=dry_run)
        _stage_live_assets(root, workspace, image)
        manifest_path = target / "tailor.yaml"
        if container_image:
            manifest = yaml.safe_load(manifest_path.read_text())
            toolchain = (
                "acl-imagecustomizer"
                if image.tailor_image == "acl"
                else (manifest["toolchains"]["default"])
            )
            entry = next(
                item
                for item in manifest["toolchains"]["entries"]
                if item["name"] == toolchain
            )
            entry["container"] = container_image
            if "@" not in container_image and ":" in container_image.rsplit("/", 1)[-1]:
                entry["container"], entry["tag"] = container_image.rsplit(":", 1)
            else:
                entry["tag"] = "latest"
            entry["pull"] = "never" if entry["tag"] in {"dev", "local"} else "missing"
            manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False))
        build_dir = workspace / "outputs"
        command = [
            str(root / "bin/tailor"),
            "--manifest",
            str(manifest_path),
            "--log-dir",
            str(output_dir / "logs"),
            "build",
            image.tailor_image,
            "--cell",
            image.tailor_cell,
            "--clones",
            str(clones),
            "--output-dir",
            str(build_dir),
        ]
        if force:
            command.append("--force")
        if dry_run:
            command.append("--dry-run")
        subprocess.run(command, cwd=workspace, check=True)
        if dry_run:
            return
        extension = image.output_format.ext()
        for index in range(clones):
            source_suffix = f"_clone{index}" if clones > 1 else ""
            public_suffix = f"_{index}" if clones > 1 else ""
            _copy_file(
                build_dir / f"{image.tailor_cell}{source_suffix}.{extension}",
                output_dir / f"{image.name}{public_suffix}.{extension}",
            )
        certificate = build_dir / f"{image.tailor_cell}.ca_cert.pem"
        if certificate.is_file():
            _copy_file(certificate, output_dir / "ca_cert.pem")
