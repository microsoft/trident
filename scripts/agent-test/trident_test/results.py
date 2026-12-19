"""Reading results files and deciding whether they count for the current commit."""

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from trident_test import schema
from trident_test.common import load_json


def load_result(
    path: Path, schema_name: str = "results"
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Returns (result, problem). `problem` is empty when the file is usable."""
    if not path.exists():
        return None, "no result"
    try:
        data = load_json(path)
    except (OSError, ValueError) as e:
        return None, f"unreadable result: {e}"
    errors = schema.validate_named(data, schema_name)
    if errors:
        return None, f"result does not match schema: {errors[0]}"
    return data, ""


def staleness(result: Dict[str, Any], head: str, tree_dirty: bool) -> str:
    """Why a result does not count for `head`; empty when it counts."""
    if result["commit"] != head:
        return f"stale: ran on {result['commit'][:12]}, HEAD is {head[:12]}"
    if result.get("dirty"):
        return "stale: ran on a dirty tree"
    if tree_dirty:
        return "stale: working tree has uncommitted changes"
    if result.get("partial"):
        return "partial run (--only); rerun the full tier"
    return ""
