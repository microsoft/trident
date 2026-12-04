import logging
from pathlib import Path
import json
from typing import List, Optional

from builder import ImageConfig, ArtifactManifest
from .builder import build_image
from . import download

log = logging.getLogger(__name__)


def find_image(configs: List[ImageConfig], name: str) -> ImageConfig:
    exact = [
        config for config in configs if name in {config.file_name(), config.tailor_cell}
    ]
    if exact:
        return exact[0]
    matches = [config for config in configs if config.name == name]
    if matches:
        return next(
            (config for config in matches if config.output_format.ext() == "cosi"),
            matches[0],
        )
    raise ValueError(f"Image '{name}' is not defined")


def list_configs(
    *, configs: List[ImageConfig], filter_type: Optional[str] = None
) -> None:
    names = dict.fromkeys(
        config.name
        for config in configs
        if filter_type is None or config.output_format.ext() == filter_type
    )
    for name in names:
        print(name)


def list_files(*, configs: List[ImageConfig], output_dir: Path) -> None:
    for config in configs:
        print(output_dir / config.file_name())


def list_dependencies(*, configs: List[ImageConfig], name: str) -> None:
    image = find_image(configs, name)
    for dep in image.dependencies():
        print(dep)


def show_artifact(*, artifacts: ArtifactManifest, item: str) -> None:
    item = getattr(artifacts, item.replace("-", "_"))
    if isinstance(item, str):
        print(item)
    elif isinstance(item, list):
        for i in item:
            print(i)
    else:
        raise ValueError(f"Unknown item type: {type(item)}")


def show_image(
    *,
    configs: List[ImageConfig],
    name: str,
    field_name: str,
    devops_var: Optional[str] = None,
) -> None:
    image = find_image(configs, name)
    field = getattr(image, field_name.replace("-", "_"), None)

    out: str = None

    if field is None:
        raise ValueError(f"Field '{field_name}' not found in image '{name}'")
    if isinstance(field, str):
        out = field
    elif isinstance(field, list):
        out = "\n".join([str(i) for i in field])
    elif hasattr(field, "__str__") and callable(field.__str__):
        out = str(field)
    else:
        raise ValueError(f"Unknown field type: {type(field)}")

    if devops_var:
        print(f"##vso[task.setvariable variable={devops_var}]{out}")
    else:
        print(out)


def build(
    *,
    artifacts: ArtifactManifest,
    configs: List[ImageConfig],
    name: str,
    container_name: str,
    output_dir: Path,
    clones: int,
    dry_run: bool,
    force: bool,
    image_architecture: Optional[str] = None,
    download: bool = True,
) -> None:
    image = find_image(configs, name)
    if not image.base_image.path.exists() and download and not dry_run:
        download_base_image(artifacts=artifacts, name=image.base_image.name)
    build_image(
        container_image=container_name,
        image=image,
        output_dir=output_dir,
        artifacts=artifacts,
        clones=clones,
        image_architecture=image_architecture,
        dry_run=dry_run,
        force=force,
    )


def download_base_image(
    *,
    artifacts: ArtifactManifest,
    name: str,
) -> None:
    if name in {"azl4", "azl4_arm64"}:
        from builder import BaseImage

        image = BaseImage.AZL4 if name == "azl4" else BaseImage.AZL4_ARM64
        download.download_catalog_base_image(image)
        return
    image_manifest = next(
        (img for img in artifacts.base_images if img.image.name == name), None
    )
    if image_manifest is None:
        raise ValueError(f"Image '{name}' not found in artifacts")
    log.info(f"Downloading base image '{name}' to '{image_manifest.image.path}'")
    download.download_base_image(image_manifest)


def generate_matrix(
    *,
    configs: List[ImageConfig],
    arch: str,
    indent: Optional[int] = None,
) -> None:
    matrix = {}
    for config in configs:
        if config.architecture == arch:
            key = config.name
            if (
                any(
                    other.name == config.name and other.output_format.ext() == "cosi"
                    for other in configs
                )
                and config.output_format.ext() != "cosi"
            ):
                key += "-" + config.output_format.ext()
            matrix[key] = {
                "image_name": config.file_name(),
                "base_image": config.base_image.name,
                "img_file": str(config.base_image.path),
            }
    print(json.dumps(matrix, indent=indent))
