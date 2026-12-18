"""Small, read-only git helpers. All paths are repository-relative."""

import subprocess
from pathlib import Path
from typing import List, Optional, Tuple


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _split_z(out: str) -> List[str]:
    return [p for p in out.split("\0") if p]


def rev_parse(repo: Path, ref: str = "HEAD") -> str:
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def merge_base(repo: Path, a: str, b: str) -> str:
    return git(repo, "merge-base", a, b).strip()


def is_dirty(repo: Path) -> bool:
    """True when tracked files differ from HEAD or untracked, non-ignored files exist."""
    return bool(git(repo, "status", "--porcelain", "--untracked-files=normal").strip())


def changed_paths(
    repo: Path, base: str, head: Optional[str] = None
) -> Tuple[List[str], str]:
    """Paths changed since merge-base(base, head).

    With no `head`, compares the working tree (staged, unstaged and untracked
    files) against merge-base(base, HEAD). Renames are split into a delete and
    an add so both the old and the new path are mapped.
    """
    if head:
        mb = merge_base(repo, base, head)
        out = git(repo, "diff", "--name-only", "--no-renames", "-z", mb, head)
        return sorted(set(_split_z(out))), mb

    mb = merge_base(repo, base, "HEAD")
    paths = set(_split_z(git(repo, "diff", "--name-only", "--no-renames", "-z", mb)))
    paths.update(
        _split_z(git(repo, "ls-files", "--others", "--exclude-standard", "-z"))
    )
    return sorted(paths), mb


def tracked_files(repo: Path, ref: Optional[str] = None) -> List[str]:
    if ref:
        return _split_z(git(repo, "ls-tree", "-r", "--name-only", "-z", ref))
    return _split_z(git(repo, "ls-files", "-z"))
