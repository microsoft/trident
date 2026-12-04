#!/usr/bin/env python3

"""Acquire base inputs without building or defining Tailor images."""

import argparse
from types import SimpleNamespace
import json
import logging
from pathlib import Path
import shutil
import subprocess
import tempfile


def download_base_image(image) -> None:
    """Acquire the canonical AZL3 package or scheduled ACL pipeline artifact."""
    if image.pipeline_id is not None:
        download_pipeline_artifact(image)
        return
    image.image.path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=image.image.path.parent) as tempdir:
        metadata = subprocess.check_output(
            [
                "az",
                "artifacts",
                "universal",
                "download",
                "--organization",
                image.org,
                "--project",
                image.project,
                "--scope",
                "project",
                "--feed",
                image.feed,
                "--name",
                image.package_name,
                "--version",
                image.version,
                "--path",
                tempdir,
                "--output",
                "json",
                "--only-show-errors",
            ],
            text=True,
        )
        files = list(Path(tempdir).glob(image.glob))
        if len(files) != 1:
            raise RuntimeError(
                f"Expected one {image.glob} input for {image.image.name}."
            )
        metadata = json.loads(metadata)
        shutil.move(str(files[0]), image.image.path)
        image.image.path.with_suffix(".vhdx.metadata.json").write_text(
            json.dumps(metadata, indent=2) + "\n"
        )


def _az_json(image, args: list):
    return json.loads(
        subprocess.check_output(
            [
                "az",
                *args,
                "--organization",
                image.org,
                "--output",
                "json",
                "--only-show-errors",
            ],
            text=True,
        )
    )


def select_pipeline_run(image) -> dict:
    """Find the newest successful scheduled run matching all repository branches."""
    # The list command's branch filter applies only to the pipeline's own checkout.
    branch = image.repository_refs["self"]
    builds = _az_json(
        image,
        [
            "pipelines",
            "runs",
            "list",
            "--project",
            image.project,
            "--pipeline-ids",
            str(image.pipeline_id),
            "--branch",
            branch,
            "--reason",
            "schedule",
            "--status",
            "completed",
            "--result",
            "succeeded",
            "--query-order",
            "FinishTimeDesc",
            "--query",
            f"[?repository.name=='{image.repository_name}']."
            "{id: id, buildNumber: buildNumber}",
        ],
    )
    for build in builds:
        # Resolved resource branches require the per-run API. Keep inspecting
        # newest-first until both the pipeline and its source repositories match.
        run = _az_json(
            image,
            [
                "devops",
                "invoke",
                "--area",
                "pipelines",
                "--resource",
                "runs",
                "--route-parameters",
                f"project={image.project}",
                f"pipelineId={image.pipeline_id}",
                f"runId={build['id']}",
                "--api-version",
                "7.1",
            ],
        )
        repositories = run.get("resources", {}).get("repositories", {})
        if (
            run.get("id") != build["id"]
            or run.get("pipeline", {}).get("id") != image.pipeline_id
            or run.get("state") != "completed"
            or run.get("result") != "succeeded"
            or any(
                repositories.get(name, {}).get("refName") != ref
                for name, ref in image.repository_refs.items()
            )
        ):
            continue
        return build
    raise RuntimeError(
        f"No successful scheduled run returned for pipeline {image.pipeline_id} "
        f"with repository {image.repository_name} and refs {image.repository_refs}"
    )


def download_pipeline_artifact(image) -> None:
    build = select_pipeline_run(image)
    run_id = build["id"]
    logging.getLogger(__name__).info(
        "Selected scheduled pipeline %s run %s (%s)",
        image.pipeline_id,
        run_id,
        build["buildNumber"],
    )
    image.image.path.parent.mkdir(parents=True, exist_ok=True)
    # Preserve the cached image until download and unique-file validation succeed.
    with tempfile.TemporaryDirectory(dir=image.image.path.parent) as tempdir:
        subprocess.run(
            [
                "az",
                "pipelines",
                "runs",
                "artifact",
                "download",
                "--organization",
                image.org,
                "--project",
                image.project,
                "--run-id",
                str(run_id),
                "--artifact-name",
                image.artifact_name,
                "--path",
                tempdir,
            ],
            check=True,
        )
        matches = list(Path(tempdir).rglob(image.filename))
        if len(matches) != 1 or not matches[0].is_file():
            raise RuntimeError(
                f"Expected exactly one {image.filename} in pipeline run "
                f"{run_id}, found {len(matches)}"
            )
        matches[0].replace(image.image.path)


def main():
    parser = argparse.ArgumentParser(description="Acquire genuine Tailor base inputs.")
    commands = parser.add_subparsers(dest="kind", required=True)
    universal = commands.add_parser("universal")
    universal.add_argument("destination", type=Path)
    universal.add_argument("--package-name", required=True)
    universal.add_argument("--version", default="*")
    universal.add_argument(
        "--organization", dest="org", default="https://dev.azure.com/mariner-org/"
    )
    universal.add_argument("--project", default="36d030d6-1d99-4ebd-878b-09af1f4f722f")
    universal.add_argument("--feed", default="AzureLinuxArtifacts")
    universal.set_defaults(pipeline_id=None, glob="*.vhdx")
    pipeline = commands.add_parser("pipeline")
    pipeline.add_argument("destination", type=Path)
    pipeline.add_argument("--pipeline-id", type=int, required=True)
    pipeline.add_argument("--artifact-name", required=True)
    pipeline.add_argument("--filename", required=True)
    pipeline.add_argument("--repository-name", required=True)
    pipeline.add_argument("--repository-ref", action="append", required=True)
    pipeline.add_argument(
        "--organization", dest="org", default="https://dev.azure.com/mariner-org/"
    )
    pipeline.add_argument("--project", default="ACL")
    args = parser.parse_args()
    args.image = SimpleNamespace(path=args.destination, name=args.destination.stem)
    if args.kind == "pipeline":
        pairs = [value.split("=", 1) for value in args.repository_ref]
        if (
            args.pipeline_id <= 0
            or any(len(pair) != 2 or not all(pair) for pair in pairs)
            or len({pair[0] for pair in pairs}) != len(pairs)
        ):
            parser.error(
                "Provide a positive pipeline ID and distinct repository=ref pairs."
            )
        args.repository_refs = dict(pairs)
        if "self" not in args.repository_refs:
            parser.error("The pipeline's self repository ref is required.")
    download_base_image(args)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
