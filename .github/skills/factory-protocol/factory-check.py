#!/usr/bin/env python3
"""Mechanical checks for the software factory's outcome-deciding rules.

The prose in factory-protocol states the rules; this script enforces the ones that decide an
outcome, so a violation fails instead of depending on an agent remembering the rule. Rules are
versioned (`--rules 1`) so that an older job can be re-validated without reinterpretation.

Subcommands (rules version 1):

  outcome FILE [--spec SPEC] [--repo DIR]
      Validate the last outcome block in FILE: required fields and values, `breaks` on every
      blocking or major finding (an AC id that exists in SPEC, regression, introduced, design or
      convention:<rule>), and a test author's `paths` and `base_failures`. Unknown fields are
      warnings, not errors.
  reference --reference COMMIT --paths P [P ...] [--worktree]
      Fail if any reference test differs from COMMIT: in HEAD's tree, or with --worktree in the
      working tree. Trees are compared, not ancestry, so a rebase alone does not fail it.
  ready [--pr N] [--repo OWNER/NAME]
      Fail on conflict markers in tracked files. With --pr, also fail while a required check
      (every non-skipped check when none is required) is pending, failing or cancelled, or while
      a review thread is neither resolved nor answered.
  self-test
      Run the script's own tests.

Exit status: 0 when no rule is violated, 1 on a violation, 2 on a usage or tool error.
Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

RULE_VERSIONS = (1,)

ROLES = {
    "supervisor",
    "architect",
    "test-author",
    "coder",
    "quality",
    "tester",
    "analyst",
}
STAGES = {
    "baseline",
    "spec",
    "design",
    "design-review",
    "reference-tests",
    "reference-review",
    "task",
    "task-review",
    "integration-test",
    "acceptance",
    "retrospective",
}
VERDICTS = {"done", "approve", "request_changes", "pass", "fail", "blocked"}
SEVERITIES = {"blocking", "major", "minor"}
KNOWN_FIELDS = {
    "role",
    "stage",
    "task",
    "round",
    "verdict",
    "summary",
    "findings",
    "forwarded",
    "files",
    "unmapped",
    "environment_gaps",
    "friction",
    "evidence",
    "reference_commit",
    "paths",
    "registrations",
    "base_failures",
}
REQUIRED_FIELDS = ("role", "stage", "verdict", "summary")
BREAKS_FIXED = {"regression", "introduced", "design"}
FAILURE_KINDS = {"assertion", "panic", "missing-api"}
CONFLICT_MARKER = r"^(<<<<<<<|>>>>>>>)( |$)"
# `=======` is deliberately not a marker: it is a Markdown and reStructuredText underline.


class ParseError(Exception):
    def __init__(self, line: int, message: str):
        super().__init__(message)
        self.line = line


# ---- Minimal YAML subset -------------------------------------------------------------------
# Outcome blocks use block mappings and lists, flow lists and mappings, plain, quoted and
# block (| or >) scalars, and comments. That subset is parsed here; anything else is an error.


def _quote_step(quote: str | None, text: str, i: int) -> tuple[str | None, bool]:
    """Advance the quote state at text[i]; return (new quote, whether text[i+1] is escaped)."""
    ch = text[i]
    if quote == '"' and ch == "\\":
        return quote, True
    if quote == "'" and ch == "'" and text[i + 1 : i + 2] == "'":
        return quote, True
    if quote and ch == quote:
        return None, False
    if not quote and ch in "'\"" and _opens_quote(text, i):
        return ch, False
    return quote, False


def _opens_quote(text: str, i: int) -> bool:
    """A quote opens a quoted scalar only at the start of a value, never inside a plain one."""
    j = i - 1
    while j >= 0 and text[j] in " \t":
        j -= 1
    return j < 0 or text[j] in ",[{:-?"


def _strip_comment(text: str) -> str:
    quote, skip = None, False
    for i, ch in enumerate(text):
        if skip:
            skip = False
            continue
        if quote:
            quote, skip = _quote_step(quote, text, i)
        elif ch in "'\"" and _opens_quote(text, i):
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
    return text.rstrip()


def _split_flow(text: str, line: int) -> list[str]:
    parts, depth, quote, cur, skip = [], 0, None, "", False
    for i, ch in enumerate(text):
        if skip:
            cur += ch
            skip = False
            continue
        if quote:
            cur += ch
            quote, skip = _quote_step(quote, text, i)
            continue
        if ch in "'\"" and _opens_quote(text, i):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if depth or quote:
        raise ParseError(line, f"unbalanced flow value: {text}")
    if cur.strip():
        parts.append(cur.strip())
    return parts


def _split_key(text: str) -> tuple[str, str] | None:
    """Split `key: value` outside quotes and brackets; None if the text is not a mapping entry."""
    quote, depth, skip = None, 0, False
    for i, ch in enumerate(text):
        if skip:
            skip = False
            continue
        if quote:
            quote, skip = _quote_step(quote, text, i)
        elif ch in "'\"" and _opens_quote(text, i):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == ":" and depth == 0 and (i + 1 == len(text) or text[i + 1] == " "):
            key = text[:i].strip()
            if len(key) >= 2 and key[0] == key[-1] and key[0] in "'\"":
                key = _unquote(key)
            return key, text[i + 1 :].strip()
    return None


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", '"': '"', "\\": "\\", "/": "/"}


def _unquote(text: str) -> str:
    """Decode a quoted scalar: '' in single quotes, backslash escapes in double quotes."""
    body = text[1:-1]
    if text[0] == "'":
        return body.replace("''", "'")
    out, i = [], 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            out.append(_ESCAPES.get(body[i + 1], "\\" + body[i + 1]))
            i += 2
        else:
            out.append(body[i])
            i += 1
    return "".join(out)


def _scalar(text: str, line: int):
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        return [_scalar(p, line) for p in _split_flow(text[1:-1], line)]
    if text.startswith("{") and text.endswith("}"):
        out = {}
        for part in _split_flow(text[1:-1], line):
            kv = _split_key(part)
            if kv is None:
                raise ParseError(line, f"expected key: value in {text}")
            out[kv[0]] = _scalar(kv[1], line) if kv[1] else None
        return out
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return _unquote(text)
    if text in ("", "~", "null"):
        return None
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


def parse_yaml(text: str, first_line: int = 1):
    """Parse the outcome-block subset of YAML. Line numbers in errors count from first_line."""
    lines = []
    for n, raw in enumerate(text.splitlines()):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ParseError(first_line + n, "tabs are not allowed in indentation")
        lines.append((first_line + n, raw))
    pos = 0

    def next_content(i):
        while i < len(lines) and not _strip_comment(lines[i][1]).strip():
            i += 1
        return i

    def indent_of(raw):
        return len(raw) - len(raw.lstrip(" "))

    def block_scalar(style, parent_indent):
        nonlocal pos
        body = []
        ind = None
        while pos < len(lines):
            n, raw = lines[pos]
            if raw.strip() and indent_of(raw) <= parent_indent:
                break
            if raw.strip():
                ind = indent_of(raw) if ind is None else ind
                body.append(raw[ind:])
            else:
                body.append("")
            pos += 1
        joined = "\n".join(body).rstrip("\n")
        return joined if style == "|" else re.sub(r"(?<!\n)\n(?!\n)", " ", joined)

    def node(indent):
        nonlocal pos
        pos = next_content(pos)
        if pos >= len(lines):
            return None
        n, raw = lines[pos]
        if indent_of(raw) < indent:
            return None
        content = _strip_comment(raw).strip()
        if content.startswith("- ") or content == "-":
            return seq(indent_of(raw))
        return mapping(indent_of(raw))

    def value_after(rest, line_no, own_indent):
        nonlocal pos
        if rest in ("|", ">", "|-", ">-"):
            return block_scalar(rest[0], own_indent)
        if rest:
            return _scalar(rest, line_no)
        nxt = next_content(pos)
        if nxt < len(lines) and indent_of(lines[nxt][1]) > own_indent:
            return node(indent_of(lines[nxt][1]))
        if nxt < len(lines) and indent_of(lines[nxt][1]) == own_indent:
            c = _strip_comment(lines[nxt][1]).strip()
            if c.startswith("- ") or c == "-":
                return seq(own_indent)
        return None

    def mapping(indent):
        nonlocal pos
        out = {}
        while True:
            pos = next_content(pos)
            if pos >= len(lines):
                return out
            n, raw = lines[pos]
            ind = indent_of(raw)
            content = _strip_comment(raw).strip()
            if ind < indent or (ind == indent and content.startswith("-")):
                return out
            if ind > indent:
                raise ParseError(n, "unexpected indentation")
            kv = _split_key(content)
            if kv is None:
                raise ParseError(n, f"expected 'key: value', got: {content}")
            pos += 1
            out[kv[0]] = value_after(kv[1], n, indent)
            out.setdefault("__lines__", {})[kv[0]] = n

    def seq(indent):
        nonlocal pos
        out = []
        while True:
            pos = next_content(pos)
            if pos >= len(lines):
                return out
            n, raw = lines[pos]
            ind = indent_of(raw)
            content = _strip_comment(raw).strip()
            if ind != indent or not (content.startswith("- ") or content == "-"):
                if ind > indent:
                    raise ParseError(n, "unexpected indentation")
                return out
            item = content[1:].strip()
            if item in ("|", ">", "|-", ">-"):
                pos += 1
                out.append(block_scalar(item[0], indent))
                continue
            if not item:
                pos += 1
                out.append(node(indent + 1))
                continue
            kv = _split_key(item) if not item.startswith(("{", "[", "'", '"')) else None
            if kv is None:
                pos += 1
                out.append(_scalar(item, n))
                continue
            # A mapping that starts on the dash line: rewrite the line as an indented key.
            item_indent = indent + (len(content) - len(item)) + (ind - indent)
            lines[pos] = (n, " " * item_indent + item)
            out.append(mapping(item_indent))

    result = node(0)
    pos = next_content(pos)
    if pos < len(lines):
        raise ParseError(lines[pos][0], "unexpected content")
    return result


def strip_lines(obj):
    if isinstance(obj, dict):
        return {k: strip_lines(v) for k, v in obj.items() if k != "__lines__"}
    if isinstance(obj, list):
        return [strip_lines(v) for v in obj]
    return obj


# ---- Outcome blocks ------------------------------------------------------------------------


def find_outcome_block(text: str) -> tuple[int, str] | None:
    """Return (1-based line of `outcome:`, block text) for the last outcome block in text."""
    lines = text.splitlines()
    starts = [i for i, l in enumerate(lines) if re.match(r"^\s*outcome:\s*(#.*)?$", l)]
    if not starts:
        return None
    start = starts[-1]
    base = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines):
        l = lines[end]
        if l.strip().startswith("```"):
            break
        if l.strip().startswith("#"):
            end += 1
            continue
        if l.strip() and len(l) - len(l.lstrip()) <= base:
            break
        end += 1
    block = "\n".join(l[base:] if len(l) >= base else l for l in lines[start:end])
    return start + 1, block


def spec_ac_ids(spec_text: str) -> set[str]:
    return set(re.findall(r"^\s*(?:[-*]\s*)?\**(AC-\d+)\**\s*[:.]", spec_text, re.M))


def check_outcome(
    outcome: dict, where, spec_ids: set[str] | None, repo: Path | None
) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for one parsed outcome mapping. `where(path)` locates a field."""
    errors, warnings = [], []
    if not isinstance(outcome, dict):
        return [f"{where('outcome')}: outcome must be a mapping"], warnings
    for f in REQUIRED_FIELDS:
        if outcome.get(f) in (None, ""):
            errors.append(f"{where(f)}: missing required field '{f}'")
    for f in outcome:
        if f != "__lines__" and f not in KNOWN_FIELDS:
            warnings.append(f"{where(f)}: unknown field '{f}'")
    for f, allowed in (("role", ROLES), ("stage", STAGES), ("verdict", VERDICTS)):
        v = outcome.get(f)
        if v not in (None, "") and (not isinstance(v, str) or v not in allowed):
            errors.append(
                f"{where(f)}: '{f}' is '{v}', expected one of {sorted(allowed)}"
            )

    findings = outcome.get("findings")
    findings = [] if findings is None else findings
    if not isinstance(findings, list):
        errors.append(f"{where('findings')}: 'findings' must be a list")
        findings = []
    for i, fd in enumerate(findings):
        loc = where("findings", i)
        if not isinstance(fd, dict):
            errors.append(f"{loc}: finding must be a mapping")
            continue
        sev = fd.get("severity")
        if not isinstance(sev, str) or sev not in SEVERITIES:
            errors.append(
                f"{loc}: severity is '{sev}', expected one of {sorted(SEVERITIES)}"
            )
            continue
        if sev == "minor":
            continue
        brk = fd.get("breaks")
        if brk in (None, ""):
            errors.append(f"{loc}: a {sev} finding needs 'breaks'")
        elif not isinstance(brk, str):
            errors.append(f"{loc}: 'breaks' must be a single value")
        elif re.fullmatch(r"AC-\d+", brk):
            if spec_ids is None:
                warnings.append(f"{loc}: cannot verify {brk} without --spec")
            elif brk not in spec_ids:
                errors.append(
                    f"{loc}: 'breaks: {brk}' names no acceptance criterion in the spec"
                )
        elif brk.startswith("convention:"):
            if not brk[len("convention:") :].strip():
                errors.append(f"{loc}: 'breaks: convention:' must name the rule")
        elif brk not in BREAKS_FIXED:
            errors.append(
                f"{loc}: 'breaks' is '{brk}', expected an AC id, regression, introduced, "
                "design or convention:<rule>"
            )

    negative = {"approve": "request_changes", "pass": "fail"}.get(
        outcome.get("verdict")
    )
    if negative:
        for i, fd in enumerate(findings):
            if isinstance(fd, dict) and fd.get("severity") in ("blocking", "major"):
                errors.append(
                    f"{where('findings', i)}: verdict '{outcome['verdict']}' cannot carry a "
                    f"{fd['severity']} finding; use {negative}"
                )

    if outcome.get("role") == "test-author" and outcome.get("verdict") == "done":
        errors += check_reference_tests(outcome, where, repo)
    return errors, warnings


def check_no_reference_tests(outcome: dict, bf: dict, where) -> list[str]:
    """`change: none`: a job with no behaviour to pin (documentation only, or a refactor that
    must preserve behaviour). It writes no reference tests and must say why and what evidence
    replaces them; the reference review still judges that claim."""
    errors = []
    if outcome.get("paths") or outcome.get("registrations") or bf.get("tests"):
        errors.append(
            f"{where('base_failures')}: 'change: none' writes no reference tests; leave "
            "'paths', 'registrations' and 'base_failures.tests' empty"
        )
    for key, what in (
        ("reason", "why no test can fail on the base revision"),
        ("evidence", "the checks that verify the change instead"),
    ):
        v = bf.get(key)
        if not v or not (isinstance(v, str) or isinstance(v, list)):
            errors.append(
                f"{where('base_failures')}: 'change: none' needs 'base_failures.{key}': {what}"
            )
    return errors


def check_reference_tests(outcome: dict, where, repo: Path | None) -> list[str]:
    bf = outcome.get("base_failures")
    if isinstance(bf, dict) and bf.get("change") == "none":
        return check_no_reference_tests(outcome, bf, where)
    errors = []
    paths = outcome.get("paths")
    if not isinstance(paths, list) or not paths:
        errors.append(
            f"{where('paths')}: a test author's 'paths' must list the test files"
        )
        paths = []
    for p in paths:
        if not isinstance(p, str) or not p or p.endswith("/"):
            errors.append(f"{where('paths')}: '{p}' is not a file path")
        elif repo is not None and not (repo / p).is_file():
            errors.append(f"{where('paths')}: '{p}' is not a file in the repository")
    regs = outcome.get("registrations")
    regs = [] if regs is None else regs
    if not isinstance(regs, list):
        errors.append(
            f"{where('registrations')}: 'registrations' must be a list of "
            "{file, lines} entries"
        )
        regs = []
    for r in regs:
        f = r.get("file") if isinstance(r, dict) else None
        lines = r.get("lines") if isinstance(r, dict) else None
        if not isinstance(f, str) or not f or f.endswith("/"):
            errors.append(
                f"{where('registrations')}: each registration needs a 'file' path"
            )
        elif f in paths:
            errors.append(
                f"{where('registrations')}: '{f}' is also in 'paths'; a registration file "
                "is not a reference test"
            )
        if (
            not isinstance(lines, list)
            or not lines
            or not all(isinstance(l, str) and l.strip() for l in lines)
        ):
            errors.append(
                f"{where('registrations')}: each registration needs the exact declaration "
                "'lines' it added"
            )
    bf = outcome.get("base_failures")
    if not isinstance(bf, dict):
        errors.append(
            f"{where('base_failures')}: 'base_failures' must give the command, the change "
            "kind and each failing test"
        )
        return errors
    if not isinstance(bf.get("command"), str) or not bf.get("command"):
        errors.append(f"{where('base_failures')}: 'base_failures.command' is required")
    change = bf.get("change")
    if not isinstance(change, str) or change not in ("bug", "feature"):
        errors.append(
            f"{where('base_failures')}: 'base_failures.change' must be bug, feature or none"
        )
    tests = bf.get("tests")
    if not isinstance(tests, list) or not tests:
        errors.append(
            f"{where('base_failures')}: 'base_failures.tests' must list each failing test"
        )
        tests = []
    for t in tests:
        if not isinstance(t, dict) or not t.get("id"):
            errors.append(f"{where('base_failures')}: each failing test needs an 'id'")
            continue
        how = t.get("how")
        if not isinstance(how, str) or how not in FAILURE_KINDS:
            errors.append(
                f"{where('base_failures')}: test '{t['id']}' fails as '{how}', expected one of "
                f"{sorted(FAILURE_KINDS)}"
            )
        elif how == "missing-api" and change != "feature":
            errors.append(
                f"{where('base_failures')}: test '{t['id']}' only fails to compile; a bug fix "
                "needs a test that fails by assertion or panic"
            )
        elif how == "missing-api" and not t.get("detail"):
            errors.append(
                f"{where('base_failures')}: test '{t['id']}' must name the missing API in 'detail'"
            )
    return errors


def run_outcome(args) -> int:
    path = Path(args.file)
    text = path.read_text(encoding="utf-8")
    found = find_outcome_block(text)
    if found is None:
        print(f"{path}: error: no outcome block found")
        return 1
    start, block = found
    try:
        parsed = parse_yaml(block, start)
    except ParseError as e:
        print(f"{path}:{e.line}: error: outcome block does not parse: {e}")
        return 1
    outcome = parsed.get("outcome") if isinstance(parsed, dict) else None
    lines = outcome.get("__lines__", {}) if isinstance(outcome, dict) else {}

    def where(field, index=None):
        suffix = f"[{index}]" if index is not None else ""
        return f"{path}:{lines.get(field, start)}: outcome.{field}{suffix}"

    spec_ids = (
        spec_ac_ids(Path(args.spec).read_text(encoding="utf-8")) if args.spec else None
    )
    errors, warnings = check_outcome(
        outcome, where, spec_ids, Path(args.repo) if args.repo else None
    )
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    if not errors:
        print(f"ok: {path} (outcome block at line {start}, rules {args.rules})")
    return 1 if errors else 0


# ---- Reference tests -----------------------------------------------------------------------


def changed_reference_paths(
    root: Path, reference: str, paths: list[str], worktree: bool
) -> list[str]:
    cmd = ["git", "diff", "--name-only", reference] + ([] if worktree else ["HEAD"])
    out = subprocess.run(
        cmd + ["--"] + paths, cwd=root, check=True, capture_output=True, text=True
    ).stdout
    return sorted({l for l in out.splitlines() if l})


def missing_reference_paths(root: Path, reference: str, paths: list[str]) -> list[str]:
    """Paths that are not a plain repository-relative file in the reference commit."""
    out = []
    for p in paths:
        if p.startswith(("/", "./", "../")) or "/../" in p or p.endswith("/"):
            out.append(p)
            continue
        kind = subprocess.run(
            ["git", "cat-file", "-t", f"{reference}:{p}"],
            cwd=root,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if kind != "blob":
            out.append(p)
    return out


def lost_registrations(
    root: Path, reference: str, registrations: list[tuple[str, str]], worktree: bool
) -> list[str]:
    """Recorded test declarations missing from the reference commit or the current state.

    A registration file (for example a Rust source file declaring a test module) stays editable
    by the coder; only the recorded declaration lines must survive. The lines are recorded
    explicitly, not inferred from a diff, so they survive a replacement reference commit that
    only changes test files.
    """

    def blob(rev: str, p: str) -> str:
        r = subprocess.run(
            ["git", "show", f"{rev}:{p}"], cwd=root, capture_output=True, text=True
        )
        return r.stdout if r.returncode == 0 else ""

    lost = []
    for p, line in registrations:
        if worktree:
            current = (
                (root / p).read_text(encoding="utf-8") if (root / p).is_file() else ""
            )
        else:
            current = blob("HEAD", p)
        for label, text in (
            (f"reference commit {reference}", blob(reference, p)),
            ("current tree" if worktree else "HEAD", current),
        ):
            if line.strip() not in {l.strip() for l in text.splitlines()}:
                lost.append(f"{p}: '{line}' is missing in the {label}")
    return lost


def run_reference(args) -> int:
    root = Path(".")
    regs = [tuple(r) for r in (args.registration or [])]
    missing = missing_reference_paths(
        root, args.reference, args.paths + sorted({p for p, _ in regs})
    )
    for p in missing:
        print(f"error: {p}: not a file in the reference commit {args.reference}")
    changed = changed_reference_paths(root, args.reference, args.paths, args.worktree)
    for p in changed:
        print(f"error: {p}: reference test changed since {args.reference}")
    lost = lost_registrations(root, args.reference, regs, args.worktree)
    for l in lost:
        print(f"error: test registration: {l}")
    if missing or changed or lost:
        return 1
    print(f"ok: {len(args.paths)} reference test file(s) match {args.reference}")
    return 0


# ---- Ready ---------------------------------------------------------------------------------


def conflict_markers(root: Path) -> list[str]:
    r = subprocess.run(
        ["git", "grep", "-nE", CONFLICT_MARKER],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if r.returncode not in (0, 1):
        raise RuntimeError(r.stderr.strip())
    return [l for l in r.stdout.splitlines() if l]


def judge_checks(
    required: list[str], every: list[dict], draft: bool
) -> tuple[list[str], list[str]]:
    """(problems, warnings) for the pull request's checks.

    `required` names the required checks of the base branch. When there are none, every check
    that is not skipped counts. A required check that has not reported, or any counted check that
    is pending, failing, cancelled or skipped-but-required, blocks Ready.
    """
    problems, warnings = [], []
    if required:
        for name in required:
            runs = [c for c in every if c.get("name") == name]
            if not runs:
                problems.append(f"required check '{name}' has not reported")
            for c in runs:
                bucket = c.get("bucket")
                if bucket == "pass":
                    continue
                if draft and bucket == "skipping":
                    # Provisional: some workflows skip drafts and start on ready_for_review. The
                    # mandatory re-check after marking ready (draft=False) requires a pass.
                    warnings.append(
                        f"required check '{name}' was skipped on the draft; it must pass after "
                        "marking the pull request ready"
                    )
                else:
                    problems.append(f"required check '{name}' is {bucket}")
    else:
        pool = [c for c in every if c.get("bucket") != "skipping"]
        if not every:
            problems.append("no checks have run on the pull request yet")
        elif not pool and not draft:
            problems.append("every check on the pull request was skipped")
        problems += [
            f"check '{c.get('name')}' is {c.get('bucket')}"
            for c in pool
            if c.get("bucket") != "pass"
        ]
    if draft:
        warnings += [
            f"check '{c.get('name')}' was skipped on the draft; check again after marking it ready"
            for c in every
            if c.get("bucket") == "skipping" and c.get("name") not in required
        ]
    return problems, warnings


def is_bot(author: dict | None) -> bool:
    author = author or {}
    login = author.get("login") or ""
    return author.get("type") == "Bot" or login.endswith("[bot]")


def judge_threads(threads: list[dict], responders: set[str]) -> list[str]:
    """Review threads that block Ready.

    A thread an AI or bot reviewer started must be resolved (fixed, or declined with a reason).
    A thread a person started needs a reply from a responder (the pull request author or the
    account running the check) after both the opening comment and the last comment from anyone
    else; the person resolves it.
    """
    out = []
    for t in threads:
        comments = t.get("comments") or []
        if t.get("isResolved") or not comments:
            continue
        where = f"{t.get('path')}:{t.get('line')}"
        if is_bot(comments[0].get("author")):
            out.append(f"review thread on {where} from a bot reviewer is not resolved")
            continue
        last_other = max(
            (
                i
                for i, c in enumerate(comments)
                if (c.get("author") or {}).get("login") not in responders
            ),
            default=-1,
        )
        last_reply = max(
            (
                i
                for i, c in enumerate(comments)
                if (c.get("author") or {}).get("login") in responders
            ),
            default=-1,
        )
        # The opening comment always needs a reply, even when a responder opened the thread.
        if last_reply <= max(0, last_other):
            out.append(f"review thread on {where} has no reply to its last comment")
    return out


def _gh_json(args: list[str], ok_codes: tuple[int, ...] = (0,)):
    r = subprocess.run(["gh"] + args, capture_output=True, text=True)
    if r.returncode not in ok_codes or (r.returncode != 0 and not r.stdout.strip()):
        return None, r.stderr.strip()
    try:
        return json.loads(r.stdout or "null"), None
    except json.JSONDecodeError as e:
        raise RuntimeError(f"gh {' '.join(args[:2])}: unreadable output: {e}")


THREADS_QUERY = (
    "query($o:String!,$n:String!,$p:Int!,$after:String){repository(owner:$o,name:$n)"
    "{pullRequest(number:$p){reviewThreads(first:50,after:$after){pageInfo{hasNextPage "
    "endCursor} nodes{isResolved path line comments(first:100){totalCount nodes{author"
    "{__typename login}}}}}}}}"
)
RULES_QUERY = (
    "query($o:String!,$n:String!,$p:Int!){viewer{login} repository(owner:$o,name:$n)"
    "{pullRequest(number:$p){isDraft author{login} baseRef{name refUpdateRule"
    "{requiredStatusCheckContexts} branchProtectionRule{requiredStatusCheckContexts}}}}}"
)


def _graphql(query: str, **variables) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        if v is not None:
            args += ["-F", f"{k}={v}"]
    data, err = _gh_json(args)
    if data is None or "errors" in (data or {}):
        raise RuntimeError(f"gh api graphql: {err or data.get('errors')}")
    return data["data"]


def pr_state(pr: str, repo: str | None):
    if repo:
        owner, name = repo.split("/", 1)
    else:
        info, err = _gh_json(["repo", "view", "--json", "owner,name"])
        if info is None:
            raise RuntimeError(f"gh repo view: {err}")
        owner, name = info["owner"]["login"], info["name"]
    try:
        d = _graphql(RULES_QUERY, o=owner, n=name, p=pr)
        pull = d["repository"]["pullRequest"]
        base = pull["baseRef"] or {}
        required = set()
        for rule in (base.get("refUpdateRule"), base.get("branchProtectionRule")):
            required.update((rule or {}).get("requiredStatusCheckContexts") or [])
        responders = {d["viewer"]["login"], (pull["author"] or {}).get("login")}
        every, err = _gh_json(
            ["pr", "checks", pr, "--json", "name,bucket", "--repo", f"{owner}/{name}"],
            # gh exits 1 when a check failed and 8 when one is pending, still printing JSON.
            ok_codes=(0, 1, 8),
        )
        if every is None and "no checks reported" not in (err or ""):
            raise RuntimeError(f"gh pr checks: {err}")
        threads, after = [], None
        while True:
            page = _graphql(THREADS_QUERY, o=owner, n=name, p=pr, after=after)
            rt = page["repository"]["pullRequest"]["reviewThreads"]
            for n in rt["nodes"]:
                if n["comments"]["totalCount"] > len(n["comments"]["nodes"]):
                    raise RuntimeError(
                        f"review thread on {n['path']} has too many comments to read"
                    )
                threads.append(
                    {
                        "isResolved": n["isResolved"],
                        "path": n["path"],
                        "line": n["line"],
                        "comments": [
                            {
                                "author": {
                                    "login": (c["author"] or {}).get("login"),
                                    "type": (c["author"] or {}).get("__typename"),
                                }
                            }
                            for c in n["comments"]["nodes"]
                        ],
                    }
                )
            if not rt["pageInfo"]["hasNextPage"]:
                break
            after = rt["pageInfo"]["endCursor"]
    except (KeyError, TypeError) as e:
        raise RuntimeError(f"unexpected response from GitHub: missing {e}")
    return sorted(required), every or [], threads, responders, pull["isDraft"]


def run_ready(args) -> int:
    problems = [f"conflict marker: {m}" for m in conflict_markers(Path("."))]
    if args.pr:
        required, every, threads, responders, draft = pr_state(args.pr, args.repo)
        check_problems, warnings = judge_checks(required, every, draft)
        problems += check_problems + judge_threads(threads, responders)
        for w in warnings:
            print(f"warning: {w}")
    for p in problems:
        print(f"error: {p}")
    if not problems:
        print(
            "ok: no rule blocks Ready"
            + ("" if args.pr else " (pull request not checked)")
        )
    return 1 if problems else 0


# ---- Self-test -----------------------------------------------------------------------------


def self_test() -> int:
    import unittest

    sample = """Some report text.

```yaml
outcome:
  role: quality            # comment
  stage: task-review
  task: 2
  verdict: request_changes
  summary: "Two findings: one blocking."
  findings:
    - severity: blocking
      where: src/a.rs:10
      breaks: AC-2
      issue: Wrong value.
      fix: Return the right value.
    - {severity: minor, where: src/b.rs, issue: Naming, fix: Rename}
  files: []
  evidence:
    - "cargo test -p a -> 3 passed"
```
"""

    def check(text, spec="- AC-1: a\n- AC-2: b\n", repo=None):
        start, block = find_outcome_block(text)
        outcome = parse_yaml(block, start)["outcome"]
        ids = spec_ac_ids(spec) if spec is not None else None
        return check_outcome(outcome, lambda f, i=None: f"x:{f}", ids, repo)

    def git(d, *a):
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *a],
            cwd=d,
            check=True,
            capture_output=True,
        )

    class T(unittest.TestCase):
        def test_parses_subset(self):
            start, block = find_outcome_block(sample)
            self.assertEqual(start, 4)
            o = strip_lines(parse_yaml(block, start))["outcome"]
            self.assertEqual(o["task"], 2)
            self.assertEqual(o["summary"], "Two findings: one blocking.")
            self.assertEqual(
                o["findings"][1],
                {
                    "severity": "minor",
                    "where": "src/b.rs",
                    "issue": "Naming",
                    "fix": "Rename",
                },
            )
            self.assertEqual(o["evidence"], ["cargo test -p a -> 3 passed"])

        def test_valid_outcome_passes(self):
            self.assertEqual(check(sample), ([], []))

        def test_blocking_finding_needs_breaks(self):
            errs, _ = check(sample.replace("      breaks: AC-2\n", ""))
            self.assertTrue(any("needs 'breaks'" in e for e in errs))

        def test_breaks_values(self):
            for good in ("regression", "introduced", "design", "convention:rule-9"):
                self.assertEqual(check(sample.replace("AC-2", good))[0], [])
            for bad in ("AC-7", "style", "convention:"):
                self.assertNotEqual(check(sample.replace("AC-2", bad))[0], [], bad)
            _, warns = check(sample, spec=None)
            self.assertTrue(any("without --spec" in w for w in warns))

        def test_required_fields_and_unknown_fields(self):
            errs, warns = check(
                sample.replace("  stage: task-review\n", "  colour: red\n")
            )
            self.assertTrue(any("'stage'" in e for e in errs))
            self.assertTrue(any("unknown field 'colour'" in w for w in warns))
            self.assertTrue(check(sample.replace("role: quality", "role: wizard"))[0])

        def test_approval_cannot_block(self):
            approve = sample.replace("verdict: request_changes", "verdict: approve")
            self.assertTrue(any("use request_changes" in e for e in check(approve)[0]))
            minor_only = approve.replace("severity: blocking", "severity: minor")
            self.assertEqual(check(minor_only)[0], [])

        def test_registrations(self):
            regs = [("lib.rs", "#[cfg(test)]"), ("lib.rs", "mod fix_tests;")]
            with tempfile.TemporaryDirectory() as d:
                git(d, "init", "-q")
                Path(d, "lib.rs").write_text("mod a;\n")
                git(d, "add", ".")
                git(d, "commit", "-q", "-m", "base")
                Path(d, "lib.rs").write_text("mod a;\n#[cfg(test)]\nmod fix_tests;\n")
                Path(d, "fix_tests.rs").write_text("#[test] fn t() {}\n")
                git(d, "add", ".")
                git(d, "commit", "-q", "-m", "ref")
                self.assertEqual(lost_registrations(Path(d), "HEAD", regs, True), [])
                # A replacement reference commit that only changes the test file.
                Path(d, "fix_tests.rs").write_text("#[test] fn t2() {}\n")
                git(d, "commit", "-qam", "ref2")
                Path(d, "lib.rs").write_text(
                    "mod a;\nmod b;\n#[cfg(test)]\nmod fix_tests;\n"
                )
                self.assertEqual(lost_registrations(Path(d), "HEAD", regs, True), [])
                Path(d, "lib.rs").write_text("mod a;\nmod b;\n")
                self.assertEqual(
                    len(lost_registrations(Path(d), "HEAD", regs, True)), 2
                )
                git(d, "commit", "-qam", "drop declaration")
                self.assertEqual(
                    len(lost_registrations(Path(d), "HEAD~1", regs, False)), 2
                )

        def test_test_author_outcome(self):
            ta = """outcome:
  role: test-author
  stage: reference-tests
  verdict: done
  summary: One regression test.
  paths: [crates/a/tests/fix.rs]
  registrations:
    - {file: crates/a/src/lib.rs, lines: ["mod fix;"]}
  base_failures:
    command: cargo test -p a --test fix
    change: bug
    tests:
      - {id: fix::rejects_symlink, how: assertion, detail: "left: Ok, right: Err"}
"""
            with tempfile.TemporaryDirectory() as d:
                Path(d, "crates/a/tests").mkdir(parents=True)
                Path(d, "crates/a/tests/fix.rs").write_text("")
                self.assertEqual(check(ta, repo=Path(d))[0], [])
                self.assertTrue(
                    check(ta.replace("tests/fix.rs", "tests/"), repo=Path(d))[0]
                )
            bug_compile = ta.replace("how: assertion", "how: missing-api")
            self.assertTrue(
                any("assertion or panic" in e for e in check(bug_compile)[0])
            )
            none = """outcome:
  role: test-author
  stage: reference-tests
  verdict: done
  summary: Documentation only.
  paths: []
  base_failures:
    change: none
    reason: Only docs/Explanation/Datastore.md changes; no behaviour to pin.
    evidence: [make validate-docs, the docs link check]
"""
            self.assertEqual(check(none)[0], [])
            self.assertTrue(
                check(
                    none.replace(
                        "    evidence: [make validate-docs, the docs link check]\n", ""
                    )
                )[0]
            )
            self.assertTrue(check(none.replace("  paths: []", "  paths: [a.rs]"))[0])
            feature = bug_compile.replace("change: bug", "change: feature")
            self.assertEqual(check(feature)[0], [])
            self.assertTrue(check(ta.replace("    tests:\n", "    cases:\n"))[0])
            bare = ta.replace(
                '- {file: crates/a/src/lib.rs, lines: ["mod fix;"]}',
                "- crates/a/src/lib.rs",
            )
            self.assertTrue(any("registration" in e for e in check(bare)[0]))

        def test_block_scalar(self):
            o = parse_yaml(
                "outcome:\n  summary: |\n    line one\n    line two\n  role: coder\n"
            )
            self.assertEqual(o["outcome"]["summary"], "line one\nline two")
            self.assertEqual(o["outcome"]["role"], "coder")

        def test_reference_paths(self):
            with tempfile.TemporaryDirectory() as d:
                git(d, "init", "-q")
                Path(d, "t.rs").write_text("a")
                Path(d, "u.rs").write_text("a")
                git(d, "add", ".")
                git(d, "commit", "-q", "-m", "ref")
                ref = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=d, capture_output=True, text=True
                ).stdout.strip()
                Path(d, "u.rs").write_text("b")
                git(d, "commit", "-qam", "other")
                self.assertEqual(
                    changed_reference_paths(Path(d), ref, ["t.rs"], False), []
                )
                Path(d, "t.rs").write_text("edited")
                self.assertEqual(
                    changed_reference_paths(Path(d), ref, ["t.rs"], True), ["t.rs"]
                )
                self.assertEqual(
                    changed_reference_paths(Path(d), ref, ["t.rs"], False), []
                )
                git(d, "commit", "-qam", "edit")
                self.assertEqual(
                    changed_reference_paths(Path(d), ref, ["t.rs"], False), ["t.rs"]
                )

        def test_conflict_markers(self):
            with tempfile.TemporaryDirectory() as d:
                git(d, "init", "-q")
                Path(d, "a.md").write_text("Title\n=======\n>>>>>>>>>> arrows\n")
                git(d, "add", ".")
                self.assertEqual(conflict_markers(Path(d)), [])
                Path(d, "b.rs").write_text("<<<<<<< HEAD\nx\n>>>>>>> topic\n")
                git(d, "add", ".")
                self.assertEqual(len(conflict_markers(Path(d))), 2)

        def test_judge_checks(self):
            every = [
                {"name": "a", "bucket": "pass"},
                {"name": "b", "bucket": "skipping"},
            ]
            self.assertEqual(judge_checks([], every, False), ([], []))
            pending = every + [{"name": "c", "bucket": "pending"}]
            self.assertTrue(judge_checks([], pending, False)[0])
            self.assertTrue(judge_checks(["a", "r"], every, False)[0])
            self.assertTrue(judge_checks(["b"], every, False)[0])
            # A required check skipped on a draft is provisional; after ready it must pass.
            problems, warns = judge_checks(["a", "b"], every, True)
            self.assertEqual(problems, [])
            self.assertTrue(any("'b'" in w for w in warns))
            self.assertTrue(judge_checks(["a", "b"], every, False)[0])
            self.assertEqual(judge_checks(["a"], pending, False)[0], [])
            self.assertTrue(judge_checks([], every[1:], False)[0])
            self.assertTrue(judge_checks([], every, True)[1])
            skipped = [{"name": "codeql", "bucket": "skipping"}]
            self.assertEqual(judge_checks([], skipped, True)[0], [])
            self.assertTrue(judge_checks([], skipped, True)[1])
            self.assertTrue(judge_checks([], skipped, False)[0])
            self.assertTrue(judge_checks([], [], True)[0])

        def test_judge_threads(self):
            bot = {"author": {"login": "copilot-pull-request-reviewer", "type": "Bot"}}
            me = {"author": {"login": "me", "type": "User"}}
            human = {"author": {"login": "reviewer", "type": "User"}}
            other = {"author": {"login": "passer-by", "type": "User"}}
            mine = {"me"}

            def judge(resolved, *comments):
                return judge_threads(
                    [{"isResolved": resolved, "comments": list(comments)}], mine
                )

            self.assertEqual(judge(True, bot), [])
            self.assertTrue(judge(False, bot, me))
            self.assertEqual(judge(False, human, me), [])
            self.assertTrue(judge(False, human, me, human))
            self.assertTrue(judge(False, human, other))
            self.assertTrue(judge(False, me))
            self.assertEqual(judge(False, me, human, me), [])

        def test_parser_edge_cases(self):
            text = "outcome:\n  role: coder\n# note\n  stage: task\n  evidence:\n    - |\n      a\n      b\n"
            start, block = find_outcome_block(text)
            o = strip_lines(parse_yaml(block, start))["outcome"]
            self.assertEqual(o["stage"], "task")
            self.assertEqual(o["evidence"], ["a\nb"])
            self.assertTrue(
                check(sample.replace("role: quality", "role: [quality]"))[0]
            )
            self.assertTrue(
                check(
                    sample.replace(
                        "  files: []", "  files: []\n  findings: false"
                    ).replace("  findings:\n    - severity", "  old:\n    - severity")
                )[0]
            )

        def test_quoted_escapes(self):
            o = parse_yaml(
                "outcome:\n"
                '  summary: "Expected \\",\\" delimiter."  # note\n'
                "  files: [\"a \\\"b\\\", c\", 'it''s']\n"
                "  registrations:\n"
                '    - {file: lib.rs, lines: ["#[path = \\"t.rs\\"]", "mod t;"]}\n'
            )["outcome"]
            self.assertEqual(o["summary"], 'Expected "," delimiter.')
            self.assertEqual(o["files"], ['a "b", c', "it's"])
            self.assertEqual(
                o["registrations"][0]["lines"], ['#[path = "t.rs"]', "mod t;"]
            )

        def test_apostrophes_in_plain_scalars(self):
            o = parse_yaml(
                "outcome:\n"
                "  summary: it's done  # note\n"
                "  tests:\n"
                "    - {id: t, how: missing-api, detail: API doesn't exist yet}\n"
                "  files: [the user's notes, 'quoted, ok']\n"
            )["outcome"]
            self.assertEqual(o["summary"], "it's done")
            self.assertEqual(o["tests"][0]["detail"], "API doesn't exist yet")
            self.assertEqual(o["files"], ["the user's notes", "quoted, ok"])

        def test_pass_cannot_carry_blocking(self):
            tester = sample.replace("role: quality", "role: tester").replace(
                "stage: task-review", "stage: integration-test"
            )
            passing = tester.replace("verdict: request_changes", "verdict: pass")
            self.assertTrue(any("use fail" in e for e in check(passing)[0]))
            failing = tester.replace("verdict: request_changes", "verdict: fail")
            self.assertEqual(check(failing)[0], [])

        def test_reference_paths_exist(self):
            with tempfile.TemporaryDirectory() as d:
                git(d, "init", "-q")
                Path(d, "t.rs").write_text("a")
                git(d, "add", ".")
                git(d, "commit", "-q", "-m", "ref")
                self.assertEqual(missing_reference_paths(Path(d), "HEAD", ["t.rs"]), [])
                self.assertEqual(
                    missing_reference_paths(
                        Path(d), "HEAD", ["x.rs", "./t.rs", "/t.rs"]
                    ),
                    ["x.rs", "./t.rs", "/t.rs"],
                )

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(T)
    return 0 if unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful() else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--rules", type=int, help="rule version to apply (required except self-test)"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("outcome")
    o.add_argument("file")
    o.add_argument("--spec")
    o.add_argument("--repo")
    r = sub.add_parser("reference")
    r.add_argument("--reference", required=True)
    r.add_argument("--paths", nargs="+", required=True)
    r.add_argument(
        "--registration",
        nargs=2,
        action="append",
        metavar=("FILE", "LINE"),
        help="a recorded test declaration line that must stay in FILE (repeatable)",
    )
    r.add_argument("--worktree", action="store_true")
    rd = sub.add_parser("ready")
    rd.add_argument("--pr")
    rd.add_argument("--repo")
    sub.add_parser("self-test")
    args = ap.parse_args(argv)
    if args.cmd == "self-test":
        return self_test()
    if args.rules not in RULE_VERSIONS:
        print(f"error: --rules must be one of {list(RULE_VERSIONS)}", file=sys.stderr)
        return 2
    try:
        return {"outcome": run_outcome, "reference": run_reference, "ready": run_ready}[
            args.cmd
        ](args)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
