"""`plan`: map a diff to the minimum test tier and the steps that tier needs."""

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from trident_test import globs, gitops, schema
from trident_test.common import (
    SCHEMA_VERSION,
    TIERS,
    HarnessError,
    Paths,
    UsageError,
    load_yaml,
    max_tier,
    tier_rank,
)

DEFAULT_BASE = "origin/main"
# Tiers at or above this need VM-based tests that agent runners cannot run.
E2E_TIER = "T2"
E2E_NOT_RUN = {
    "what": "E2E",
    "reason": "not run on agent runners",
    "coveredBy": "the internal pipelines",
}


def load_test_map(path: Path) -> Dict[str, Any]:
    data = load_yaml(path)
    errors = schema.validate_named(data, "test-map")
    seen = set()
    for rule in (data or {}).get("rules", []) if isinstance(data, dict) else []:
        rid = rule.get("id") if isinstance(rule, dict) else None
        if rid in seen:
            errors.append(f"duplicate rule id {rid!r}")
        seen.add(rid)
        for pattern in rule.get("paths", []) if isinstance(rule, dict) else []:
            try:
                globs.compile_glob(pattern)
            except globs.GlobError as e:
                errors.append(f"rule {rid!r}: {e}")
    if errors:
        raise UsageError(f"{path} is invalid:\n  " + "\n  ".join(errors))
    return data


def classify(test_map: Dict[str, Any], paths: Iterable[str]) -> Dict[str, Any]:
    """Applies every rule to every path. The highest tier wins."""
    default_tier = test_map["default"]["tier"]
    tier = "none"
    reasons: List[Dict[str, str]] = []
    unmapped: List[str] = []
    notes: List[str] = []

    for path in paths:
        matched = [r for r in test_map["rules"] if globs.match_any(r["paths"], path)]
        if not matched:
            unmapped.append(path)
            reasons.append({"path": path, "rule": "default", "tier": default_tier})
            tier = max_tier(tier, default_tier)
            continue
        best = max(matched, key=lambda r: tier_rank(r["tier"]))
        reasons.append({"path": path, "rule": best["id"], "tier": best["tier"]})
        tier = max_tier(tier, best["tier"])
        for rule in matched:
            note = rule.get("note")
            if note and note not in notes:
                notes.append(note)

    return {
        "tier": tier,
        "reasons": reasons,
        "unmapped": unmapped,
        "notes": notes,
    }


def build_steps(tier: str) -> List[Dict[str, str]]:
    """Local steps for the tier. E2E tiers add no runnable step here."""
    rank = tier_rank(tier)
    return [
        {
            "id": t,
            "kind": "local",
            "tier": t.upper(),
            "command": f"trident-test run {t}",
        }
        for t in ("t0", "t1")
        if rank >= tier_rank(t.upper())
    ]


def make_plan(
    paths_cfg: Paths,
    base: str = DEFAULT_BASE,
    head: Optional[str] = None,
    raise_to: Optional[str] = None,
    raise_reason: Optional[str] = None,
) -> Dict[str, Any]:
    repo = paths_cfg.repo
    test_map = load_test_map(paths_cfg.test_map)
    tiers_cfg = load_yaml(paths_cfg.tiers)

    try:
        changed, mb = gitops.changed_paths(repo, base, head)
        commit = gitops.rev_parse(repo, head or "HEAD")
        dirty = False if head else gitops.is_dirty(repo)
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None

    result = classify(test_map, changed)
    computed = result["tier"]
    tier = computed
    raised = None
    if raise_to:
        if not raise_reason:
            raise UsageError("--raise needs --reason")
        if tier_rank(raise_to) < tier_rank(computed):
            raise UsageError(
                f"--raise {raise_to} is below the computed tier {computed}; "
                "tiers can only be lowered by a human in the PR"
            )
        if raise_to != computed:
            raised = {"from": computed, "to": raise_to, "reason": raise_reason}
            tier = raise_to

    not_runnable = list(tiers_cfg.get("notRunnable", [])) if tier != "none" else []
    if tier_rank(tier) >= tier_rank(E2E_TIER):
        not_runnable.insert(0, {**E2E_NOT_RUN, "tier": tier})
    return {
        "schemaVersion": SCHEMA_VERSION,
        "commit": commit,
        "base": mb,
        "baseRef": base,
        "dirty": dirty,
        "tier": tier,
        "computedTier": computed,
        "reasons": result["reasons"],
        "unmapped": result["unmapped"],
        "raised": raised,
        "steps": build_steps(tier),
        "notRunnable": not_runnable,
        "notes": result["notes"],
    }


def check_map(paths_cfg: Paths) -> List[str]:
    """Problems with tests/test-map.yaml against the tracked tree; empty is OK."""
    repo = paths_cfg.repo
    test_map = load_test_map(paths_cfg.test_map)
    try:
        files = gitops.tracked_files(repo)
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None

    problems: List[str] = []
    for rule in test_map["rules"]:
        for pattern in rule["paths"]:
            if not any(globs.match(pattern, f) for f in files):
                problems.append(
                    f"rule {rule['id']!r}: glob {pattern!r} matches no tracked file"
                )

    top_dirs = sorted({f.split("/", 1)[0] for f in files if "/" in f})
    for d in top_dirs:
        inside = [f for f in files if f.startswith(d + "/")]
        if not any(
            globs.match_any(r["paths"], f) for r in test_map["rules"] for f in inside
        ):
            problems.append(f"top-level directory {d!r} has no rule")

    return problems


def unmapped_tracked(paths_cfg: Paths) -> List[str]:
    test_map = load_test_map(paths_cfg.test_map)
    try:
        files = gitops.tracked_files(paths_cfg.repo)
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None
    return [
        f
        for f in files
        if not any(globs.match_any(r["paths"], f) for r in test_map["rules"])
    ]


def render_text(plan: Dict[str, Any]) -> str:
    lines = [
        f"Tier: {plan['tier']}"
        + (
            f" (raised from {plan['raised']['from']}: {plan['raised']['reason']})"
            if plan["raised"]
            else ""
        ),
        f"Commit: {plan['commit'][:12]}{' (dirty tree)' if plan['dirty'] else ''}"
        f"  base: {plan['base'][:12]} ({plan['baseRef']})",
        f"Changed paths: {len(plan['reasons'])}",
    ]
    by_rule: Dict[str, List[str]] = {}
    tier_of: Dict[str, str] = {}
    for r in plan["reasons"]:
        by_rule.setdefault(r["rule"], []).append(r["path"])
        tier_of[r["rule"]] = r["tier"]
    for rule in sorted(by_rule, key=lambda k: -TIERS.index(tier_of[k])):
        paths = by_rule[rule]
        sample = ", ".join(paths[:3]) + (
            f" (+{len(paths) - 3} more)" if len(paths) > 3 else ""
        )
        lines.append(f"  {tier_of[rule]:<4} {rule}: {sample}")
    if plan["unmapped"]:
        lines.append(
            f"Unmapped (defaulted to the map default; add rules): {len(plan['unmapped'])}"
        )
    lines.append("Steps:")
    for s in plan["steps"] or [{"id": "(none)", "kind": "-"}]:
        lines.append(f"  - {s['id']} [{s['kind']}]")
    for n in plan["notes"]:
        lines.append(f"Note: {n}")
    return "\n".join(lines)
