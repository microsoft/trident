#!/usr/bin/env python3
"""Stage a pipeline-owned AZL4 disk for a source-less Tailor catalogue slot."""

import argparse
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import subprocess
import urllib.request
import uuid

DEFAULT_OCI = "mcr.microsoft.com/azurelinux/catalog/minimal-os:4"
CHUNK = 1024 * 1024
MAX_DISK = 64 * 1024**3


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            value.update(chunk)
    return value.hexdigest()


def fetch(url, destination, descriptor=None):
    value = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(url, timeout=120) as source, destination.open(
        "wb"
    ) as target:
        for chunk in iter(lambda: source.read(CHUNK), b""):
            size += len(chunk)
            if size > MAX_DISK or (descriptor and size > descriptor["size"]):
                raise ValueError("Registry payload exceeds expected size")
            value.update(chunk)
            target.write(chunk)
    checksum = "sha256:" + value.hexdigest()
    if descriptor and (checksum != descriptor["digest"] or size != descriptor["size"]):
        raise ValueError("Registry payload size/digest mismatch")
    return checksum


def manifest(url, expected=None):
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"
        },
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        payload = response.read(4 * CHUNK + 1)
    if len(payload) > 4 * CHUNK:
        raise ValueError("Registry manifest too large")
    checksum = "sha256:" + hashlib.sha256(payload).hexdigest()
    if expected and checksum != expected:
        raise ValueError("Registry manifest digest mismatch")
    return json.loads(payload), checksum


def acquire_oci(reference, arch, directory):
    # Only the public minimal-OS repository is supported; no credential handling.
    match = re.fullmatch(
        r"mcr\.microsoft\.com/azurelinux/catalog/minimal-os(?::([\w.-]+)|@(sha256:[0-9a-f]{64}))",
        reference,
    )
    if not match:
        raise ValueError("Expected a public MCR minimal-os tag or SHA256 digest")
    selector = match[1] or match[2]
    root = "https://mcr.microsoft.com/v2/azurelinux/catalog/minimal-os/"
    index, index_digest = manifest(root + "manifests/" + selector, match[2])
    matches = [
        item
        for item in index.get("manifests", [])
        if item.get("platform", {}).get("os") == "linux"
        and item["platform"].get("architecture") == arch
        and item["platform"].get("variant", "") in ("", "v8" if arch == "arm64" else "")
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected one linux/{arch} manifest in OCI index")
    selected = matches[0]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", selected["digest"]):
        raise ValueError("Unsupported manifest digest")
    image, image_digest = manifest(
        root + "manifests/" + selected["digest"], selected["digest"]
    )
    layers = [
        item
        for item in image.get("layers", [])
        if item.get("annotations", {})
        .get("org.opencontainers.image.title", "")
        .endswith((".vhdx", ".vhdx.xz"))
    ]
    if len(layers) != 1:
        raise ValueError("Expected exactly one VHDX disk layer")
    layer = layers[0]
    if (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", layer["digest"])
        or not isinstance(layer.get("size"), int)
        or layer["size"] <= 0
    ):
        raise ValueError("Invalid disk descriptor")
    title = layer["annotations"]["org.opencontainers.image.title"]
    source = directory / ("source.vhdx.xz" if title.endswith(".xz") else "source.vhdx")
    fetch(root + "blobs/" + layer["digest"], source, layer)
    return source, {
        "kind": "oci",
        "reference": reference,
        "indexDigest": index_digest,
        "manifestDigest": image_digest,
        "layerDigest": layer["digest"],
        "layerSize": layer["size"],
    }


def decode(source, destination, max_disk=MAX_DISK):
    """Reject truncated, concatenated and trailing-data XZ streams before publishing."""
    decoder = (
        lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=256 * 1024**2)
        if source.suffix == ".xz"
        else None
    )
    total = 0
    with source.open("rb") as src, destination.open("wb") as dst:
        for chunk in iter(lambda: src.read(CHUNK), b""):
            if decoder and decoder.eof:
                raise ValueError("Trailing XZ data")
            data = chunk
            while True:
                output = decoder.decompress(data, max_length=CHUNK) if decoder else data
                total += len(output)
                if total > max_disk:
                    raise ValueError("Decoded disk exceeds size limit")
                dst.write(output)
                if not decoder or decoder.needs_input or decoder.eof:
                    break
                data = b""
            if decoder and decoder.unused_data:
                raise ValueError("Trailing XZ data")
        if decoder and not decoder.eof:
            raise ValueError("Truncated XZ stream")
        dst.flush()
        os.fsync(dst.fileno())
    with destination.open("rb") as stream:
        if stream.read(8) != b"vhdxfile":
            raise ValueError("Input is not a VHDX disk")
    info = json.loads(
        subprocess.check_output(
            ["qemu-img", "info", "--output=json", "-f", "vhdx", str(destination)],
            text=True,
        )
    )
    if info.get("format") != "vhdx" or info.get("virtual-size", 0) <= 0:
        raise ValueError("Invalid VHDX disk geometry")
    return total


def stage(
    destination, arch, *, disk=None, source_arch=None, sha256=None, oci=DEFAULT_OCI
):
    if disk is not None and source_arch != arch:
        raise ValueError("Local disk architecture declaration must match the target")
    if sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("Expected a lowercase SHA256 checksum")
    destination = destination.absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    generations = destination.parent / ".azl4-inputs"
    generations.mkdir(exist_ok=True)
    generation = generations / uuid.uuid4().hex
    generation.mkdir()
    pending = destination.with_name(
        destination.name + "." + generation.name + ".pending"
    )
    try:
        if disk is not None:
            source = Path(disk).resolve(strict=True)
            if not source.is_file():
                raise ValueError("Local disk must be a regular file")
            # Snapshot before hashing so provenance describes the bytes actually decoded.
            snapshot = generation / (
                "source.vhdx.xz" if source.suffix == ".xz" else "source.vhdx"
            )
            shutil.copyfile(source, snapshot)
            source = snapshot
            provenance = {
                "kind": "local",
                "path": str(Path(disk).absolute()),
                "declaredArchitecture": source_arch,
            }
        else:
            if sha256 is not None:
                raise ValueError("--sha256 applies only to a local disk")
            source, provenance = acquire_oci(oci, arch, generation)
        source_hash = digest(source)
        if sha256 and source_hash != sha256:
            raise ValueError("Local source SHA256 mismatch")
        output = generation / "image.vhdx"
        size = decode(source, output)
        provenance.update(
            {
                "os": "linux",
                "architecture": arch,
                "sourceSha256": source_hash,
                "decodedSha256": digest(output),
                "decodedSize": size,
            }
        )
        with (generation / "provenance.json").open("w") as stream:
            json.dump(provenance, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        source.unlink()
        # One atomic pointer publishes the validated disk and its immutable provenance.
        pending.symlink_to(os.path.relpath(output, destination.parent))
        pending.replace(destination)
        return provenance
    except BaseException:
        pending.unlink(missing_ok=True)
        shutil.rmtree(generation)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--arch", choices=("amd64", "arm64"), required=True)
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument(
        "--disk",
        type=Path,
        help="Authoritative local VHDX or VHDX.XZ; never falls back",
    )
    sources.add_argument("--oci", default=DEFAULT_OCI)
    parser.add_argument("--source-arch", choices=("amd64", "arm64"))
    parser.add_argument("--sha256", help="Optional expected local source SHA256")
    args = parser.parse_args()
    if args.source_arch and args.disk is None:
        parser.error("--source-arch requires --disk")
    print(
        json.dumps(
            stage(
                args.destination,
                args.arch,
                disk=args.disk,
                source_arch=args.source_arch,
                sha256=args.sha256,
                oci=args.oci,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
