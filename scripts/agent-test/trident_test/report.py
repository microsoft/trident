"""`report`: build the PR Validation section from plan and results files."""

from typing import Any, Dict, List, Optional, Tuple

from trident_test import gitops, plan as planmod, schema
from trident_test.common import (
    EXIT_OK,
    EXIT_PENDING,
    EXIT_TEST_FAILURE,
    SCHEMA_VERSION,
    HarnessError,
    Paths,
    UsageError,
    load_json,
    tier_rank,
    write_json,
)
from trident_test.results import load_result, staleness

DISPATCH_PENDING = (
    "E2E dispatch is not available yet; run it on ADO or mark it --not-run"
)


def current_plan(paths: Paths, head: str) -> Dict[str, Any]:
    """Plans HEAD plus local changes against origin/main for the report.

    The report always uses the default base, so a narrower `plan --base` cannot
    hide paths. A `--raise` recorded in plan.json for this commit and base is
    carried forward while it is still above the computed tier. plan.json itself
    is never rewritten here.
    """
    fresh = planmod.make_plan(paths, base=planmod.DEFAULT_BASE)
    prior = _load_plan(paths.out / "plan.json")
    raised = prior["raised"] if prior else None
    if (
        raised
        and prior["commit"] == head
        and prior["base"] == fresh["base"]
        and tier_rank(raised["to"]) > tier_rank(fresh["computedTier"])
    ):
        fresh = planmod.make_plan(
            paths,
            base=planmod.DEFAULT_BASE,
            raise_to=raised["to"],
            raise_reason=raised["reason"],
        )
    return fresh


def _load_plan(path) -> Optional[Dict[str, Any]]:
    try:
        data = load_json(path)
    except (OSError, ValueError):
        return None
    return None if schema.validate_named(data, "plan") else data


def _local_row(
    step: Dict[str, Any], paths: Paths, head: str, dirty: bool
) -> Dict[str, Any]:
    row = {"tier": step["tier"], "what": step["command"], "source": "agent"}
    result, problem = load_result(paths.results / f"{step['id']}.json")
    if result is None:
        return {**row, "result": "Pending", "detail": problem}
    stale = staleness(result, head, dirty)
    if stale:
        return {**row, "result": "Pending", "detail": stale}
    checks = result["checks"]
    passed = [c for c in checks if c["status"] == "passed"]
    if result["status"] == "passed":
        notes = [f"{c['name']}: {c['summary']}" for c in checks if c.get("summary")]
        detail = f"{len(passed)}/{len(checks)} checks" + (
            f"; {'; '.join(notes)}" if notes else ""
        )
        return {**row, "result": "Passed", "detail": detail}
    bad = [
        f"{c['name']} {c['status']}"
        + (f" ({c['summary']})" if c.get("summary") else "")
        for c in checks
        if c["status"] != "passed"
    ]
    return {
        **row,
        "result": "Failed",
        "detail": f"{len(passed)}/{len(checks)} checks passed; " + "; ".join(bad),
    }


def _dispatch_row(step: Dict[str, Any]) -> Dict[str, Any]:
    target = next(
        f"{k} {step[k]}" for k in ("batch", "scenario", "ring", "lane") if k in step
    )
    return {
        "tier": step["tier"],
        "what": f"agent-e2e {target}",
        "result": "Pending",
        "detail": DISPATCH_PENDING,
        "source": "dispatched",
    }


def _plan_reason(plan: Dict[str, Any]) -> str:
    if plan["tier"] == "none":
        return "no tested paths changed"
    top = [r for r in plan["reasons"] if r["tier"] == plan["computedTier"]]
    if not top:
        return "raised by the agent"
    first = top[0]
    more = f" and {len(top) - 1} more path(s)" if len(top) > 1 else ""
    return f"rule `{first['rule']}`: {first['path']}{more}"


def build_report(paths: Paths, not_run: Dict[str, str]) -> Dict[str, Any]:
    try:
        head = gitops.rev_parse(paths.repo)
        dirty = gitops.is_dirty(paths.repo)
    except gitops.GitError as e:
        raise HarnessError(str(e)) from None
    plan = current_plan(paths, head)

    step_ids = {s["id"] for s in plan["steps"]}
    unknown = sorted(set(not_run) - step_ids)
    if unknown:
        raise UsageError(
            f"--not-run names unknown step(s) {', '.join(unknown)}; "
            f"planned steps: {', '.join(sorted(step_ids)) or '(none)'}"
        )

    rows: List[Dict[str, Any]] = []
    for step in plan["steps"]:
        row = (
            _local_row(step, paths, head, dirty)
            if step["kind"] == "local"
            else _dispatch_row(step)
        )
        if row["result"] == "Pending" and step["id"] in not_run:
            row.update(result="Not run", detail=not_run[step["id"]], source="agent")
        rows.append(row)
    for item in plan["notRunnable"]:
        rows.append(
            {
                "tier": "-",
                "what": item["what"],
                "result": "Not run",
                "detail": f"{item['reason']}; {item['coveredBy']} cover it",
                "source": "policy",
            }
        )

    regression = _regression(paths, head, dirty)
    report = {
        "schemaVersion": SCHEMA_VERSION,
        "commit": head,
        "base": plan["base"],
        "dirty": dirty,
        "plan": {
            "tier": plan["tier"],
            "reason": _plan_reason(plan),
            "raised": plan["raised"],
            "unmapped": len(plan["unmapped"]),
        },
        "rows": rows,
        "notes": plan["notes"],
        "regression": regression,
        "complete": all(r["result"] != "Pending" for r in rows),
    }
    errors = schema.validate_named(report, "report")
    if errors:
        raise HarnessError("report does not match the schema: " + "; ".join(errors))
    return report


def _regression(paths: Paths, head: str, dirty: bool) -> Optional[Dict[str, Any]]:
    result, problem = load_result(paths.results / "regression.json", "regression")
    if result is None or staleness(result, head, dirty):
        return None
    return {k: result[k] for k in ("test", "parentCommit", "parent", "head", "status")}


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(report: Dict[str, Any]) -> str:
    plan = report["plan"]
    lines = [
        "## Validation",
        "",
        f"Plan: {plan['tier']} ({_cell(plan['reason'])}). Commit {report['commit'][:12]}"
        + (" with uncommitted changes" if report["dirty"] else "")
        + f", diffed against {planmod.DEFAULT_BASE} at {report['base'][:12]}.",
    ]
    if plan["raised"]:
        r = plan["raised"]
        lines.append(
            f"Tier raised from {r['from']} to {r['to']}: {_cell(r['reason'])}."
        )
    if plan["unmapped"]:
        lines.append(
            f"{plan['unmapped']} changed path(s) are not in `tests/test-map.yaml` and "
            "used the default tier."
        )
    lines += ["", "| Tier | Command / job | Result | Detail |", "|---|---|---|---|"]
    for row in report["rows"]:
        what = f"`{row['what']}`" if row["source"] == "agent" else row["what"]
        lines.append(
            f"| {row['tier']} | {_cell(what)} | {row['result']} | {_cell(row['detail'])} |"
        )
    for note in report["notes"]:
        lines.append(f"\nNote: {note}")
    reg = report["regression"]
    if reg:
        verdict = "fails on" if reg["status"] == "passed" else "does not fail on"
        lines.append(
            f"\nRegression test: `{reg['test']}` {verdict} the parent commit "
            f"{reg['parentCommit'][:12]} ({reg['parent']}) and is {reg['head']} here."
        )
    lines.append(
        "\nRows with a `trident-test` command were run by the coding agent; "
        "they are not independent CI."
    )
    return "\n".join(lines) + "\n"


def exit_code(report: Dict[str, Any]) -> int:
    results = {r["result"] for r in report["rows"]}
    regression = report["regression"]
    if "Failed" in results or (regression and regression["status"] != "passed"):
        return EXIT_TEST_FAILURE
    if "Pending" in results:
        return EXIT_PENDING
    return EXIT_OK


def parse_not_run(items: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in items:
        step, sep, reason = item.partition("=")
        if not sep or not step.strip() or not reason.strip():
            raise UsageError(f"--not-run expects <step>=<reason>, got {item!r}")
        out[step.strip()] = reason.strip()
    return out


def write_report(paths: Paths, report: Dict[str, Any]) -> Tuple[str, str]:
    md = render_markdown(report)
    write_json(paths.out / "report.json", report)
    (paths.out / "report.md").write_text(md, encoding="utf-8")
    return md, str(paths.out / "report.md")
