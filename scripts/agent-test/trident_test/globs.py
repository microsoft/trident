"""Gitignore-style path globs used by the test map and `guard`.

Rules, matching gitignore closely enough for path maps:
- A pattern with no "/" (other than a trailing one) matches at any depth,
  so "*.md" matches "a/b/c.md".
- A pattern containing "/" is anchored at the repository root. A leading "/"
  only forces anchoring.
- "**/" matches zero or more directories, a trailing "/**" matches everything
  below, "*" and "?" never cross "/".
- A pattern that matches a directory also matches everything inside it.
"""

import re
from functools import lru_cache
from typing import Iterable


class GlobError(ValueError):
    pass


@lru_cache(maxsize=None)
def compile_glob(pattern: str) -> "re.Pattern[str]":
    if not pattern or pattern.startswith("!"):
        raise GlobError(f"unsupported glob: {pattern!r}")
    anchored = "/" in pattern.rstrip("/")
    pat = pattern.strip("/")
    if not pat:
        raise GlobError(f"unsupported glob: {pattern!r}")

    out = []
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            out.append("/.*")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[":
            end = pat.find("]", i + 2)
            if end == -1:
                out.append(re.escape("["))
                i += 1
                continue
            body = pat[i + 1 : end]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = end + 1
        else:
            out.append(re.escape(pat[i]))
            i += 1

    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(f"^{prefix}{''.join(out)}(?:/.*)?$")


def match(pattern: str, path: str) -> bool:
    return compile_glob(pattern).match(path) is not None


def match_any(patterns: Iterable[str], path: str) -> bool:
    return any(match(p, path) for p in patterns)
