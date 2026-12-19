"""`known-failures check`: enforce the strict known-failure policy.

An entry in tests/known-failures.yaml is allowed only when it links an open
microsoft/trident GitHub issue and carries proof (ADO build ID and date) that
the same case also fails in the real ADO pipelines. The entry must be removed
in the PR that fixes the issue.
"""

import json
import os
import re
import urllib.error
import urllib.request
from datetime import date
from typing import Any, Callable, Dict, List, Optional

from trident_test import schema
from trident_test.common import HarnessError, Paths, load_yaml

ISSUE_URL = re.compile(r"^https://github\.com/microsoft/trident/issues/(\d+)$")
BUILD_ID_IN_URL = re.compile(r"[?&]buildId=(\d+)(?:&|$)")
GITHUB_API = "https://api.github.com/repos/microsoft/trident/issues/{number}"
API_TIMEOUT_SECONDS = 30

# GitHub closing keywords, followed by an issue reference in this repository.
CLOSING_REF = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+"
    r"(?:#|microsoft/trident#|https://github\.com/microsoft/trident/issues/)(\d+)\b",
    re.IGNORECASE,
)

IssueFetcher = Callable[[int], Dict[str, Any]]


def github_issue(number: int) -> Dict[str, Any]:
    req = urllib.request.Request(
        GITHUB_API.format(number=number),
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "trident-test-known-failures",
        },
    )
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT_SECONDS) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        raise HarnessError(
            f"GitHub API error for issue #{number}: HTTP {e.code}"
        ) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HarnessError(f"GitHub API error for issue #{number}: {e}") from None


def _parse_date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def check(
    data: Any,
    today: date,
    pr_body: Optional[str] = None,
    fetch_issue: Optional[IssueFetcher] = github_issue,
) -> List[str]:
    """Returns policy violations; empty means the file is acceptable.

    `fetch_issue=None` skips the open-issue check (offline mode).
    """
    # YAML turns unquoted dates into date objects; the schema expects strings.
    normalized = json.loads(json.dumps(data, default=str))
    problems = schema.validate_named(normalized, "known-failures")
    if problems:
        return problems

    seen_ids, seen_cases = set(), {}
    issues: Dict[int, List[str]] = {}
    for entry in normalized["entries"]:
        kid = entry["id"]
        if kid in seen_ids:
            problems.append(f"{kid}: duplicate id")
        seen_ids.add(kid)
        for case in entry["cases"]:
            if case in seen_cases:
                problems.append(
                    f"{kid}: case {case!r} is also listed by {seen_cases[case]}"
                )
            seen_cases[case] = kid
        if "messageRegex" in entry:
            try:
                re.compile(entry["messageRegex"])
            except re.error as e:
                problems.append(f"{kid}: invalid messageRegex: {e}")
        for field, value in (("addedOn", entry["addedOn"]),) + tuple(
            ("adoProof.date", p["date"]) for p in entry["adoProof"]
        ):
            d = _parse_date(value)
            if d is None:
                problems.append(f"{kid}: {field} {value!r} is not a date")
            elif d > today:
                problems.append(f"{kid}: {field} {value} is in the future")
        for proof in entry["adoProof"]:
            m = BUILD_ID_IN_URL.search(proof["url"])
            if not m or int(m.group(1)) != proof["buildId"]:
                problems.append(
                    f"{kid}: adoProof url must contain buildId={proof['buildId']}"
                )
        number = int(ISSUE_URL.match(entry["issue"]).group(1))
        issues.setdefault(number, []).append(kid)

    if fetch_issue is not None:
        for number, kids in sorted(issues.items()):
            issue = fetch_issue(number)
            if not issue:
                problems.append(f"{', '.join(kids)}: issue #{number} does not exist")
            elif "pull_request" in issue:
                problems.append(
                    f"{', '.join(kids)}: #{number} is a pull request, not an issue"
                )
            elif issue.get("state") != "open":
                problems.append(
                    f"{', '.join(kids)}: issue #{number} is {issue.get('state')}; "
                    "remove the entry"
                )

    if pr_body:
        for number in sorted({int(n) for n in CLOSING_REF.findall(pr_body)}):
            if number in issues:
                problems.append(
                    f"the PR closes #{number} but {', '.join(issues[number])} still "
                    "lists it; remove the entry in this PR"
                )
    return problems


def run_check(
    paths: Paths, pr_body: Optional[str], offline: bool, today: Optional[date] = None
) -> List[str]:
    data = load_yaml(paths.known_failures)
    return check(
        data,
        today or date.today(),
        pr_body=pr_body,
        fetch_issue=None if offline else github_issue,
    )
