"""Fetch pinned public inputs: MCR base images by digest and signed Ubuntu images.

Every input is pinned by digest and size. Fetches retry only on HTTP 429, 5xx
and connection resets; any digest, size or signature mismatch fails at once.
"""

import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

from . import common

FETCH_BACKOFF_SECONDS = (10, 30, 90)
FETCH_TIMEOUT_SECONDS = 60
MANIFEST_LIMIT = 1024 * 1024
ORAS_URL = (
    "https://github.com/oras-project/oras/releases/download/v1.3.0/"
    "oras_1.3.0_linux_amd64.tar.gz"
)
ORAS_SHA256 = "6cdc692f929100feb08aa8de584d02f7bcc30ec7d88bc2adc2054d782db57c64"
ORAS_LIMIT = 32 * 1024**2
KEY = Path(__file__).resolve().parent.parent / "inputs/ubuntu-cloud-images-key.asc"
KEY_SHA256 = "927138de292fac4d861105a052cf56e9c5921987da385c844d88f34d19b39ab0"
# Canonical's cloud-image signing key fingerprint.
SIGNER = "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81"
VERSION = "3.0.20261116"
REGISTRY = "https://mcr.microsoft.com/v2/azurelinux/3.0/image/"
MCR = {
    "baremetal": {
        "index": "e6a71f32bfce7feaf8e40493d983e9f1b6ef7d29765c4ec70d0fc76c6aaa7604",
        "manifest": "4992d6eda0e1a1befda1401f42b6fb3f00996a7577352b1837c364bb21e36e69",
        "sha256": "ea51cf499987e92d083716f71b20bd1523c58e02f3a5aac734f992c74ebcbe8e",
        "bytes": 752877568,
        "targets": ["baremetal.vhdx"],
    },
    "minimal-os": {
        "index": "d296c4311a16c6ffbd8759d7a3203d5a38c1be96463aad7ea32cf7e936c2d1e5",
        "manifest": "4a99352f87ead25691b8e32ccd20bdccd62a70bdd638b5cefed448df07f5ab05",
        "sha256": "a515f28f1579c30eb0e62d1a9c5c7fb592652c04b0291a35f1b61b7b3ab1fb7d",
        "bytes": 520093696,
        "targets": ["qemu_guest.vhdx", "minimal.vhdx"],
    },
}
MCR_LAYERS = ["image.vhdx", "image.vhdx.spdx.json", "image.vhdx.spdx.json.sig"]
# Dated directories keep their images; releases/<ver>/release/ rotates (I25).
UBUNTU = {
    "22.04": {
        "release": "release-20261109",
        "sha256": "77d19e53656f87c95f1f6c6be59c789083b3f77fa08f9d88011ee04085c61f87",
        "bytes": 717777408,
    },
    "24.04": {
        "release": "release-20261017",
        "sha256": "04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94",
        "bytes": 621284352,
    },
}
VHDX_MAGIC = b"vhdxfile"
QCOW2_MAGIC = b"QFI\xfb"


def public_url(url):
    """URL for logs: no credentials, query or fragment."""
    parts = urllib.parse.urlsplit(url)
    return parts._replace(netloc=parts.hostname or "", query="", fragment="").geturl()


def download(url, path, limit, expected=None):
    """Fetch url into a new file; with expected, the size must equal limit."""
    requested = public_url(
        url.full_url if isinstance(url, urllib.request.Request) else url
    )
    attempts = len(FETCH_BACKOFF_SECONDS) + 1
    # Keep one exclusively created inode; retries cannot overwrite a preexisting path.
    with path.open("xb") as out:
        for attempt in range(1, attempts + 1):
            print(
                f"PUBLIC_FETCH attempt={attempt}/{attempts} url={requested} status=START",
                flush=True,
            )
            out.seek(0)
            out.truncate()
            count = 0
            try:
                with urllib.request.urlopen(
                    url, timeout=FETCH_TIMEOUT_SECONDS
                ) as response:
                    while chunk := response.read(1024 * 1024):
                        count += len(chunk)
                        if count > limit:
                            raise RuntimeError(
                                f"Public download exceeds bound: {path.name}"
                            )
                        out.write(chunk)
            except (urllib.error.URLError, ConnectionResetError) as error:
                if isinstance(error, urllib.error.HTTPError):
                    transient = error.code == 429 or 500 <= error.code < 600
                    reason = f"HTTP_{error.code} response={public_url(error.geturl())}"
                    error.close()
                else:
                    transient = isinstance(error, ConnectionResetError) or isinstance(
                        error.reason, ConnectionResetError
                    )
                    reason = "CONNECTION_RESET" if transient else "URL_ERROR"
                retry = transient and attempt < attempts
                backoff = (
                    f" backoff_seconds={FETCH_BACKOFF_SECONDS[attempt - 1]}"
                    if retry
                    else ""
                )
                print(
                    f"PUBLIC_FETCH attempt={attempt}/{attempts} url={requested} "
                    f"status={'RETRY' if retry else 'FAIL'} reason={reason}{backoff}",
                    flush=True,
                )
                if not retry:
                    raise
                time.sleep(FETCH_BACKOFF_SECONDS[attempt - 1])
            else:
                print(
                    f"PUBLIC_FETCH attempt={attempt}/{attempts} url={requested} "
                    f"status=RECEIVED bytes={count}",
                    flush=True,
                )
                break
    if expected is not None and (count != limit or common.digest(path) != expected):
        raise RuntimeError(f"Public download pin mismatch: {path.name}")


def manifest(name, digest, directory):
    path = directory / f"{digest}.json"
    request = urllib.request.Request(
        REGISTRY + name + "/manifests/sha256:" + digest,
        headers={
            "Accept": "application/vnd.oci.image.index.v1+json, "
            "application/vnd.oci.image.manifest.v1+json"
        },
    )
    download(request, path, MANIFEST_LIMIT)
    if common.digest(path) != digest:
        raise RuntimeError("MCR descriptor digest mismatch")
    return json.loads(path.read_text())


def verify_file(path, pin, magic):
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_nlink != 1
        or metadata.st_size != pin["bytes"]
        or common.digest(path) != pin["sha256"]
    ):
        raise RuntimeError(f"Staged input identity/hash differs: {path.name}")
    with path.open("rb") as stream:
        if stream.read(len(magic)) != magic:
            raise RuntimeError(f"Staged input header differs: {path.name}")
    return {"bytes": metadata.st_size, "sha256": pin["sha256"]}


def private_oras(root):
    archive = root / "oras.tar.gz"
    download(ORAS_URL, archive, ORAS_LIMIT)
    if common.digest(archive) != ORAS_SHA256:
        raise RuntimeError("Pinned public ORAS archive differs")
    executable = root / "oras"
    with tarfile.open(archive, "r:gz") as package:
        matches = [member for member in package.getmembers() if member.name == "oras"]
        if (
            len(matches) != 1
            or not matches[0].isfile()
            or matches[0].size > 64 * 1024**2
        ):
            raise RuntimeError("Expected one bounded regular ORAS executable")
        with package.extractfile(matches[0]) as source, executable.open("xb") as out:
            shutil.copyfileobj(source, out)
    executable.chmod(0o700)
    return executable


def stage_mcr(name, pin, work, artifacts, oras, command):
    index = manifest(name, pin["index"], work)
    selected = [
        item
        for item in index["manifests"]
        if item["platform"] == {"architecture": "amd64", "os": "linux"}
    ]
    if len(selected) != 1 or selected[0]["digest"] != "sha256:" + pin["manifest"]:
        raise RuntimeError("Approved MCR amd64 platform differs")
    layers = manifest(name, pin["manifest"], work)["layers"]
    titles = [item["annotations"]["org.opencontainers.image.title"] for item in layers]
    if sorted(titles) != MCR_LAYERS:
        raise RuntimeError("MCR layer names differ from the bounded input set")
    image = layers[titles.index("image.vhdx")]
    if image["size"] != pin["bytes"] or image["digest"] != "sha256:" + pin["sha256"]:
        raise RuntimeError("Approved MCR VHDX layer differs")
    output = work / "pull"
    reference = (
        f"mcr.microsoft.com/azurelinux/3.0/image/{name}@sha256:{pin['manifest']}"
    )
    command(
        f"oras-{name}",
        [
            str(oras),
            "pull",
            reference,
            "--output",
            str(output),
            "--platform",
            "linux/amd64",
        ],
    )
    if sorted(path.name for path in output.iterdir()) != sorted(titles):
        raise RuntimeError("ORAS produced an unexpected file set")
    for layer, title in zip(layers, titles):
        verify_file(
            output / title,
            {"bytes": layer["size"], "sha256": layer["digest"].removeprefix("sha256:")},
            b"",
        )
    identity = verify_file(output / "image.vhdx", pin, VHDX_MAGIC)
    targets = []
    for target in pin["targets"]:
        destination = artifacts / target
        with (output / "image.vhdx").open("rb") as source, destination.open(
            "xb"
        ) as out:
            shutil.copyfileobj(source, out)
        verify_file(destination, pin, VHDX_MAGIC)
        targets.append(str(destination))
    return {
        **identity,
        "reference": reference,
        "indexDigest": "sha256:" + pin["index"],
        "version": VERSION,
        "format": "vhdx",
        "targets": targets,
        "sbomSignature": "SBOM and signature file digests verified; no signature trust claim",
    }


def stage_ubuntu(version, pin, work, artifacts, reports, gpg, command):
    base = (
        f"https://cloud-images.ubuntu.com/releases/server/{version}/{pin['release']}/"
    )
    for name in ("SHA256SUMS", "SHA256SUMS.gpg"):
        download(base + name, work / name, MANIFEST_LIMIT)
    image = f"ubuntu-{version}-server-cloudimg-amd64.img"
    command(
        "canonical-signature-" + version,
        gpg
        + [
            "--status-fd",
            "1",
            "--verify",
            str(work / "SHA256SUMS.gpg"),
            str(work / "SHA256SUMS"),
        ],
    )
    status = (reports / f"canonical-signature-{version}.log").read_text()
    if not any(
        line.startswith("[GNUPG:] VALIDSIG ")
        and (line.split()[2] == SIGNER or line.split()[-1] == SIGNER)
        for line in status.splitlines()
    ):
        raise RuntimeError("Canonical signature did not use the pinned signer")
    matches = [
        line.split()[0]
        for line in (work / "SHA256SUMS").read_text().splitlines()
        if line.endswith(" *" + image) or line.endswith("  " + image)
    ]
    if matches != [pin["sha256"]]:
        raise RuntimeError("Signed Ubuntu checksum differs from approved input")
    for metadata in ("SHA256SUMS", "SHA256SUMS.gpg"):
        with (work / metadata).open("rb") as source, (
            reports / f"ubuntu-{version}-{metadata}"
        ).open("xb") as out:
            shutil.copyfileobj(source, out)
    destination = artifacts / image
    download(base + image, destination, pin["bytes"], pin["sha256"])
    return {
        **verify_file(destination, pin, QCOW2_MAGIC),
        "url": base + image,
        "format": "qcow2",
        "target": str(destination),
        "signer": SIGNER,
        "sumsSha256": common.digest(work / "SHA256SUMS"),
        "signatureSha256": common.digest(work / "SHA256SUMS.gpg"),
    }


def stage_bases(root, reports, command, result, save, ubuntu=False):
    """Stage pinned inputs under the job root; return the artifacts directory.

    command(name, argv) must log to reports/<name>.log (see common.run).
    Ubuntu images (about 1.3 GB) are only needed by direct-streaming lanes.
    """
    artifacts = root / "artifacts"
    artifacts.mkdir()
    downloads = root / "public-inputs"
    downloads.mkdir()
    oras = private_oras(downloads)
    command("oras-version", [str(oras), "version"])
    result["oras"] = {
        "version": "1.3.0",
        "archiveSha256": ORAS_SHA256,
        "binarySha256": common.digest(oras),
    }
    inputs = result["inputs"] = {}
    for name, pin in MCR.items():
        work = downloads / name
        work.mkdir()
        inputs[name] = stage_mcr(name, pin, work, artifacts, oras, command)
        save()
    if not ubuntu:
        result["ubuntuInputs"] = "Not staged: this lane uses only MCR bases"
        save()
        return artifacts
    if common.digest(KEY) != KEY_SHA256:
        raise RuntimeError("Canonical public signing key pin differs")
    gnupg = downloads / "gnupg"
    gnupg.mkdir(mode=0o700)
    gpg = [
        "gpg",
        "--no-options",
        "--no-autostart",
        "--batch",
        "--homedir",
        str(gnupg),
        "--no-auto-key-retrieve",
    ]
    command("canonical-key", gpg + ["--import", str(KEY)])
    for version, pin in UBUNTU.items():
        work = downloads / ("ubuntu-" + version)
        work.mkdir()
        inputs["ubuntu-" + version] = stage_ubuntu(
            version, pin, work, artifacts, reports, gpg, command
        )
        save()
    return artifacts


def image_identity_ok(info, reference, config_id, architecture):
    """Check `docker image inspect` output against a digest-pinned reference.

    Docker 29's containerd image store reports the manifest digest as Id; the
    classic store reports the config digest. Both bind the same pin (I27).
    """
    return (
        info.get("Id") in (config_id, reference.split("@", 1)[1])
        and info.get("Architecture") == architecture
        and reference in info.get("RepoDigests", [])
    )


def pull_image(reference, config_id, architecture, reports, command):
    """docker pull a digest-pinned reference and verify the local image identity."""
    if "@sha256:" not in reference:
        raise RuntimeError("Container references must be pinned by digest")
    repository, digest = reference.rsplit("/", 1)[-1].split("@sha256:", 1)
    slug = f"{repository}-{digest[:12]}"
    command(f"image-pull-{slug}", ["docker", "pull", reference])
    command(f"image-inspect-{slug}", ["docker", "image", "inspect", reference])
    values = json.loads((reports / f"image-inspect-{slug}.log").read_text())
    if len(values) != 1 or not image_identity_ok(
        values[0], reference, config_id, architecture
    ):
        raise RuntimeError(f"Container image identity differs: {slug}")
    return {"reference": reference, "id": values[0]["Id"]}
