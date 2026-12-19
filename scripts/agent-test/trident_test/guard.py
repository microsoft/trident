"""`guard`: fail when the change touches paths outside an allow list.

Used by the add-a-test procedure, which must only touch test files.
"""

from typing import List, Optional, Tuple

from trident_test import gitops, globs
from trident_test.common import HarnessError, Paths, UsageError


def outside(
    paths: Paths, allow: List[str], base: str, head: Optional[str] = None
) -> Tuple[List[str], int]:
    """Returns (changed paths not matching any allow glob, total changed paths)."""
    if not allow:
        raise UsageError("guard needs at least one --allow glob")
    for pattern in allow:
        try:
            globs.compile_glob(pattern)
        except globs.GlobError as e:
            raise UsageError(str(e)) from None
    try:
        changed, _ = gitops.changed_paths(paths.repo, base, head)
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None
    return [p for p in changed if not globs.match_any(allow, p)], len(changed)
