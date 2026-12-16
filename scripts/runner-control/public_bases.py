"""Stage public amd64 test inputs without invoking Make, Azure or guest tools."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import coverage_replay as replay
import source_only as common

VERSION = "3.0.20261116"
FETCH_BACKOFF_SECONDS = (10, 30, 90)
ORAS_SHA256 = "6cdc692f929100feb08aa8de584d02f7bcc30ec7d88bc2adc2054d782db57c64"
KEY_SHA256 = "927138de292fac4d861105a052cf56e9c5921987da385c844d88f34d19b39ab0"
SIGNER = "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81"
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
# Pinned images stay published in these dated directories after release/ rotates.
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


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def public_url(url):
    parts = urllib.parse.urlsplit(url)
    return parts._replace(netloc=parts.hostname or "", query="", fragment="").geturl()


def download(url, path, limit, expected=None):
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
                with urllib.request.urlopen(url, timeout=60) as response:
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
                print(
                    f"PUBLIC_FETCH attempt={attempt}/{attempts} url={requested} "
                    f"status={'RETRY' if retry else 'FAIL'} reason={reason}"
                    + (
                        f" backoff_seconds={FETCH_BACKOFF_SECONDS[attempt - 1]}"
                        if retry
                        else ""
                    ),
                    flush=True,
                )
                if not retry:
                    raise
                time.sleep(FETCH_BACKOFF_SECONDS[attempt - 1])
            else:
                print(
                    f"PUBLIC_FETCH attempt={attempt}/{attempts} url={requested} status=RECEIVED bytes={count}",
                    flush=True,
                )
                break
    if expected is not None and (count != limit or sha256(path) != expected):
        raise RuntimeError(f"Public download pin mismatch: {path.name}")


def manifest(name, digest, directory):
    path = directory / f"{digest}.json"
    request = urllib.request.Request(
        REGISTRY + name + "/manifests/sha256:" + digest,
        headers={
            "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"
        },
    )
    download(request, path, 1024 * 1024)
    if sha256(path) != digest:
        raise RuntimeError("MCR descriptor digest mismatch")
    return json.loads(path.read_text())


def verify_file(path, pin, magic):
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_nlink != 1
        or metadata.st_size != pin["bytes"]
        or sha256(path) != pin["sha256"]
    ):
        raise RuntimeError(f"Staged input identity/hash differs: {path.name}")
    with path.open("rb") as stream:
        if stream.read(len(magic)) != magic:
            raise RuntimeError(f"Staged input header differs: {path.name}")
    return {"bytes": metadata.st_size, "sha256": pin["sha256"]}


def private_oras(root):
    archive = root / "oras.tar.gz"
    download(
        "https://github.com/oras-project/oras/releases/download/v1.3.0/oras_1.3.0_linux_amd64.tar.gz",
        archive,
        32 * 1024 * 1024,
    )
    if sha256(archive) != ORAS_SHA256:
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


def stage_bases(root, reports, command, result, save, ubuntu=True):
    """Keep inputs under the caller's owned DATA root for stock image recipes.

    Ubuntu cloud images are only needed by the direct-streaming route; the
    stock cohort skips them so a rotated upstream release cannot block it.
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
        "binarySha256": sha256(oras),
    }
    inputs = result["inputs"] = {}
    for name, pin in MCR.items():
        work = downloads / name
        work.mkdir()
        index = manifest(name, pin["index"], work)
        selected = [
            item
            for item in index["manifests"]
            if item["platform"] == {"architecture": "amd64", "os": "linux"}
        ]
        if len(selected) != 1 or selected[0]["digest"] != "sha256:" + pin["manifest"]:
            raise RuntimeError("Approved MCR amd64 platform differs")
        descriptor = manifest(name, pin["manifest"], work)
        layers = descriptor["layers"]
        titles = [
            item["annotations"]["org.opencontainers.image.title"] for item in layers
        ]
        if sorted(titles) != [
            "image.vhdx",
            "image.vhdx.spdx.json",
            "image.vhdx.spdx.json.sig",
        ]:
            raise RuntimeError("MCR layer names differ from the bounded input set")
        image = next(
            item
            for item in layers
            if item["annotations"]["org.opencontainers.image.title"] == "image.vhdx"
        )
        if (
            image["size"] != pin["bytes"]
            or image["digest"] != "sha256:" + pin["sha256"]
        ):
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
        for layer in layers:
            path = output / layer["annotations"]["org.opencontainers.image.title"]
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_size != layer["size"]
                or sha256(path) != layer["digest"].removeprefix("sha256:")
            ):
                raise RuntimeError("MCR pulled layer type/identity/hash differs")
        identity = verify_file(output / "image.vhdx", pin, b"vhdxfile")
        targets = []
        for target in pin["targets"]:
            destination = artifacts / target
            with (output / "image.vhdx").open("rb") as source, destination.open(
                "xb"
            ) as out:
                shutil.copyfileobj(source, out)
            verify_file(destination, pin, b"vhdxfile")
            targets.append(str(destination))
        inputs[name] = {
            **identity,
            "reference": reference,
            "indexDigest": "sha256:" + pin["index"],
            "version": VERSION,
            "format": "vhdx",
            "targets": targets,
            "sbomSignature": "SBOM and signature file digests verified; no signature trust claim",
        }
        save()
    if not ubuntu:
        result["ubuntuInputs"] = "Not staged: stock cohort uses only MCR bases"
        save()
        return artifacts
    key = Path(__file__).parent / "inputs/ubuntu-2404/key.asc"
    if sha256(key) != KEY_SHA256:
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
    command("canonical-key", gpg + ["--import", str(key)])
    for version, pin in UBUNTU.items():
        work = downloads / ("ubuntu-" + version)
        work.mkdir()
        # Dated directories never rotate; releases/<ver>/release/ does (I25).
        base = f"https://cloud-images.ubuntu.com/releases/server/{version}/{pin['release']}/"
        for name in ("SHA256SUMS", "SHA256SUMS.gpg"):
            download(base + name, work / name, 1024 * 1024)
        name = f"ubuntu-{version}-server-cloudimg-amd64.img"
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
        signature = (reports / f"canonical-signature-{version}.log").read_text()
        if not any(
            line.startswith("[GNUPG:] VALIDSIG ")
            and (line.split()[2] == SIGNER or line.split()[-1] == SIGNER)
            for line in signature.splitlines()
        ):
            raise RuntimeError("Canonical signature did not use the pinned signer")
        matches = [
            line.split()[0]
            for line in (work / "SHA256SUMS").read_text().splitlines()
            if line.endswith(" *" + name) or line.endswith("  " + name)
        ]
        if matches != [pin["sha256"]]:
            raise RuntimeError("Signed Ubuntu checksum differs from approved input")
        for metadata in ("SHA256SUMS", "SHA256SUMS.gpg"):
            with (work / metadata).open("rb") as source, (
                reports / f"ubuntu-{version}-{metadata}"
            ).open("xb") as out:
                shutil.copyfileobj(source, out)
        destination = artifacts / name
        download(base + name, destination, pin["bytes"], pin["sha256"])
        inputs["ubuntu-" + version] = {
            **verify_file(destination, pin, b"QFI\xfb"),
            "url": base + name,
            "format": "qcow2",
            "target": str(destination),
            "signer": SIGNER,
            "sumsSha256": sha256(work / "SHA256SUMS"),
            "signatureSha256": sha256(work / "SHA256SUMS.gpg"),
            "vhdxConversion": "Not performed during input staging; use existing isolated qemu conversion during image preparation",
        }
        save()
    return artifacts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--cleanup-only", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    expected = Path(os.environ["RUNNER_TEMP"]) / (
        f"trident-public-bases-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    if args.reports != expected or args.reports.is_symlink():
        raise RuntimeError("Unexpected public staging reports path")
    summary = args.reports / "summary.json"
    if args.cleanup_only:
        if not summary.exists():
            if common.tooling_root().exists():
                raise RuntimeError("Cleanup needs the durable staging summary")
            return
        result = json.loads(summary.read_text())
        if (
            result["control"] != os.environ["GITHUB_SHA"]
            or result["candidate"] != common.CANDIDATE
        ):
            raise RuntimeError("Unexpected public staging cleanup identity")
    else:
        args.reports.mkdir()
        result = {
            "candidate": common.CANDIDATE,
            "control": os.environ["GITHUB_SHA"],
            "status": "BLOCKED",
            "stagingStatus": "BLOCKED",
            "scope": "Public amd64 input staging only; no Make, Azure, container, mount or guest operations",
            "commands": {},
            "before": replay.state(source),
        }

    def save():
        with tempfile.NamedTemporaryFile(
            mode="w", dir=args.reports, delete=False
        ) as out:
            json.dump(result, out, indent=2)
            out.flush()
            os.fsync(out.fileno())
            temporary = Path(out.name)
        temporary.replace(summary)

    def cleanup(label):
        result[label] = {"status": "FAIL", "postState": replay.state(source)}
        save()
        try:
            result[label]["tooling"] = common.cleanup_tooling(args.reports)
            result[label]["afterState"] = replay.state(source)
            for key in ("postState", "afterState"):
                result[label][key + "Verified"] = result[label][key] == result["before"]
            if not all(
                result[label][key + "Verified"] for key in ("postState", "afterState")
            ):
                raise RuntimeError(
                    "Staging source/security/global/DATA-parent invariants changed"
                )
            result[label]["status"] = "PASS"
        except (OSError, RuntimeError) as error:
            result["status"] = "FAIL"
            result[label]["error"] = {
                "type": type(error).__name__,
                "message": str(error),
            }
            raise
        finally:
            save()

    save()
    if args.cleanup_only:
        cleanup("alwaysCleanup")
        if result["status"] != "PASS":
            raise RuntimeError("Original public staging did not pass")
        return
    try:
        if (
            os.environ["SOURCE_CANDIDATE"] != common.CANDIDATE
            or result["before"]["candidate"] != common.CANDIDATE
            or result["before"]["source"]
            or platform.system() != "Linux"
            or platform.machine() != "x86_64"
            or os.getuid() == 0
        ):
            raise RuntimeError("Requires clean frozen candidate on nonroot Linux amd64")
        missing = [
            name for name in ("gpg", "git", "findmnt", "sudo") if not shutil.which(name)
        ]
        if missing:
            raise RuntimeError(f"Missing existing staging prerequisites: {missing}")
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
        allocation = result["allocation"] = {"setup": {}}
        if not common.allocate_tooling(args.reports, env, allocation):
            raise RuntimeError(allocation["blocked"])
        root = common.tooling_root()
        env = common.isolated_environment(root, env)

        def command(name, argv):
            result["commands"][name] = common.run(
                root / "work", args.reports, name, argv, env
            )
            save()
            if result["commands"][name]["status"] != "PASS":
                raise RuntimeError(f"Public staging command failed: {name}")

        started = time.monotonic()
        stage_bases(root, args.reports, command, result, save)
        result["stagingSeconds"] = time.monotonic() - started
        result["stagingStatus"] = "PASS"
        result["status"] = "PASS"
        save()
    except (OSError, RuntimeError, ValueError, KeyError, tarfile.TarError) as error:
        result["error"] = {"type": type(error).__name__, "message": str(error)}
        save()
        raise
    finally:
        cleanup("cleanup")


if __name__ == "__main__":
    main()
