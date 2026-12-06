import os
from pathlib import Path

BUILD_DIR = "/tmp"
HOST_PATH = Path("/host")


def build_path(path: Path) -> Path:
    """
    Convert a host filesystem path to its corresponding path inside the Docker container.

    The Docker container mounts the host's root filesystem at /host, so this function
    transforms absolute host paths like '/home/user/file.txt' to container paths
    like '/host/home/user/file.txt'.

    Args:
        path: Absolute or relative path on the host filesystem

    Returns:
        Path that can be used inside the Docker container to access the same file

    Example:
        build_path(Path("/home/user/config.yaml")) -> Path("/host/home/user/config.yaml")
    """
    return HOST_PATH / path.absolute().relative_to(Path("/"))


def build_directory(output_file: Path, create=True):
    selected = os.environ.get("TRIDENT_IMAGE_BUILD_DIRECTORY")
    if selected is None:
        return BUILD_DIR
    root = Path(selected)
    if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError(
            "Image build directory must be an existing canonical absolute directory"
        )
    if output_file.stem in ("", ".", ".."):
        raise ValueError("Image output must have a file name")
    directory = root / output_file.stem
    if directory.is_symlink():
        raise ValueError("Image build directory must not be a symlink")
    if create:
        directory.mkdir(exist_ok=True)
    return build_path(directory)
