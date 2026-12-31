#!/usr/bin/env python3
"""Regenerate checked-in bindings, or check them without changing the tree."""

import argparse
import hashlib
import io
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile

MODULE = "github.com/microsoft/trident/proto/go"
ROOT = Path(__file__).resolve().parent
PROTO_ROOT = ROOT.parent
PACKAGES = {"trident/v1": "tridentpbv1", "trident/v1preview": "tridentpbv1preview"}
PROTOC_VERSION = "33.2"
PLUGINS = {
    "google.golang.org/protobuf/cmd/protoc-gen-go": "v1.36.11",
    "google.golang.org/grpc/cmd/protoc-gen-go-grpc": "v1.6.2",
}
ARCHIVES = {
    ("Linux", "x86_64"): (
        "linux-x86_64",
        "b24b53f87c151bfd48b112fe4c3a6e6574e5198874f38036aff41df3456b8caf",
    ),
    ("Linux", "aarch64"): (
        "linux-aarch_64",
        "706662a332683aa2fffe1c4ea61588279d31679cd42d91c7d60a69651768edb8",
    ),
    ("Darwin", "x86_64"): (
        "osx-x86_64",
        "dba51cfcc85076d56e7de01a647865c5a7f995c3dce427d5215b53e50b7be43f",
    ),
    ("Darwin", "arm64"): (
        "osx-aarch_64",
        "5be1427127788c9f7dd7d606c3e69843dd3587327dea993917ffcb77e7234b44",
    ),
}


def tools() -> Path:
    platform_key = (platform.system(), platform.machine())
    if platform_key not in ARCHIVES:
        raise RuntimeError(f"unsupported generation platform: {platform_key}")
    target, digest = ARCHIVES[platform_key]
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    directory = cache / "trident-proto" / f"{PROTOC_VERSION}-{target}"
    executable = directory / "bin" / "protoc"
    if not executable.exists():
        url = f"https://github.com/protocolbuffers/protobuf/releases/download/v{PROTOC_VERSION}/protoc-{PROTOC_VERSION}-{target}.zip"
        with urllib.request.urlopen(url, timeout=60) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError(f"checksum mismatch for {url}")
        directory.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for entry in archive.infolist():
                if entry.filename == "bin/protoc" or entry.filename.startswith(
                    "include/"
                ):
                    destination = directory / entry.filename
                    if not destination.resolve().is_relative_to(directory.resolve()):
                        raise RuntimeError(f"invalid archive entry: {entry.filename}")
                    archive.extract(entry, directory)
        executable.chmod(0o755)
    if (
        subprocess.check_output([executable, "--version"], text=True).strip()
        != f"libprotoc {PROTOC_VERSION}"
    ):
        raise RuntimeError("cached protoc version does not match the pinned version")
    plugin_dir = directory / ("plugins-" + "-".join(PLUGINS.values()))
    plugin_dir.mkdir(exist_ok=True)
    env = dict(os.environ, GOBIN=str(plugin_dir))
    for package, version in PLUGINS.items():
        if not (plugin_dir / package.rsplit("/", 1)[1]).exists():
            subprocess.run(
                ["go", "install", f"{package}@{version}"], env=env, check=True
            )
    return directory


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Fail if generated bindings differ"
    )
    args = parser.parse_args()
    directory = tools()
    plugin_dir = directory / ("plugins-" + "-".join(PLUGINS.values()))
    unknown = {
        str(file.parent.relative_to(PROTO_ROOT))
        for file in (PROTO_ROOT / "trident").rglob("*.proto")
    } - PACKAGES.keys()
    if unknown:
        raise RuntimeError(f"add a Go package mapping for: {sorted(unknown)}")
    sources = {}
    for source, package in PACKAGES.items():
        files = sorted((PROTO_ROOT / source).glob("*.proto"))
        if not files:
            raise RuntimeError(f"no protobuf files under {source}")
        sources[source] = (package, files)
    mappings = [
        f"--{option}=M{file.relative_to(PROTO_ROOT)}={MODULE}/{package}"
        for package, files in sources.values()
        for file in files
        for option in ("go_opt", "go-grpc_opt")
    ]
    with tempfile.TemporaryDirectory(prefix="trident-go-proto-") as scratch:
        output = Path(scratch)
        for source, (package, files) in sources.items():
            target = output / package
            target.mkdir()
            subprocess.run(
                [
                    str(directory / "bin" / "protoc"),
                    f"-I{PROTO_ROOT}",
                    f"-I{directory / 'include'}",
                    f"--plugin=protoc-gen-go={plugin_dir / 'protoc-gen-go'}",
                    f"--plugin=protoc-gen-go-grpc={plugin_dir / 'protoc-gen-go-grpc'}",
                    f"--go_out={target}",
                    "--go_opt=paths=source_relative",
                    f"--go-grpc_out={target}",
                    "--go-grpc_opt=paths=source_relative",
                    *mappings,
                    *map(str, files),
                ],
                check=True,
            )
            for file in (target / source).glob("*.pb.go"):
                shutil.move(file, target / file.name)
            shutil.rmtree(target / "trident")
        generated = {
            file.relative_to(output): file.read_bytes()
            for file in output.glob("*/*.pb.go")
        }
        existing = {
            file.relative_to(ROOT): file.read_bytes() for file in ROOT.glob("*/*.pb.go")
        }
        changed = sorted(
            name
            for name in generated.keys() | existing.keys()
            if generated.get(name) != existing.get(name)
        )
        if args.check:
            if changed:
                raise SystemExit(
                    "Generated Go bindings are stale; run python3 proto/go/generate.py:\n"
                    + "\n".join(map(str, changed))
                )
            print("Generated Go bindings match their protobuf sources.")
            return
        for name, data in generated.items():
            (ROOT / name).parent.mkdir(exist_ok=True)
            (ROOT / name).write_bytes(data)
        for name in existing.keys() - generated.keys():
            (ROOT / name).unlink()
        print(f"Generated {len(generated)} Go binding files.")


if __name__ == "__main__":
    main()
