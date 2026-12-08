"""Four fixed candidate build checks; no packaging, guests or source repairs."""

# Fresh admission after the non-retryable GitHub Actions startup outage.
import argparse
from collections import Counter
import ctypes
import ctypes.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import urllib.error
import urllib.request
import zipfile

import source_only as common

GO_VERSION = "1.25.0"
GO_ARCHIVE = f"go{GO_VERSION}.linux-amd64.tar.gz"
GO_SHA256 = "2852af0cb20a13139b3448992e69b868e50ed0f8a1e5940ee1de9e19a123b613"
GO_BYTES = 59659213
PROTOC_VERSION = "33.2"
PROTOC_ARCHIVE = f"protoc-{PROTOC_VERSION}-linux-x86_64.zip"
PROTOC_SHA256 = "b24b53f87c151bfd48b112fe4c3a6e6574e5198874f38036aff41df3456b8caf"
PROTOC_BYTES = 3560922
PROTOC_MAX_EXPANDED_BYTES = 64 * 1024 * 1024
COMMANDS = {
    "cargo-locked": ["cargo", "check", "--locked"],
    "cargo-all-features": ["cargo", "check", "--locked", "--all-features"],
    "liveinstaller": ["make", "bin/liveinstaller"],
    "attended-simulator": ["make", "bin/attendedinstaller-simulator"],
}


def build_environment(root, env):
    clean = {
        key: value
        for key, value in env.items()
        if not key.startswith(("GO", "CGO_", "MAKE", "MFLAGS", "LD_", "DYLD_"))
        and key not in ("CC", "CXX", "AR", "RANLIB", "BASH_ENV", "ENV")
    }
    clean = common.isolated_environment(root, clean)
    clean.update(
        GOPATH=str(root / "gopath"),
        GOMODCACHE=str(root / "gomod"),
        GOCACHE=str(root / "gocache"),
        GOENV="off",
        GOWORK="off",
        GOTOOLCHAIN="local",
        GOPROXY="https://proxy.golang.org",
        GOSUMDB="sum.golang.org",
        GOFLAGS="-mod=readonly -p=2",
        GOMAXPROCS="2",
        CGO_ENABLED="0",
    )
    return clean


def provision_go(source, reports, env, setup):
    setup.update(
        version=GO_VERSION,
        pinSource="tools/installer/go.mod go1.25.0; exact module minimum, not floating pipeline1.25.x",
        archive=GO_ARCHIVE,
        archiveSha256=GO_SHA256,
        checksumSource="https://go.dev/dl/?mode=json&include=all",
        ready=False,
    )
    root = common.tooling_root()
    existing = shutil.which("go")
    if existing:
        setup["existingProbe"] = common.run(
            root / "work",
            reports,
            "existing-go-version",
            [existing, "version"],
            env,
        )
        if (reports / "existing-go-version.log").read_text().strip() == (
            f"go version go{GO_VERSION} linux/amd64"
        ):
            setup.update(
                ready=True,
                executable=existing,
                binarySha256=common.digest(Path(existing)),
            )
            return
    archive = root / GO_ARCHIVE
    try:
        with urllib.request.urlopen(
            "https://go.dev/dl/" + GO_ARCHIVE, timeout=60
        ) as response, archive.open("xb") as stream:
            remaining = GO_BYTES
            while remaining:
                block = response.read(min(1024 * 1024, remaining))
                if not block:
                    raise OSError("Truncated pinned Go archive")
                stream.write(block)
                remaining -= len(block)
            if response.read(1):
                raise OSError("Pinned Go archive exceeded recorded size")
        if common.digest(archive) != GO_SHA256:
            raise RuntimeError("Pinned Go archive checksum mismatch")
        with tarfile.open(archive, "r:gz") as package:
            for entry in package.getmembers():
                parts = Path(entry.name).parts
                if (
                    not parts
                    or parts[0] != "go"
                    or ".." in parts
                    or Path(entry.name).is_absolute()
                    or not (entry.isfile() or entry.isdir())
                ):
                    raise RuntimeError("Unexpected member in pinned Go archive")
            package.extractall(root)
    except (OSError, urllib.error.URLError, tarfile.TarError, RuntimeError) as error:
        setup["blocked"] = f"Pinned job-local Go setup failed: {error}"
        return
    binary = root / "go" / "bin" / "go"
    setup["probe"] = common.run(
        root / "work", reports, "isolated-go-version", [str(binary), "version"], env
    )
    actual = (reports / "isolated-go-version.log").read_text().strip()
    if (
        setup["probe"]["status"] != "PASS"
        or actual != f"go version go{GO_VERSION} linux/amd64"
    ):
        setup["blocked"] = "Pinned Go version probe failed"
        return
    setup.update(ready=True, executable=str(binary), binarySha256=common.digest(binary))


def native_prerequisites(source, reports, env):
    result = {}
    for name, command in {
        "cc": ["cc", "--version"],
        "clang": ["clang", "--version"],
        "ar": ["ar", "--version"],
        "ld": ["ld", "--version"],
        "pkg-config": ["pkg-config", "--exists", "openssl"],
        "protoc": ["protoc", "--version"],
    }.items():
        result[name] = (
            common.run(source, reports, "native-" + name, command, env)
            if shutil.which(command[0])
            else {"status": "BLOCKED", "reason": f"Existing {command[0]} absent"}
        )
    libraries = []
    candidates = [ctypes.util.find_library("clang")]
    candidates.extend(
        str(path) for path in Path("/usr/lib").glob("llvm-*/lib/libclang.so*")
    )
    candidates.extend(
        str(path) for path in Path("/usr/lib/x86_64-linux-gnu").glob("libclang-*.so*")
    )
    for library in candidates:
        if not library:
            continue
        try:
            ctypes.CDLL(library)
        except OSError:
            continue
        libraries.append(library)
        break
    result["libclang"] = {
        "status": "PASS" if libraries else "BLOCKED",
        "loadable": libraries,
    }
    return result


def provision_protoc(source, reports, env, setup):
    root = common.tooling_root()
    setup.update(
        version=PROTOC_VERSION,
        archive=PROTOC_ARCHIVE,
        archiveSha256=PROTOC_SHA256,
        pinSource="candidate Makefile PROTOC_VERSION/PROTOC_SHA256_x86_64",
        ready=False,
    )
    makefile = (source / "Makefile").read_text()
    for name, value in (
        ("PROTOC_VERSION", PROTOC_VERSION),
        ("PROTOC_SHA256_x86_64", PROTOC_SHA256),
    ):
        if not re.search(
            r"^" + name + r" := " + re.escape(value) + r"$", makefile, re.M
        ):
            raise RuntimeError("Candidate protoc pin changed")
    archive = root / PROTOC_ARCHIVE
    target = root / "protoc"
    try:
        with urllib.request.urlopen(
            f"https://github.com/protocolbuffers/protobuf/releases/download/v{PROTOC_VERSION}/{PROTOC_ARCHIVE}",
            timeout=60,
        ) as response, archive.open("xb") as stream:
            remaining = PROTOC_BYTES
            while remaining:
                block = response.read(min(1024 * 1024, remaining))
                if not block:
                    raise OSError("Truncated pinned protoc archive")
                stream.write(block)
                remaining -= len(block)
            if response.read(1):
                raise OSError("Pinned protoc archive exceeded recorded size")
        if common.digest(archive) != PROTOC_SHA256:
            raise RuntimeError("Pinned protoc archive checksum mismatch")
        target.mkdir(mode=0o700)
        with zipfile.ZipFile(archive) as package:
            if (
                sum(entry.file_size for entry in package.infolist())
                > PROTOC_MAX_EXPANDED_BYTES
            ):
                raise RuntimeError("Pinned protoc archive exceeds extracted size bound")
            for entry in package.infolist():
                parts = Path(entry.filename).parts
                mode = entry.external_attr >> 16
                if (
                    not parts
                    or ".." in parts
                    or Path(entry.filename).is_absolute()
                    or "\\" in entry.filename
                    or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
                ):
                    raise RuntimeError("Unexpected member in pinned protoc archive")
            package.extractall(target)
        binary = target / "bin" / "protoc"
        binary.chmod(0o700)
        env["PATH"] = str(binary.parent) + os.pathsep + env["PATH"]
        env["PROTOC"] = str(binary)
        env["PROTOC_INCLUDE"] = str(target / "include")
        setup["probe"] = common.run(
            root / "work",
            reports,
            "isolated-protoc-version",
            [str(binary), "--version"],
            env,
        )
        if (
            setup["probe"]["status"] != "PASS"
            or (reports / "isolated-protoc-version.log").read_text().strip()
            != f"libprotoc {PROTOC_VERSION}"
        ):
            raise RuntimeError("Pinned protoc version probe failed")
        setup.update(
            ready=True, executable=str(binary), binarySha256=common.digest(binary)
        )
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, RuntimeError) as error:
        setup["blocked"] = f"Pinned job-local protoc setup failed: {error}"


def native_link_probe(reports, env):
    root = common.tooling_root()
    flags = common.run(
        root / "work",
        reports,
        "native-openssl-flags",
        ["pkg-config", "--cflags", "--libs", "openssl"],
        env,
    )
    if flags["status"] != "PASS":
        return flags
    source = root / "work" / "openssl-probe.c"
    source.write_text(
        "#include <openssl/crypto.h>\nint main(void) { return OpenSSL_version_num() == 0; }\n"
    )
    return common.run(
        root / "work",
        reports,
        "native-openssl-link",
        ["cc", str(source), "-o", str(root / "work" / "openssl-probe")]
        + shlex.split((reports / "native-openssl-flags.log").read_text()),
        env,
    )


def clean_go_cache(root, reports, result, save):
    cache = root / "gomod"
    if not cache.exists() and not cache.is_symlink():
        return
    metadata = cache.lstat()
    if (
        cache.is_symlink()
        or cache.resolve(strict=True) != cache
        or not cache.is_dir()
        or metadata.st_uid != os.getuid()
        or metadata.st_dev != root.stat().st_dev
    ):
        raise RuntimeError("Refusing unexpected job-owned Go module cache")
    setup = result.get("goTooling", {})
    binary = Path(setup.get("executable", ""))
    if (
        not setup.get("ready")
        or not binary.is_file()
        or common.digest(binary) != setup["binarySha256"]
    ):
        raise RuntimeError("Pinned Go executable unavailable for owned cache cleanup")
    env = build_environment(root, os.environ)
    result["goCacheCleanup"] = common.run(
        root / "work",
        reports,
        "go-clean-modcache",
        [str(binary), "clean", "-modcache"],
        env,
    )
    result["goCacheCleanup"]["cacheIdentity"] = {
        "path": str(cache),
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "owner": metadata.st_uid,
    }
    save()
    if (
        result["goCacheCleanup"]["status"] != "PASS"
        or cache.exists()
        or cache.is_symlink()
    ):
        raise RuntimeError("Job-owned Go module cache cleanup failed")


def link_outputs(source, root):
    link = source / "bin"
    if link.exists() or link.is_symlink():
        raise RuntimeError("Refusing existing candidate bin output path")
    output = root / "installer-binaries"
    output.mkdir(mode=0o700)
    link.symlink_to(output, target_is_directory=True)
    metadata = link.lstat()
    target, parent = output.stat(), root.stat()
    return {
        "path": str(link),
        "target": str(output),
        "linkTarget": os.readlink(link),
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "targetIdentity": [target.st_dev, target.st_ino, target.st_uid],
        "rootIdentity": [parent.st_dev, parent.st_ino, parent.st_uid],
    }


def validate_output_target(saved):
    root = common.tooling_root()
    output = root / "installer-binaries"
    parent, target = root.lstat(), output.lstat()
    if (
        saved["target"] != str(output)
        or root.is_symlink()
        or root.resolve(strict=True) != root
        or output.is_symlink()
        or output.resolve(strict=True) != output
        or not output.is_dir()
        or [parent.st_dev, parent.st_ino, parent.st_uid] != saved["rootIdentity"]
        or [target.st_dev, target.st_ino, target.st_uid] != saved["targetIdentity"]
        or target.st_dev != parent.st_dev
        or target.st_uid != parent.st_uid
    ):
        raise RuntimeError("Run-owned output directory identity changed")


def remove_output_link(source, saved):
    if not saved:
        return
    link = Path(saved["path"])
    if link != source / "bin":
        raise RuntimeError("Refusing output link outside exact candidate bin path")
    if not link.exists() and not link.is_symlink():
        return
    metadata = link.lstat()
    if (
        not link.is_symlink()
        or os.readlink(link) != saved["linkTarget"]
        or link.resolve(strict=True) != Path(saved["target"])
        or (metadata.st_dev, metadata.st_ino) != (saved["device"], saved["inode"])
    ):
        raise RuntimeError("Refusing changed candidate output link")
    validate_output_target(saved)
    link.unlink()


def cleanup(source, reports, result, save):
    try:
        remove_output_link(source, result.get("outputLink"))
        result["toolingCleanup"] = common.cleanup_tooling(
            reports, prepare=lambda root: clean_go_cache(root, reports, result, save)
        )
    except (OSError, RuntimeError) as error:
        result["toolingCleanup"] = {"status": "FAIL", "error": str(error)}
        save()
        raise
    save()


def execute_checks(
    source,
    reports,
    result,
    rust_env,
    go_env,
    rust_reason,
    go_reason,
    save,
    cargo_only=False,
):
    for name, command in COMMANDS.items():
        rust = name.startswith("cargo")
        if cargo_only and not rust:
            continue
        reason = rust_reason if rust else go_reason
        result["checks"][name] = (
            {"status": "BLOCKED", "command": command, "reason": reason}
            if reason
            else common.run(
                source, reports, name, command, rust_env if rust else go_env
            )
        )
        save()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--cleanup-only", action="store_true")
    parser.add_argument("--cargo-only", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    reports = args.reports
    expected = Path(os.environ["RUNNER_TEMP"]) / (
        f"trident-source-only-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    if reports != expected or reports.is_symlink():
        raise RuntimeError("Unexpected reports directory")
    summary = reports / "summary.json"
    result = (
        json.loads(summary.read_text())
        if args.cleanup_only
        else {
            "candidate": common.CANDIDATE,
            "control": os.environ["GITHUB_SHA"],
            "scope": (
                "two-independent-cargo-checks-only"
                if args.cargo_only
                else "four-independent-build-commands-only"
            ),
            "checks": {
                name: {"status": "NOT-RUN", "command": command}
                for name, command in COMMANDS.items()
                if not args.cargo_only or name.startswith("cargo")
            },
            "historicalLimits": "478937 original directory disposal UNVERIFIED/post-state missing; CI729 remains4PASS1FAIL724NOT-RUN0SKIP; ACL excluded.",
            "newRuntimeResources": 0,
        }
    )

    def save():
        result["totals"] = dict(
            Counter(item["status"] for item in result["checks"].values())
        )
        summary.write_text(json.dumps(result, indent=2) + "\n")

    if args.cleanup_only:
        cleanup(source, reports, result, save)
        return
    reports.mkdir()
    save()
    if os.environ["SOURCE_CANDIDATE"] != common.CANDIDATE:
        raise RuntimeError("Unexpected workflow candidate")
    result["actualCandidate"] = common.capture(source, "git", "rev-parse", "HEAD")
    result["sourceBefore"] = common.capture(
        source, "git", "status", "--porcelain=v1", "--untracked-files=all"
    )
    if result["actualCandidate"] != common.CANDIDATE or result["sourceBefore"]:
        save()
        raise RuntimeError("Candidate must match immutable clean2b")
    inputs = [
        "Makefile",
        "Cargo.toml",
        "Cargo.lock",
        ".cargo/config.toml",
        "scripts/cloud-agent/configure-cargo.sh",
        "scripts/cloud-agent/setup.sh",
        "tools/installer/go.mod",
        "tools/installer/go.sum",
    ]
    result["inputSha256"] = {name: common.digest(source / name) for name in inputs}
    result["ignoredCargoConfigBefore"] = {
        name: {
            "exists": (source / ".cargo" / name).exists(),
            "sha256": (
                common.digest(source / ".cargo" / name)
                if (source / ".cargo" / name).is_file()
                else None
            ),
        }
        for name in ("config", "credentials", "credentials.toml")
    }
    if not re.search(
        r"^go " + re.escape(GO_VERSION) + r"$",
        (source / "tools/installer/go.mod").read_text(),
        re.M,
    ):
        raise RuntimeError("Go module pin changed")
    result["securityBefore"] = common.security_state()
    globals_ = [
        Path.home() / ".rustup/settings.toml",
        Path.home() / ".cargo/config",
        Path.home() / ".cargo/config.toml",
        Path.home() / ".config/go/env",
    ]
    result["globalBefore"] = {
        str(path): common.digest(path) if path.is_file() else None for path in globals_
    }
    save()
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in (
            "PATH",
            "LANG",
            "LC_ALL",
            "TERM",
            "TZ",
            "RUNNER_TEMP",
            "GITHUB_RUN_ID",
            "GITHUB_RUN_ATTEMPT",
            "GITHUB_SHA",
        )
    }
    rust_reason = go_reason = None
    rust_env = go_env = env
    try:
        missing = [
            name
            for name in ("make", "bash", "find", "findmnt")
            if not shutil.which(name)
        ]
        if missing:
            rust_reason = go_reason = "Existing required commands absent: " + ", ".join(
                missing
            )
        else:
            result["nativePrerequisites"] = native_prerequisites(source, reports, env)
            if any(
                probe["status"] != "PASS"
                for name, probe in result["nativePrerequisites"].items()
                if name != "protoc"
            ):
                rust_reason = "Native Rust prerequisites unavailable; see individual probes. No OS repair."
            elif any(
                (parent / ".cargo" / name).exists()
                for parent in source.parents
                for name in ("config", "config.toml")
            ):
                rust_reason = "Unexpected ancestor Cargo configuration"
            else:
                rust_env = common.provision_tools(
                    source, reports, env, result, tool_versions={}
                )
                if not result["isolatedTooling"]["ready"]:
                    rust_reason = result["isolatedTooling"]["blocked"]
                else:
                    rust_env = build_environment(common.tooling_root(), rust_env)
                    result["protocTooling"] = {
                        "existingProbe": result["nativePrerequisites"]["protoc"]
                    }
                    provision_protoc(source, reports, rust_env, result["protocTooling"])
                    result["nativePrerequisites"]["openssl-link"] = native_link_probe(
                        reports, rust_env
                    )
                    if not result["protocTooling"]["ready"]:
                        rust_reason = result["protocTooling"]["blocked"]
                    else:
                        result["nativePrerequisites"]["protoc"] = result[
                            "protocTooling"
                        ]["probe"]
                    if (
                        result["nativePrerequisites"]["openssl-link"]["status"]
                        != "PASS"
                    ):
                        rust_reason = (
                            "Existing native OpenSSL headers/libraries could not link"
                        )
                    rust_env["TRIDENT_CARGO_FEED_MODE"] = "public"
                    result["publicCargoConfig"] = common.run(
                        source,
                        reports,
                        "public-cargo-config",
                        ["bash", "scripts/cloud-agent/configure-cargo.sh"],
                        rust_env,
                    )
                    if result["publicCargoConfig"]["status"] != "PASS":
                        rust_reason = "Public job-local Cargo configuration failed"
            save()
            if not args.cargo_only:
                allocation = result.get("isolatedTooling", {})
                if "root" in allocation and "allocation" not in allocation:
                    go_reason = (
                        "Rust setup did not complete owned data-directory allocation"
                    )
                elif "root" not in allocation:
                    allocation = result["goAllocation"] = {"setup": {}}
                    if not common.allocate_tooling(reports, env, allocation):
                        go_reason = allocation["blocked"]
                if not go_reason:
                    root = common.tooling_root()
                    go_env = build_environment(root, env)
                    result["goTooling"] = {}
                    provision_go(source, reports, go_env, result["goTooling"])
                    if not result["goTooling"]["ready"]:
                        go_reason = result["goTooling"]["blocked"]
                    else:
                        go_env["PATH"] = (
                            str(Path(result["goTooling"]["executable"]).parent)
                            + os.pathsep
                            + go_env["PATH"]
                        )
                        result["outputLink"] = link_outputs(source, root)
                    result["isolatedEnvironment"] = {
                        key: go_env[key]
                        for key in (
                            "GOPATH",
                            "GOMODCACHE",
                            "GOCACHE",
                            "GOENV",
                            "GOTOOLCHAIN",
                            "GOFLAGS",
                            "CARGO_TARGET_DIR",
                        )
                    }
                    save()
        execute_checks(
            source,
            reports,
            result,
            rust_env,
            go_env,
            rust_reason,
            go_reason,
            save,
            cargo_only=args.cargo_only,
        )
        root = common.tooling_root()
        if result.get("outputLink"):
            validate_output_target(result["outputLink"])
        result["binarySha256"] = {
            path.name: common.digest(path)
            for path in (root / "installer-binaries").glob("*")
            if path.is_file()
        }
    finally:
        result["sourceAfter"] = common.capture(
            source, "git", "status", "--porcelain=v1", "--untracked-files=all"
        )
        result["inputSha256After"] = {
            name: common.digest(source / name) for name in inputs
        }
        result["sourceUnchanged"] = (
            common.capture(source, "git", "rev-parse", "HEAD") == common.CANDIDATE
            and not result["sourceAfter"]
            and result["inputSha256"] == result["inputSha256After"]
        )
        config = source / ".cargo/config"
        result["ignoredCargoConfig"] = {
            "exists": config.exists(),
            "sha256": common.digest(config) if config.is_file() else None,
        }
        if config.is_file():
            shutil.copyfile(config, reports / "generated-public-cargo-config.txt")
        result["securityAfter"] = common.security_state()
        result["securityUnchanged"] = (
            result["securityBefore"] == result["securityAfter"]
        )
        result["globalAfter"] = {
            str(path): common.digest(path) if path.is_file() else None
            for path in globals_
        }
        result["globalUnchanged"] = result["globalBefore"] == result["globalAfter"]
        save()
        cleanup(source, reports, result, save)
    print(json.dumps(result, indent=2))
    raise SystemExit(
        0
        if result["totals"] == {"PASS": 2 if args.cargo_only else 4}
        and all(
            result[name]
            for name in ("sourceUnchanged", "securityUnchanged", "globalUnchanged")
        )
        else 1
    )


if __name__ == "__main__":
    main()
