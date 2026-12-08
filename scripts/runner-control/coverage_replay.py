"""Replay the original coverage gate on frozen actual data, not a profile rerun."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

import source_only as common

BC_VERSION = "1.08.2"
BC_ARCHIVE = f"bc-{BC_VERSION}.tar.gz"
BC_BYTES = 457557
BC_SHA256 = "ae470fec429775653e042015edc928d07c8c3b2fc59765172a330d3d87785f86"
BC_MAX_EXPANDED_BYTES = 16 * 1024 * 1024
FROZEN_SHA256 = "c8a6f70cb668eea3a938bf5f63682b913450993106aec4cc00d8ea859999951f"
FROZEN_BYTES = 127828
TEMPLATE = ".pipelines/templates/stages/trident_rpms/unit-test.yml"
TEMPLATE_SHA256 = "6f199247a6713e32d89c392869a2c81b824724cc3a70c5e734d0ed7e71e44b9b"
GENERATED_PAIRS = (
    ("bc/bc.y", "bc/bc.c"),
    ("bc/scan.l", "bc/scan.c"),
    ("bc/libmath.b", "bc/libmath.h"),
)
REQUIRED = (
    "cc",
    "make",
    "ar",
    "ranlib",
    "ld",
    "sh",
    "bash",
    "sed",
    "grep",
    "awk",
    "tar",
    "jq",
    "findmnt",
)


def original_gate(source, replay):
    template = source / TEMPLATE
    canonical = subprocess.check_output(
        ["git", "-C", str(source), "cat-file", "blob", f"{common.CANDIDATE}:{TEMPLATE}"]
    )
    if hashlib.sha256(canonical).hexdigest() != TEMPLATE_SHA256:
        raise RuntimeError("Original committed coverage template hash changed")
    working = template.read_bytes()
    if working not in (canonical, canonical.replace(b"\n", b"\r\n")):
        raise RuntimeError(
            "Working template differs from the exact committed LF or CRLF bytes"
        )
    prefix = "  - bash: |\n"
    suffix = "    displayName: Assert code coverage is above baseline\n"
    text = canonical.decode("utf-8")
    if text.count(prefix) != 1 or text.count(suffix) != 1:
        raise RuntimeError("Original gate block is ambiguous")
    block = text.split(prefix, 1)[1].split(suffix, 1)[0]
    lines = block.splitlines()
    if any(line and not line.startswith("      ") for line in lines):
        raise RuntimeError("Unexpected original gate indentation")
    original = "\n".join(line[6:] if line else "" for line in lines) + "\n"
    bound = original.replace("${{ parameters.tridentRepoDirectory }}", str(replay))
    bound = bound.replace("${{ parameters.unitTestCoverageBaseline }}", "70")
    if "${{" in bound:
        raise RuntimeError("Unbound original gate parameter")
    return (
        original,
        bound,
        {
            "source": TEMPLATE,
            "candidate": common.CANDIDATE,
            "sha256": TEMPLATE_SHA256,
            "workingSha256": hashlib.sha256(working).hexdigest(),
            "workingLineEndings": "LF" if working == canonical else "CRLF",
            "canonicalCommand": [
                "git",
                "-C",
                str(source),
                "cat-file",
                "blob",
                f"{common.CANDIDATE}:{TEMPLATE}",
            ],
        },
    )


def extract_bc(archive, root):
    destination = root / f"bc-{BC_VERSION}"
    if destination.exists() or destination.is_symlink():
        raise RuntimeError("Refusing existing bc extraction directory")
    with tarfile.open(archive, "r:gz") as package:
        members = package.getmembers()
        names = set()
        size = 0
        for member in members:
            parts = Path(member.name).parts
            if (
                not parts
                or parts[0] != destination.name
                or ".." in parts
                or Path(member.name).is_absolute()
                or not (member.isfile() or member.isdir())
                or member.name in names
            ):
                raise RuntimeError("Unexpected member in pinned bc archive")
            names.add(member.name)
            size += member.size
        if size > BC_MAX_EXPANDED_BYTES:
            raise RuntimeError("Pinned bc expansion exceeds bound")
        # Release-generated parser/scanner/header mtimes avoid regeneration tools.
        package.extractall(root)
    timestamps = {}
    for source_name, generated_name in GENERATED_PAIRS:
        source = destination / source_name
        generated = destination / generated_name
        pair = [source.stat().st_mtime_ns, generated.stat().st_mtime_ns]
        if pair[1] <= pair[0]:
            raise RuntimeError("Generated bc release source is not newer")
        timestamps[generated_name] = {"source": source_name, "mtimeNs": pair}
    return destination, {
        "members": len(members),
        "bytes": size,
        "generated": timestamps,
    }


def provision_bc(root, reports, env, setup, save):
    setup.update(
        status="PENDING",
        version=BC_VERSION,
        archive=BC_ARCHIVE,
        archiveSha256=BC_SHA256,
        archiveBytes=BC_BYTES,
        source="https://ftp.gnu.org/gnu/bc/" + BC_ARCHIVE,
        commands={},
    )
    save()
    archive = root / BC_ARCHIVE
    try:
        started = time.monotonic()
        with urllib.request.urlopen(setup["source"], timeout=60) as response:
            with archive.open("xb") as stream:
                remaining = BC_BYTES
                while remaining:
                    chunk = response.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise OSError("Truncated pinned bc archive")
                    stream.write(chunk)
                    remaining -= len(chunk)
                if response.read(1):
                    raise OSError("Pinned bc archive exceeds byte count")
        setup["downloadSeconds"] = time.monotonic() - started
        setup["actualArchiveSha256"] = common.digest(archive)
        shutil.copyfile(archive, reports / BC_ARCHIVE)
        if setup["actualArchiveSha256"] != BC_SHA256:
            raise RuntimeError("Pinned bc checksum mismatch")
        directory, setup["extraction"] = extract_bc(archive, root)
    except (OSError, RuntimeError, tarfile.TarError, urllib.error.URLError) as error:
        setup.update(status="BLOCKED", reason=str(error))
        save()
        return None
    commands = {
        "bc-configure": [
            "./configure",
            f"--prefix={root / 'bc-prefix'}",
            "--without-readline",
            "--without-libedit",
        ],
        "bc-library": ["make", "-C", str(directory / "lib"), "-j2"],
        "bc-build": ["make", "-C", str(directory / "bc"), "-j2"],
    }
    for name, command in commands.items():
        setup["commands"][name] = common.run(directory, reports, name, command, env)
        save()
        if setup["commands"][name]["status"] != "PASS":
            setup.update(status="FAIL", reason=f"Private tool setup failed: {name}")
            save()
            return None
    binary = directory / "bc" / "bc"
    setup["binarySha256"] = common.digest(binary)
    env["PATH"] = str(binary.parent) + os.pathsep + env["PATH"]
    probe = (
        'test "$(command -v bc)" = "$1" && bc --version && '
        "test \"$(printf '1.25 < 2.5\\n' | bc -l)\" = 1 && "
        "test \"$(printf '2.5 < 1.25\\n' | bc -l)\" = 0"
    )
    setup["commands"]["bc-probe"] = common.run(
        root / "work",
        reports,
        "bc-probe",
        ["bash", "-c", probe, "bc-probe", str(binary)],
        env,
    )
    version = (reports / "bc-probe.log").read_text().splitlines()
    if (
        setup["commands"]["bc-probe"]["status"] != "PASS"
        or not version
        or version[0] != f"bc {BC_VERSION}"
    ):
        setup.update(
            status="FAIL", reason="Private bc identity/version/comparison failed"
        )
        save()
        return None
    setup.update(status="PASS", executable=str(binary))
    save()
    return binary


def state(source):
    globals_ = (
        Path.home() / ".rustup/settings.toml",
        Path.home() / ".cargo/config",
        Path.home() / ".cargo/config.toml",
        Path.home() / ".config/go/env",
    )
    return {
        "candidate": common.capture(source, "git", "rev-parse", "HEAD"),
        "source": common.capture(
            source, "git", "status", "--porcelain=v1", "--untracked-files=all"
        ),
        "security": common.security_state(),
        "global": {
            str(path): common.digest(path) if path.is_file() else None
            for path in globals_
        },
        "parent": list(common.cleanup_identity(common.DATA_DISK.stat())),
    }


def execute(source, reports, result, save):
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
    env.update(LANG="C", LC_ALL="C", CONFIG_SITE="/dev/null")
    missing = [name for name in REQUIRED if not shutil.which(name, path=env["PATH"])]
    if missing:
        result["prerequisites"] = {"status": "BLOCKED", "missing": missing}
        return
    result["prerequisites"] = {
        "status": "PASS",
        "executables": {
            name: {
                "path": shutil.which(name),
                "sha256": common.digest(Path(shutil.which(name))),
            }
            for name in REQUIRED
        },
    }
    setup = result["allocation"] = {"setup": {}}
    if not common.allocate_tooling(reports, env, setup):
        result["prerequisites"] = {"status": "BLOCKED", "reason": setup["blocked"]}
        return
    root = common.tooling_root()
    env = common.isolated_environment(root, env)
    probe = root / "work/native-probe.c"
    probe.write_text(
        '#include <stdio.h>\nint main(void) { puts("native-bc-probe"); return 0; }\n'
    )
    result["nativeCompiler"] = common.run(
        root / "work",
        reports,
        "native-compiler",
        ["cc", str(probe), "-o", str(probe.with_suffix(""))],
        env,
    )
    save()
    if result["nativeCompiler"]["status"] != "PASS":
        result["prerequisites"] = {
            "status": "BLOCKED",
            "reason": "Existing C/libc link failed",
        }
        return
    result["nativeVersions"] = common.run(
        root / "work",
        reports,
        "native-versions",
        [
            "bash",
            "-c",
            "set -eu; cc --version; make --version; jq --version; ar --version; ranlib --version; ld --version",
        ],
        env,
    )
    if result["nativeVersions"]["status"] != "PASS":
        result["prerequisites"] = {
            "status": "BLOCKED",
            "reason": "Existing native version probe failed",
        }
        return
    result["bc"] = {}
    binary = provision_bc(root, reports, env, result["bc"], save)
    if not binary:
        return
    frozen = Path(__file__).parent / "inputs/coverage-47982850252.json"
    if frozen.stat().st_size != FROZEN_BYTES or common.digest(frozen) != FROZEN_SHA256:
        raise RuntimeError("Frozen actual coverage JSON changed")
    data = json.loads(frozen.read_text())
    lines = data["data"][0]["totals"]["lines"]
    if (
        lines["covered"] != 52181
        or lines["count"] != 66482
        or not math.isclose(lines["percent"], 100 * 52181 / 66482, abs_tol=1e-12)
    ):
        raise RuntimeError("Frozen actual line totals changed")
    result["frozen"] = {
        "originRun": 47982850252,
        "sha256": FROZEN_SHA256,
        "bytes": FROZEN_BYTES,
        "lines": lines,
        "mathematicalContextOnly": "Above70; not an original-run gate result",
    }
    replay = root / "frozen-replay"
    (replay / "target").mkdir(parents=True)
    staged = replay / "target/coverage.json"
    shutil.copyfile(frozen, staged)
    original, bound, provenance = original_gate(source, replay)
    (reports / "original-gate.sh").write_text(original)
    script = reports / "replay-gate.sh"
    script.write_text(bound)
    result["template"] = {
        **provenance,
        "originalScriptSha256": common.digest(reports / "original-gate.sh"),
        "boundScriptSha256": common.digest(script),
        "directoryParameter": str(replay),
        "baselineParameter": 70,
    }
    save()
    result["gate"] = common.run(
        replay, reports, "coverage-gate-replay", ["bash", str(script)], env
    )
    if (
        common.digest(staged) != FROZEN_SHA256
        or common.digest(binary) != result["bc"]["binarySha256"]
    ):
        raise RuntimeError("Replay input or private tool changed during gate")
    save()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--cleanup-only", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    expected = Path(os.environ["RUNNER_TEMP"]) / (
        f"trident-source-only-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    if args.reports != expected or args.reports.is_symlink():
        raise RuntimeError("Unexpected replay reports path")
    path = args.reports / "summary.json"
    if args.cleanup_only:
        if not path.exists():
            if common.tooling_root().exists():
                raise RuntimeError("Cleanup needs a durable replay ledger")
            return
        result = json.loads(path.read_text())
        if (
            result["control"] != os.environ["GITHUB_SHA"]
            or result["candidate"] != common.CANDIDATE
        ):
            raise RuntimeError("Unexpected replay cleanup identity")
    else:
        args.reports.mkdir()
        result = {
            "candidate": common.CANDIDATE,
            "control": os.environ["GITHUB_SHA"],
            "scope": "frozen-actual-coverage-70-gate-replay-only",
            "gate": {
                "status": "BLOCKED",
                "reason": "Private tool prerequisite incomplete",
            },
            "originalGate": "47982850252 remainsBLOCKEDbcabsent; no profile/test rebuild",
            "historicalCleanup": "Original478937/479778/479828failures/disposal uncertainty unchanged",
        }

    def save():
        with tempfile.NamedTemporaryFile(
            mode="w", dir=args.reports, prefix=".summary-", delete=False
        ) as stream:
            stream.write(json.dumps(result, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            temporary = Path(stream.name)
        temporary.replace(path)
        descriptor = os.open(args.reports, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def cleanup(key):
        before_key, after_key = key + "PostState", key + "AfterState"
        result[before_key] = state(source)
        result[before_key + "Verified"] = result[before_key] == result["before"]
        save()
        try:
            result[key] = common.cleanup_tooling(args.reports)
        except (OSError, RuntimeError) as error:
            result[key] = {"status": "FAIL", "error": str(error)}
            save()
            raise
        result[after_key] = state(source)
        result[after_key + "Verified"] = result[after_key] == result["before"]
        result["traversalProofSha256"] = {
            proof.name: common.digest(proof)
            for proof in args.reports.glob("cleanup-traversal-*.jsonl")
        }
        save()
        if not result[before_key + "Verified"] or not result[after_key + "Verified"]:
            raise RuntimeError(
                "Replay source/security/global/shared-parent invariants changed"
            )

    if args.cleanup_only:
        cleanup("alwaysCleanup")
        return
    result["before"] = state(source)
    save()
    if (
        os.environ["SOURCE_CANDIDATE"] != common.CANDIDATE
        or result["before"]["candidate"] != common.CANDIDATE
        or result["before"]["source"]
    ):
        raise RuntimeError("Replay requires the immutable clean candidate")
    try:
        execute(source, args.reports, result, save)
    except (OSError, RuntimeError, KeyError, ValueError) as error:
        result["executionError"] = {"type": type(error).__name__, "error": str(error)}
        save()
        raise
    finally:
        cleanup("cleanup")
    if result["gate"]["status"] != "PASS":
        raise RuntimeError(
            "Gate replay did not pass; see independent setup/gate outcomes"
        )


if __name__ == "__main__":
    main()
