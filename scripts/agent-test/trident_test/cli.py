"""Command-line entry point. Exit codes:

0 ok, 1 test or policy failure, 2 usage or config error,
3 harness, infra or permission error, 4 pending or incomplete.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from trident_test import guard, known_failures, plan, regress, report, tiers
from trident_test.common import (
    DEFAULT_REPO,
    EXIT_HARNESS,
    EXIT_OK,
    EXIT_TEST_FAILURE,
    EXIT_USAGE,
    TIERS,
    HarnessError,
    Paths,
    UsageError,
    write_json,
)

E2E_UNAVAILABLE = (
    "trident-test e2e: not yet available (comes with the agent-e2e workflow)"
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # argparse exits 2 already; keep the message
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="trident-test", description="Pick, run and report Trident tests.")
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)

    pl = sub.add_parser("plan", help="map the diff to a tier and steps")
    pl.add_argument(
        "--base", default=plan.DEFAULT_BASE, help="base ref (default %(default)s)"
    )
    pl.add_argument("--head", help="plan a commit instead of the working tree")
    pl.add_argument(
        "--raise", dest="raise_to", choices=TIERS[1:], help="raise the tier"
    )
    pl.add_argument("--reason", help="why the tier is raised")
    pl.add_argument("--json", action="store_true", help="print plan.json")
    pl.add_argument(
        "--check-map", action="store_true", help="validate tests/test-map.yaml"
    )

    run = sub.add_parser("run", help="run a local tier")
    run.add_argument("tier", choices=["t0", "t1", "t2"])
    run.add_argument("--only", action="append", default=[], metavar="CHECK")
    run.add_argument("--fail-fast", action="store_true")
    run.add_argument(
        "--skip-preflight",
        action="store_true",
        help="skip the free-disk and tool checks before the tier starts",
    )

    rg = sub.add_parser(
        "regress", help="prove a test fails on the parent and passes on HEAD"
    )
    rg.add_argument("--test", required=True, help="cargo test filter")
    rg.add_argument("--package", "-p", help="cargo package")
    rg.add_argument("--parent", help="parent ref (default: merge-base with --base)")
    rg.add_argument("--base", default=plan.DEFAULT_BASE)
    rg.add_argument(
        "--carry",
        action="append",
        default=[],
        metavar="PATH",
        help="copy this file from the working tree into the parent checkout",
    )

    rp = sub.add_parser("report", help="write the PR Validation section")
    rp.add_argument("--format", choices=["md", "json"], default="md")
    rp.add_argument("--not-run", action="append", default=[], metavar="STEP=REASON")

    kf = sub.add_parser("known-failures", help="known-failure policy")
    kf_sub = kf.add_subparsers(dest="kf_command", required=True, parser_class=_Parser)
    kfc = kf_sub.add_parser("check", help="check tests/known-failures.yaml")
    kfc.add_argument("--pr-body", type=Path, help="file with the PR description")
    kfc.add_argument(
        "--offline", action="store_true", help="skip the GitHub issue-state check"
    )

    gd = sub.add_parser("guard", help="fail if the diff leaves the allow list")
    gd.add_argument("--allow", action="append", required=True, metavar="GLOB")
    gd.add_argument("--base", default=plan.DEFAULT_BASE)
    gd.add_argument("--head")

    e2e = sub.add_parser("e2e", help="E2E dispatch (not yet available)")
    e2e.add_argument("rest", nargs=argparse.REMAINDER)
    return p


def main(argv: Optional[List[str]] = None, repo: Optional[Path] = None) -> int:
    args = build_parser().parse_args(argv)
    paths = Paths(repo or DEFAULT_REPO)
    try:
        return _dispatch(args, paths)
    except UsageError as e:
        print(f"trident-test: {e}", file=sys.stderr)
        return EXIT_USAGE
    except HarnessError as e:
        print(f"trident-test: {e}", file=sys.stderr)
        return EXIT_HARNESS
    except KeyboardInterrupt:
        print("trident-test: interrupted; running checks were stopped", file=sys.stderr)
        return EXIT_HARNESS


def _dispatch(args: argparse.Namespace, paths: Paths) -> int:
    if args.command == "plan":
        return _plan(args, paths)
    if args.command == "run":
        if args.tier == "t2":
            print(E2E_UNAVAILABLE, file=sys.stderr)
            return EXIT_HARNESS
        return tiers.run_tier(
            paths,
            args.tier,
            only=args.only,
            fail_fast=args.fail_fast,
            skip_preflight=args.skip_preflight,
        )
    if args.command == "regress":
        return regress.run_regress(
            paths, args.test, args.package, args.parent, args.carry, args.base
        )
    if args.command == "report":
        rep = report.build_report(paths, report.parse_not_run(args.not_run))
        md, md_path = report.write_report(paths, rep)
        print(json.dumps(rep, indent=2) if args.format == "json" else md, end="")
        if args.format == "md":
            print(f"\n(written to {md_path})", file=sys.stderr)
        return report.exit_code(rep)
    if args.command == "known-failures":
        body = args.pr_body.read_text(encoding="utf-8") if args.pr_body else None
        problems = known_failures.run_check(paths, body, args.offline)
        for p in problems:
            print(f"known-failures: {p}", file=sys.stderr)
        if problems:
            return EXIT_TEST_FAILURE
        print(
            "known-failures: OK"
            + (" (issue state not checked)" if args.offline else "")
        )
        return EXIT_OK
    if args.command == "guard":
        bad, total = guard.outside(paths, args.allow, args.base, args.head)
        for p in bad:
            print(f"guard: outside the allow list: {p}", file=sys.stderr)
        if bad:
            return EXIT_TEST_FAILURE
        print(f"guard: OK ({total} changed path(s) inside the allow list)")
        return EXIT_OK
    if args.command == "e2e":
        print(E2E_UNAVAILABLE, file=sys.stderr)
        return EXIT_HARNESS
    raise UsageError(f"unknown command {args.command}")


def _plan(args: argparse.Namespace, paths: Paths) -> int:
    if args.check_map:
        problems = plan.check_map(paths)
        for p in problems:
            print(f"test-map: {p}", file=sys.stderr)
        if problems:
            return EXIT_USAGE
        unmapped = plan.unmapped_tracked(paths)
        print(
            f"test-map: OK ({len(unmapped)} tracked file(s) fall back to the default tier)"
        )
        return EXIT_OK
    if args.reason and not args.raise_to:
        raise UsageError("--reason only applies with --raise")
    result = plan.make_plan(
        paths,
        base=args.base,
        head=args.head,
        raise_to=args.raise_to,
        raise_reason=args.reason,
    )
    write_json(paths.out / "plan.json", result)
    print(json.dumps(result, indent=2) if args.json else plan.render_text(result))
    return EXIT_OK
