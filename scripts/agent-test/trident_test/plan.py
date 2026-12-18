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
SMOKE_BATCH = "smoke"
FUNCTIONAL_BATCH = "functional"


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


def load_batches(path: Path) -> Optional[Dict[str, Any]]:
    """The S4 harness contract; absent until the E2E driver lands."""
    if not path.exists():
        return None
    data = load_yaml(path)
    if not isinstance(data, dict) or not isinstance(data.get("batches"), list):
        raise UsageError(f"{path}: expected a 'batches' list")
    return data


def classify(test_map: Dict[str, Any], paths: Iterable[str]) -> Dict[str, Any]:
    """Applies every rule to every path. Highest tier wins; selections union."""
    default_tier = test_map["default"]["tier"]
    tier = "none"
    reasons: List[Dict[str, str]] = []
    unmapped: List[str] = []
    sel: Dict[str, List[str]] = {"scenarios": [], "batches": [], "lanes": []}
    ring_ci = False
    notes: List[str] = []

    def add(kind: str, values: Iterable[str]) -> None:
        for v in values:
            if v not in sel[kind]:
                sel[kind].append(v)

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
            add("scenarios", rule.get("scenarios", []))
            add("batches", rule.get("batches", []))
            add("lanes", rule.get("lanes", []))
            ring_ci = ring_ci or rule.get("ring") == "ci"
            note = rule.get("note")
            if note and note not in notes:
                notes.append(note)

    return {
        "tier": tier,
        "reasons": reasons,
        "unmapped": unmapped,
        "selections": sel,
        "ringCi": ring_ci,
        "notes": notes,
    }


def _dispatch(step_id: str, tier: str, **fields: str) -> Dict[str, str]:
    return {"id": step_id, "kind": "dispatch", "tier": tier, **fields}


def build_steps(
    tier: str,
    selections: Dict[str, List[str]],
    ring_ci: bool,
    batches: Optional[Dict[str, Any]],
) -> List[Dict[str, str]]:
    """Tier expansion. Without batches.yaml, E2E selections stay unresolved."""
    rank = tier_rank(tier)
    steps: List[Dict[str, str]] = []
    if rank >= tier_rank("T0"):
        steps.append(
            {
                "id": "t0",
                "kind": "local",
                "tier": "T0",
                "command": "trident-test run t0",
            }
        )
    if rank >= tier_rank("T1"):
        steps.append(
            {
                "id": "t1",
                "kind": "local",
                "tier": "T1",
                "command": "trident-test run t1",
            }
        )
    if rank >= tier_rank("T2"):
        steps.append(_dispatch(FUNCTIONAL_BATCH, "T2", batch=FUNCTIONAL_BATCH))
    if rank >= tier_rank("T3"):
        steps.append(_dispatch(SMOKE_BATCH, "T3", batch=SMOKE_BATCH))

    wanted: List[Dict[str, str]] = []
    if rank >= tier_rank("T4"):
        picked = selections["batches"] or selections["scenarios"]
        if ring_ci or not picked:
            wanted.append(_dispatch("ring:ci", "T4", ring="ci"))
        wanted += [
            _dispatch(f"batch:{b}", "T4", batch=b) for b in selections["batches"]
        ]
        wanted += [
            _dispatch(f"scenario:{s}", "T4", scenario=s)
            for s in selections["scenarios"]
        ]
    if rank >= tier_rank("T5"):
        lanes = selections["lanes"]
        if not lanes and batches:
            lanes = sorted(batches.get("lanes", {}))
        if not lanes:
            wanted.append(_dispatch("lanes:all", "T5", lane="all"))
        wanted += [_dispatch(f"lane:{l}", "T5", lane=l) for l in lanes]

    if batches:
        wanted = _resolve(wanted, batches)
    have = {s.get("batch") or s["id"] for s in steps}
    for step in wanted:
        key = step.get("batch") or step["id"]
        if key not in have:
            steps.append(step)
            have.add(key)
    return steps


def _resolve(
    wanted: List[Dict[str, str]], batches: Dict[str, Any]
) -> List[Dict[str, str]]:
    """Turns ring, scenario and lane selections into concrete batch steps."""
    by_scenario = {}
    for b in batches["batches"]:
        for s in b.get("scenarios", []):
            by_scenario.setdefault(s, b["name"])
    lanes = batches.get("lanes", {})
    out: List[Dict[str, str]] = []
    for step in wanted:
        names: List[str] = []
        if step.get("ring") == "ci":
            names = [
                b["name"]
                for b in batches["batches"]
                if b.get("ring") == "ci" and b.get("kind", "storm") == "storm"
            ]
        elif "scenario" in step:
            names = (
                [by_scenario[step["scenario"]]]
                if step["scenario"] in by_scenario
                else []
            )
        elif step.get("lane") == "all":
            names = list(lanes.values())
        elif "lane" in step:
            names = [lanes[step["lane"]]] if step["lane"] in lanes else []
        else:
            out.append(step)
            continue
        if not names:
            out.append(step)
        out += [_dispatch(f"batch:{n}", step["tier"], batch=n) for n in names]
    return out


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
    batches = load_batches(paths_cfg.batches)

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

    not_runnable = tiers_cfg.get("notRunnable", []) if tier != "none" else []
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
        "steps": build_steps(tier, result["selections"], result["ringCi"], batches),
        "notRunnable": not_runnable,
        "notes": result["notes"],
    }


def check_map(paths_cfg: Paths) -> List[str]:
    """Problems with tests/test-map.yaml against the tracked tree; empty is OK."""
    repo = paths_cfg.repo
    test_map = load_test_map(paths_cfg.test_map)
    batches = load_batches(paths_cfg.batches)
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

    if batches:
        names = {b["name"] for b in batches["batches"]}
        scenarios = {s for b in batches["batches"] for s in b.get("scenarios", [])}
        lanes = set(batches.get("lanes", {}))
        for rule in test_map["rules"]:
            for kind, known in (
                ("batches", names),
                ("scenarios", scenarios),
                ("lanes", lanes),
            ):
                for name in rule.get(kind, []):
                    if name not in known:
                        problems.append(
                            f"rule {rule['id']!r}: unknown {kind[:-1]} {name!r}"
                        )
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
