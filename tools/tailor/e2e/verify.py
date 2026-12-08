import argparse
import json
import os
from pathlib import Path
import subprocess


EXPECTED_ARTIFACTS = {
    "appliance_net_amd64_cosi": "appliance_net_amd64_cosi.cosi",
    "appliance_min_amd64_raw": "appliance_min_amd64_raw.raw.zst",
    "base-os_amd64_raw": "base-os_amd64_raw.raw",
    "derived_amd64_cosi": "derived_amd64_cosi.cosi",
}
DEFAULT_CELLS = {"appliance_net_amd64_cosi", "appliance_min_amd64_raw"}
SKIPPED_OUTPUTS = {
    "appliance": "appliance_net_amd64_vhd",
    "optional-output": "optional-output_amd64_vhd",
}
ZSTD_MAGIC = bytes.fromhex("28b52ffd")
SCRATCH_LOCK_SUBDIR = ".tailor-lock"


def verify_artifacts(plan, workspace: Path, *, owner: int):
    cells = {cell["slug"] for cell in plan["cells"]}
    if (
        not cells
        or len(cells) != len(plan["cells"])
        or not cells <= EXPECTED_ARTIFACTS.keys()
    ):
        raise RuntimeError(f"unexpected job cells: {sorted(cells)}")
    if ("base-os_amd64_raw" in cells) != ("derived_amd64_cosi" in cells):
        raise RuntimeError("producer and consumer must stay together")
    expected = {EXPECTED_ARTIFACTS[slug] for slug in cells}
    outputs = {workspace / step["output"] for step in plan["steps"]}
    if {path.name for path in outputs} != expected or len(outputs) != len(expected):
        raise RuntimeError(f"unexpected planned artifacts: {outputs}")
    for path in sorted(outputs):
        info = path.stat()
        if info.st_size == 0 or info.st_uid != owner:
            raise RuntimeError(f"artifact missing content or runner ownership: {path}")
        print(f"ok: {path.name} ({info.st_size} bytes)")
    by_name = {path.name: path for path in outputs}
    compressed = by_name.get("appliance_min_amd64_raw.raw.zst")
    if compressed is not None:
        if compressed.with_suffix("").exists():
            raise RuntimeError("uncompressed original was not removed")
        with compressed.open("rb") as stream:
            if stream.read(len(ZSTD_MAGIC)) != ZSTD_MAGIC:
                raise RuntimeError("compressed artifact is not a zstd stream")
        subprocess.run(["zstd", "-t", str(compressed)], check=True)
    if "derived_amd64_cosi" in cells:
        producer = by_name["base-os_amd64_raw.raw"]
        consumer = by_name["derived_amd64_cosi.cosi"]
        if consumer.stat().st_mtime_ns < producer.stat().st_mtime_ns:
            raise RuntimeError("consumer predates its prerequisite")


def verify_skipped_outputs(tailor: Path, workspace: Path):
    command = [str(tailor), "matrix", "--format", "slugs"]
    selected = set(
        subprocess.check_output(command, cwd=workspace, text=True).splitlines()
    )
    if selected != DEFAULT_CELLS:
        raise RuntimeError(f"unexpected default cells: {selected}")
    for image, skipped in SKIPPED_OUTPUTS.items():
        explicit = subprocess.check_output(
            command + [image, "--cell", skipped], cwd=workspace, text=True
        )
        if explicit.splitlines() != [skipped]:
            raise RuntimeError(f"optional output is not selectable: {skipped}")
        if (workspace / "artifacts" / f"{skipped}.vhd").exists():
            raise RuntimeError(f"default build produced skipped output: {skipped}")
        print(f"ok: {skipped} is selectable but absent from the default build")


def verify_scratch(scratch: Path, *, owner: int):
    if scratch.exists():
        if any(path.name != SCRATCH_LOCK_SUBDIR for path in scratch.iterdir()):
            raise RuntimeError("per-cell build scratch was not reaped")
        if any(path.stat().st_uid != owner for path in [scratch, *scratch.rglob("*")]):
            raise RuntimeError("scratch contains files not owned by the runner")
    print("ok: per-cell scratch is reaped and runner-owned")


def main():
    parser = argparse.ArgumentParser(description="Verify a completed Tailor E2E job.")
    parser.add_argument("--tailor", required=True, type=Path)
    parser.add_argument("--work-order-inline", required=True)
    parser.add_argument("--scratch", required=True, type=Path)
    args = parser.parse_args()
    workspace = Path.cwd()
    plan = json.loads(
        subprocess.check_output(
            [
                str(args.tailor),
                "build",
                "--work-order-inline",
                args.work_order_inline,
                "--plan",
                "--format",
                "json",
            ],
            cwd=workspace,
            text=True,
        )
    )
    verify_artifacts(plan, workspace, owner=os.getuid())
    verify_skipped_outputs(args.tailor, workspace)
    verify_scratch(args.scratch, owner=os.getuid())


if __name__ == "__main__":
    main()
