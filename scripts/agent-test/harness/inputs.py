"""Fetch pinned public inputs: signed Ubuntu cloud images and digest-pinned containers.

Azure Linux base images are not fetched here; Tailor resolves them from pinned
oci: sources. Every input is pinned by digest and size. Fetches retry only on
HTTP 429, 5xx and connection resets; any digest, size or signature mismatch
fails at once.
"""

import json
import os
from pathlib import Path
import shutil
import stat
import time
import urllib.error
import urllib.parse
import urllib.request

from . import common

FETCH_BACKOFF_SECONDS = (10, 30, 90)
FETCH_TIMEOUT_SECONDS = 60
SUMS_LIMIT = 1024 * 1024
KEY = Path(__file__).resolve().parent.parent / "inputs/ubuntu-cloud-images-key.asc"
KEY_SHA256 = "927138de292fac4d861105a052cf56e9c5921987da385c844d88f34d19b39ab0"
# Canonical's cloud-image signing key fingerprint.
SIGNER = "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81"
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


def stage_ubuntu(version, pin, work, artifacts, reports, gpg, command):
    base = (
        f"https://cloud-images.ubuntu.com/releases/server/{version}/{pin['release']}/"
    )
    for name in ("SHA256SUMS", "SHA256SUMS.gpg"):
        download(base + name, work / name, SUMS_LIMIT)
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


def stage_ubuntu_images(root, reports, command, result, save):
    """Stage the pinned Ubuntu cloud images under the job root; return their directory.

    command(name, argv) must log to reports/<name>.log (see common.run). Only
    direct-streaming lanes need these images (about 1.3 GB).
    """
    artifacts = root / "artifacts"
    artifacts.mkdir()
    downloads = root / "public-inputs"
    downloads.mkdir()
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
    inputs = result.setdefault("inputs", {})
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
