#!/usr/bin/env python3
"""Select the test suites a change needs, from a repository's factory test catalog.

Subcommands:
  check      validate the catalog: structure, references, and that every path glob
             and suite source still matches a tracked file
  probe      detect which capabilities this environment has
  select     map changed paths to areas and suites, split by what can run here
  self-test  run this script's own tests

Only the Python standard library is required, plus PyYAML to read the catalog.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_CATALOG = ".factory/tests/catalog.yaml"
SCHEMA_PATH = Path(__file__).with_name("catalog.schema.json")

# Capabilities that cannot be detected reliably; they are only present when the
# caller asserts them with --capabilities.
UNPROBEABLE = ("vm-image", "hardware", "pipeline-only")


class CatalogError(Exception):
    pass


# --------------------------------------------------------------------------- globs


@lru_cache(maxsize=None)
def glob_regex(pattern: str) -> re.Pattern[str]:
    """'*' and '?' stay within one path segment; '**' spans segments."""
    i, out = 0, []
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(pattern: str, path: str) -> bool:
    return glob_regex(pattern).match(path) is not None


# ------------------------------------------------------------------------- catalog


SPLIT_KINDS = ("suites", "areas")


def load_catalog(path: Path) -> dict:
    """Load the catalog file, filling a missing 'suites' or 'areas' list from the
    'suites/' or 'areas/' directory next to it: one item per '<id>.yaml' file, at
    any depth of subdirectories. The id comes from the file name only."""
    try:
        import yaml  # type: ignore
    except ImportError as exc:
        raise CatalogError(
            "PyYAML is not available; apply the catalog rules by hand and say so"
        ) from exc
    try:
        data = yaml.safe_load(path.read_text())
    except FileNotFoundError as exc:
        raise CatalogError(f"no catalog at {path}") from exc
    except yaml.YAMLError as exc:
        raise CatalogError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise CatalogError("the catalog must be a mapping")

    problems: list[str] = []
    for kind in SPLIT_KINDS:
        folder = path.parent / kind
        files = sorted(folder.rglob("*.y*ml")) if folder.is_dir() else []
        if kind in data:
            if files:
                problems.append(
                    f"'{kind}' is defined in {path.name} and in {kind}/; use one"
                )
            continue
        if not files:
            problems.append(
                f"no {kind}: define '{kind}' in {path.name} or add {kind}/<id>.yaml files"
            )
            continue
        items = []
        for f in files:
            rel = f.relative_to(path.parent)
            if f.suffix != ".yaml":
                problems.append(f"{rel}: use the '.yaml' extension")
                continue
            try:
                item = yaml.safe_load(f.read_text())
            except yaml.YAMLError as exc:
                problems.append(f"{rel}: {exc}")
                continue
            if not isinstance(item, dict):
                problems.append(f"{rel}: must hold a single mapping")
                continue
            if "id" in item:
                problems.append(f"{rel}: remove 'id'; the file name is the id")
                continue
            items.append({"id": f.stem, **item})
        data[kind] = items
    if problems:
        raise CatalogError("\n".join(problems))
    return data


def schema_capabilities() -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text())
    return list(schema["$defs"]["capability"]["enum"])


def structural_errors(cat: dict) -> list[str]:
    """Checks the schema rules that matter, without needing a JSON Schema library."""
    errors: list[str] = []
    caps = set(schema_capabilities())
    id_re = re.compile(r"^[a-z0-9][a-z0-9-]*$")
    kinds = {"lint", "unit", "integration", "functional", "e2e", "other"}

    allowed_top = {"schema_version", "always", "suites", "areas", "rules", "ignore"}
    for key in cat:
        if key not in allowed_top:
            errors.append(f"unknown top-level key '{key}'")
    if cat.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {SCHEMA_VERSION}, got {cat.get('schema_version')!r}"
        )
    shape = [
        f"'{key}' must be a list"
        for key in ("suites", "areas", "rules")
        if not isinstance(cat.get(key), list)
    ]
    if shape:
        return errors + shape

    def check_obj(kind: str, obj: dict, required: set, allowed: set) -> str:
        name = obj.get("id", "?") if isinstance(obj, dict) else "?"
        where = f"{kind} '{name}'"
        if not isinstance(obj, dict):
            errors.append(f"{kind} entries must be mappings")
            return where
        for k in required - obj.keys():
            errors.append(f"{where}: missing '{k}'")
        for k in obj.keys() - allowed:
            errors.append(f"{where}: unknown key '{k}'")
        if "id" in obj and not id_re.match(str(obj["id"])):
            errors.append(f"{where}: id must match {id_re.pattern}")
        return where

    def str_list(where: str, obj: dict, key: str, non_empty: bool = False) -> list:
        if key not in obj:
            return []
        value = obj[key]
        if not isinstance(value, list) or not all(
            isinstance(v, str) and v for v in value
        ):
            errors.append(f"{where}: '{key}' must be a list of non-empty strings")
            return []
        if non_empty and not value:
            errors.append(f"{where}: '{key}' must not be empty")
        return value

    seen: dict[str, set] = {"suite": set(), "area": set()}
    for s in cat["suites"]:
        where = check_obj(
            "suite",
            s,
            {"id", "kind", "description", "requires"},
            {
                "id",
                "kind",
                "description",
                "run",
                "pipeline",
                "sources",
                "requires",
                "minutes",
                "behaviours",
            },
        )
        if not isinstance(s, dict):
            continue
        if s.get("kind") not in kinds:
            errors.append(f"{where}: kind must be one of {sorted(kinds)}")
        if not s.get("run") and not s.get("pipeline"):
            errors.append(f"{where}: needs 'run' or 'pipeline'")
        for key in ("sources", "behaviours"):
            str_list(where, s, key)
        for c in str_list(where, s, "requires"):
            if c not in caps:
                errors.append(f"{where}: unknown capability '{c}'")
        if s.get("id") in seen["suite"]:
            errors.append(f"{where}: duplicate id")
        seen["suite"].add(s.get("id"))

    for a in cat["areas"]:
        where = check_obj(
            "area",
            a,
            {"id", "description", "paths"},
            {"id", "description", "paths", "behaviours"},
        )
        if not isinstance(a, dict):
            continue
        str_list(where, a, "paths", non_empty=True)
        str_list(where, a, "behaviours")
        if a.get("id") in seen["area"]:
            errors.append(f"{where}: duplicate id")
        seen["area"].add(a.get("id"))

    for n, r in enumerate(cat["rules"], 1):
        where = f"rule {n}"
        if not isinstance(r, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        for k in r.keys() - {"areas", "must", "should", "reason"}:
            errors.append(f"{where}: unknown key '{k}'")
        if not r.get("areas"):
            errors.append(f"{where}: needs 'areas'")
        areas, must, should = (
            str_list(where, r, k) for k in ("areas", "must", "should")
        )
        if not r.get("reason"):
            errors.append(f"{where}: needs 'reason'")
        if not r.get("must") and not r.get("should"):
            errors.append(f"{where}: needs 'must' or 'should'")
        for a in areas:
            if a not in seen["area"]:
                errors.append(f"{where}: unknown area '{a}'")
        for s in must + should:
            if s not in seen["suite"]:
                errors.append(f"{where}: unknown suite '{s}'")

    for s in str_list("catalog", cat, "always"):
        if s not in seen["suite"]:
            errors.append(f"always: unknown suite '{s}'")
    return errors


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True
    ).stdout
    return [line for line in out.splitlines() if line]


def staleness_errors(cat: dict, files: list[str]) -> list[str]:
    errors = []

    def any_match(pattern: str) -> bool:
        return any(matches(pattern, f) for f in files)

    for a in cat["areas"]:
        for p in a["paths"]:
            if not any_match(p):
                errors.append(f"area '{a['id']}': path '{p}' matches no tracked file")
    for s in cat["suites"]:
        for p in s.get("sources") or []:
            if not any_match(p):
                errors.append(
                    f"suite '{s['id']}': source '{p}' matches no tracked file"
                )
    for p in cat.get("ignore") or []:
        if not any_match(p):
            errors.append(f"ignore: '{p}' matches no tracked file")
    return errors


# ---------------------------------------------------------------------------- probe


def _ok(cmd: list[str], timeout: int = 20) -> bool:
    if shutil.which(cmd[0]) is None:
        return False
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def probe() -> dict[str, bool]:
    kvm = Path("/dev/kvm")
    found = {
        "rust": _ok(["cargo", "--version"]),
        "go": _ok(["go", "version"]),
        "python": _ok([sys.executable, "--version"]),
        "node": _ok(["node", "--version"]),
        "protoc": _ok(["protoc", "--version"]),
        "docker": _ok(["docker", "info"]),
        "network": _ok(
            ["git", "ls-remote", "--heads", "https://github.com/git/git.git", "master"]
        ),
        "root": os.geteuid() == 0 or _ok(["sudo", "-n", "true"]),
        "kvm": kvm.exists() and os.access(kvm, os.R_OK | os.W_OK),
        "libvirt": _ok(["virsh", "-c", "qemu:///system", "list"]),
        "azure": _ok(["az", "account", "show"]),
    }
    for cap in UNPROBEABLE:
        found[cap] = False
    return found


# --------------------------------------------------------------------------- select


def select(cat: dict, paths: list[str], capabilities: set[str]) -> dict:
    suites = {s["id"]: s for s in cat["suites"]}
    ignore = cat.get("ignore") or []
    area_hits: dict[str, list[str]] = {}
    unmapped = []
    for path in paths:
        hit = [
            a["id"] for a in cat["areas"] if any(matches(p, path) for p in a["paths"])
        ]
        for a in hit:
            area_hits.setdefault(a, []).append(path)
        if not hit and not any(matches(p, path) for p in ignore):
            unmapped.append(path)

    chosen: dict[str, dict] = {}

    def add(suite_id: str, level: str, reason: str) -> None:
        entry = chosen.setdefault(suite_id, {"level": level, "reasons": []})
        if level == "must":
            entry["level"] = "must"
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)

    for s in cat.get("always") or []:
        add(s, "must", "runs for every change")
    for rule in cat["rules"]:
        hit = [a for a in rule["areas"] if a in area_hits]
        if not hit:
            continue
        reason = f"{', '.join(hit)}: {rule['reason']}"
        for s in rule.get("must") or []:
            add(s, "must", reason)
        for s in rule.get("should") or []:
            add(s, "should", reason)

    result = []
    for sid, entry in chosen.items():
        s = suites[sid]
        missing = [c for c in s.get("requires") or [] if c not in capabilities]
        result.append(
            {
                "id": sid,
                "level": entry["level"],
                "runnable_here": not missing,
                "missing": missing,
                "run": s.get("run"),
                "pipeline": s.get("pipeline"),
                "minutes": s.get("minutes"),
                "reasons": entry["reasons"],
            }
        )
    result.sort(key=lambda r: (r["level"] != "must", not r["runnable_here"], r["id"]))
    return {
        "areas": {a: sorted(p) for a, p in sorted(area_hits.items())},
        "unmapped": sorted(unmapped),
        "suites": result,
        "blocking_gaps": [
            r["id"] for r in result if r["level"] == "must" and not r["runnable_here"]
        ],
    }


def changed_paths(root: Path, base: str, head: str | None) -> list[str]:
    rng = f"{base}...{head}" if head else base
    out = subprocess.run(
        # Without rename detection a move lists both the old and the new path.
        ["git", "diff", "--name-only", "--no-renames", rng],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    paths = set(line for line in out.splitlines() if line)
    if head is None:
        extra = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        paths.update(line for line in extra.splitlines() if line)
    return sorted(paths)


def render_markdown(sel: dict) -> str:
    lines = ["| Suite | Level | Runs here | Why |", "|---|---|---|---|"]
    for s in sel["suites"]:
        here = "yes" if s["runnable_here"] else f"no (needs {', '.join(s['missing'])})"
        lines.append(
            f"| `{s['id']}` | {s['level']} | {here} | {'; '.join(s['reasons'])} |"
        )
    if sel["unmapped"]:
        lines += ["", "Changed paths no catalog area covers:"]
        lines += [f"- `{p}`" for p in sel["unmapped"]]
    if sel["blocking_gaps"]:
        lines += [
            "",
            "Must-run suites this environment cannot run: "
            + ", ".join(f"`{s}`" for s in sel["blocking_gaps"]),
        ]
    return "\n".join(lines)


# ------------------------------------------------------------------------------ cli


def repo_root() -> Path:
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return Path(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--catalog", help=f"catalog path (default {DEFAULT_CATALOG})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="validate the catalog")
    sub.add_parser("probe", help="detect this environment's capabilities")
    sp = sub.add_parser("select", help="select suites for a change")
    src = sp.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--base", help="base revision; changed paths come from git diff base...head"
    )
    src.add_argument(
        "--paths", nargs="+", help="explicit paths (for example planned at design time)"
    )
    sp.add_argument(
        "--head",
        help="head revision (default: working tree, including untracked files)",
    )
    sp.add_argument(
        "--capabilities",
        help="comma-separated capabilities available; default: probe this environment",
    )
    sp.add_argument("--format", choices=("json", "markdown"), default="json")
    sub.add_parser("self-test", help="run this script's tests")
    args = ap.parse_args(argv)

    if args.cmd == "self-test":
        return self_test()
    if args.cmd == "probe":
        print(json.dumps(probe(), indent=2))
        return 0

    root = repo_root()
    cat_path = Path(args.catalog) if args.catalog else root / DEFAULT_CATALOG
    try:
        cat = load_catalog(cat_path)
    except CatalogError as exc:
        print("\n".join(f"error: {e}" for e in str(exc).splitlines()), file=sys.stderr)
        return 2
    errors = structural_errors(cat)
    if args.cmd == "check" and not errors:
        errors = staleness_errors(cat, tracked_files(root))
    if errors:
        print("\n".join(f"error: {e}" for e in errors), file=sys.stderr)
        return 1
    if args.cmd == "check":
        print(
            f"ok: {len(cat['suites'])} suites, {len(cat['areas'])} areas, "
            f"{len(cat['rules'])} rules"
        )
        return 0

    if args.capabilities is not None:
        caps = {c.strip() for c in args.capabilities.split(",") if c.strip()}
        unknown = caps - set(schema_capabilities())
        if unknown:
            print(f"error: unknown capabilities {sorted(unknown)}", file=sys.stderr)
            return 2
    else:
        caps = {c for c, ok in probe().items() if ok}
    paths = args.paths if args.paths else changed_paths(root, args.base, args.head)
    sel = select(cat, paths, caps)
    sel["capabilities"] = sorted(caps)
    print(json.dumps(sel, indent=2) if args.format == "json" else render_markdown(sel))
    return 0


# ------------------------------------------------------------------------ self-test


def self_test() -> int:
    import unittest

    sample = {
        "schema_version": 1,
        "always": ["lint"],
        "suites": [
            {
                "id": "lint",
                "kind": "lint",
                "description": "d",
                "run": "make lint",
                "requires": [],
            },
            {
                "id": "unit",
                "kind": "unit",
                "description": "d",
                "run": "make test",
                "requires": ["rust"],
                "sources": ["src/**/*.rs"],
            },
            {
                "id": "vm",
                "kind": "e2e",
                "description": "d",
                "pipeline": "ci.yml",
                "requires": ["kvm", "vm-image"],
            },
        ],
        "areas": [
            {"id": "core", "description": "d", "paths": ["src/**"]},
            {"id": "boot", "description": "d", "paths": ["src/boot/*.rs"]},
        ],
        "rules": [
            {"areas": ["core"], "must": ["unit"], "reason": "core logic"},
            {
                "areas": ["boot"],
                "must": ["vm"],
                "should": ["unit"],
                "reason": "boots a VM",
            },
        ],
        "ignore": ["docs/**"],
    }

    class T(unittest.TestCase):
        def test_globs(self):
            self.assertTrue(matches("src/**", "src/a/b.rs"))
            self.assertTrue(matches("src/**/*.rs", "src/a.rs"))
            self.assertTrue(matches("src/**/*.rs", "src/a/b/c.rs"))
            self.assertFalse(matches("src/*.rs", "src/a/b.rs"))
            self.assertFalse(matches("src/*.rs", "srcx/a.rs"))
            self.assertTrue(matches("**/Cargo.toml", "Cargo.toml"))
            self.assertTrue(matches("**/Cargo.toml", "a/b/Cargo.toml"))
            self.assertFalse(matches("a.rs", "a.rsx"))

        def test_valid_sample(self):
            self.assertEqual(structural_errors(sample), [])

        def test_structural_errors(self):
            bad = json.loads(json.dumps(sample))
            bad["suites"][1]["requires"] = ["kvmm"]
            bad["rules"][0]["must"] = ["nope"]
            bad["rules"][1]["areas"] = ["ghost"]
            bad["suites"][2].pop("pipeline")
            bad["extra"] = 1
            errs = "\n".join(structural_errors(bad))
            for needle in (
                "unknown capability 'kvmm'",
                "unknown suite 'nope'",
                "unknown area 'ghost'",
                "needs 'run' or 'pipeline'",
                "unknown top-level key 'extra'",
            ):
                self.assertIn(needle, errs)

        def test_list_fields_must_be_lists(self):
            bad = json.loads(json.dumps(sample))
            bad["suites"][1]["requires"] = None
            bad["areas"][0]["paths"] = "**"
            bad["rules"][0]["must"] = "unit"
            bad["always"] = None
            errs = "\n".join(structural_errors(bad))
            for needle in (
                "'requires' must be a list of non-empty strings",
                "'paths' must be a list of non-empty strings",
                "'must' must be a list of non-empty strings",
                "'always' must be a list of non-empty strings",
            ):
                self.assertIn(needle, errs)

        def test_schema_version(self):
            bad = dict(sample, schema_version=2)
            self.assertIn("schema_version", "\n".join(structural_errors(bad)))

        def test_select_levels_and_capabilities(self):
            sel = select(sample, ["src/boot/x.rs", "docs/a.md", "README.md"], {"rust"})
            by = {s["id"]: s for s in sel["suites"]}
            self.assertEqual(by["lint"]["level"], "must")
            self.assertEqual(
                by["unit"]["level"], "must"
            )  # must from core beats should from boot
            self.assertEqual(by["vm"]["level"], "must")
            self.assertFalse(by["vm"]["runnable_here"])
            self.assertEqual(by["vm"]["missing"], ["kvm", "vm-image"])
            self.assertEqual(sel["blocking_gaps"], ["vm"])
            self.assertEqual(sel["unmapped"], ["README.md"])
            self.assertEqual(
                sel["areas"], {"boot": ["src/boot/x.rs"], "core": ["src/boot/x.rs"]}
            )

        def test_select_runnable(self):
            sel = select(sample, ["src/boot/x.rs"], {"rust", "kvm", "vm-image"})
            self.assertEqual(sel["blocking_gaps"], [])

        def test_staleness(self):
            errs = staleness_errors(sample, ["src/a.rs"])
            self.assertTrue(any("src/boot/*.rs" in e for e in errs))
            self.assertTrue(any("docs/**" in e for e in errs))
            self.assertFalse(any("src/**/*.rs" in e for e in errs))

        def test_schema_and_script_agree(self):
            schema = json.loads(SCHEMA_PATH.read_text())
            self.assertEqual(
                schema["properties"]["schema_version"]["const"], SCHEMA_VERSION
            )
            for cap in UNPROBEABLE:
                self.assertIn(cap, schema_capabilities())

        def test_split_layout(self):
            try:
                import yaml  # type: ignore
            except ImportError:
                self.skipTest("PyYAML not available")
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                top = {k: v for k, v in sample.items() if k not in SPLIT_KINDS}
                (root / "catalog.yaml").write_text(yaml.safe_dump(top))
                for kind in SPLIT_KINDS:
                    for n, item in enumerate(sample[kind]):
                        f = root / kind / f"group{n % 2}" / f"{item['id']}.yaml"
                        f.parent.mkdir(parents=True, exist_ok=True)
                        body = {k: v for k, v in item.items() if k != "id"}
                        f.write_text(yaml.safe_dump(body))
                cat = load_catalog(root / "catalog.yaml")
                self.assertEqual(structural_errors(cat), [])
                for kind in SPLIT_KINDS:
                    key = lambda i: i["id"]
                    self.assertEqual(
                        sorted(cat[kind], key=key), sorted(sample[kind], key=key)
                    )

                (root / "areas" / "group0" / "extra.yaml").write_text(
                    yaml.safe_dump({"id": "extra", "description": "d", "paths": ["x"]})
                )
                (root / "areas" / "group0" / "Bad_Name.yaml").write_text(
                    yaml.safe_dump({"description": "d", "paths": ["x"]})
                )
                (root / "suites" / "lint.yml").write_text("id: lint")
                with self.assertRaises(CatalogError) as ctx:
                    load_catalog(root / "catalog.yaml")
                msg = str(ctx.exception)
                self.assertIn("extra.yaml: remove 'id'; the file name is the id", msg)
                self.assertIn("lint.yml: use the '.yaml' extension", msg)

                (root / "areas" / "group0" / "extra.yaml").unlink()
                (root / "suites" / "lint.yml").unlink()
                errs = "\n".join(structural_errors(load_catalog(root / "catalog.yaml")))
                self.assertIn("area 'Bad_Name': id must match", errs)

                (root / "catalog.yaml").write_text(yaml.safe_dump(sample))
                with self.assertRaises(CatalogError) as ctx:
                    load_catalog(root / "catalog.yaml")
                self.assertIn(
                    "'suites' is defined in catalog.yaml and in suites/",
                    str(ctx.exception),
                )

        def test_changed_paths_includes_untracked(self):
            with tempfile.TemporaryDirectory() as d:
                run = lambda *a: subprocess.run(
                    a, cwd=d, check=True, capture_output=True
                )
                run("git", "init", "-q")
                run(
                    "git",
                    "-c",
                    "user.email=t@t",
                    "-c",
                    "user.name=t",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "base",
                )
                Path(d, "new.rs").write_text("x")
                self.assertEqual(changed_paths(Path(d), "HEAD", None), ["new.rs"])

        def test_changed_paths_lists_both_sides_of_a_rename(self):
            with tempfile.TemporaryDirectory() as d:
                run = lambda *a: subprocess.run(
                    a, cwd=d, check=True, capture_output=True
                )
                commit = ("git", "-c", "user.email=t@t", "-c", "user.name=t")
                run("git", "init", "-q")
                Path(d, "old.rs").write_text("fn main() {}\n" * 20)
                run("git", "add", "old.rs")
                run(*commit, "commit", "-q", "-m", "base")
                run("git", "mv", "old.rs", "new.rs")
                run(*commit, "commit", "-q", "-m", "move")
                self.assertEqual(
                    changed_paths(Path(d), "HEAD~1", "HEAD"), ["new.rs", "old.rs"]
                )

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(T)
    ok = unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
