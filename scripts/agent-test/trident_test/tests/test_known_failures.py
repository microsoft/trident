import copy
import unittest
from datetime import date

from trident_test import known_failures
from trident_test.common import DEFAULT_REPO, Paths, load_yaml

TODAY = date(2026, 12, 18)

ENTRY = {
    "id": "KF-container-variant-id",
    "issue": "https://github.com/microsoft/trident/issues/1069",
    "cases": ["base_vm-container/ab-update-1-ab-update"],
    "messageRegex": "VARIANT_ID",
    "blocksDownstream": True,
    "adoProof": [
        {
            "url": "https://dev.azure.com/mariner-org/ECF/_build/results?buildId=1300001",
            "buildId": 1300001,
            "pipeline": "ci",
            "date": date(2026, 12, 16),
            "observed": "same case failed with the same VARIANT_ID error",
        }
    ],
    "addedOn": "2026-12-18",
}


def doc(*entries):
    return {"schemaVersion": 1, "entries": list(entries)}


def fetch(state="open", **extra):
    return lambda number: {"number": number, "state": state, **extra}


class KnownFailuresTests(unittest.TestCase):
    def check(self, data, **kw):
        kw.setdefault("fetch_issue", fetch())
        return known_failures.check(data, TODAY, **kw)

    def entry(self, **changes):
        e = copy.deepcopy(ENTRY)
        e.update(changes)
        return e

    def test_checked_in_file_is_valid(self):
        data = load_yaml(Paths(DEFAULT_REPO).known_failures)
        self.assertEqual(known_failures.check(data, date.today(), fetch_issue=None), [])

    def test_valid_entry_with_open_issue(self):
        self.assertEqual(self.check(doc(self.entry())), [])

    def test_closed_missing_or_pr_issue_fails(self):
        self.assertIn(
            "is closed", self.check(doc(self.entry()), fetch_issue=fetch("closed"))[0]
        )
        self.assertIn(
            "does not exist", self.check(doc(self.entry()), fetch_issue=lambda n: {})[0]
        )
        self.assertIn(
            "pull request",
            self.check(doc(self.entry()), fetch_issue=fetch(pull_request={}))[0],
        )

    def test_offline_skips_issue_state(self):
        self.assertEqual(self.check(doc(self.entry()), fetch_issue=None), [])

    def test_issue_must_be_in_trident(self):
        problems = self.check(
            doc(self.entry(issue="https://github.com/other/repo/issues/1"))
        )
        self.assertTrue(any("issue" in p for p in problems), problems)

    def test_ado_proof_required_and_well_formed(self):
        self.assertTrue(self.check(doc(self.entry(adoProof=[]))))
        no_proof = self.entry()
        del no_proof["adoProof"]
        self.assertTrue(self.check(doc(no_proof)))
        wrong_org = self.entry()
        wrong_org["adoProof"][0][
            "url"
        ] = "https://dev.azure.com/other/ECF/_build/results?buildId=1"
        self.assertTrue(self.check(doc(wrong_org)))
        mismatch = self.entry()
        mismatch["adoProof"][0]["buildId"] = 42
        self.assertIn("buildId=42", self.check(doc(mismatch))[0])

    def test_future_or_invalid_dates_fail(self):
        future = self.entry(addedOn="2027-01-01")
        self.assertIn("in the future", self.check(doc(future))[0])
        bad = self.entry(addedOn="2026-02-30")
        self.assertIn("not a date", self.check(doc(bad))[0])

    def test_duplicates_and_bad_regex(self):
        dup = self.entry()
        problems = self.check(doc(self.entry(), dup))
        self.assertTrue(any("duplicate id" in p for p in problems))
        self.assertTrue(
            any("also listed by KF-container-variant-id" in p for p in problems)
        )
        self.assertIn(
            "invalid messageRegex", self.check(doc(self.entry(messageRegex="(")))[0]
        )

    def test_pr_closing_listed_issue_must_remove_entry(self):
        for body in (
            "Fixes #1069",
            "this resolves: microsoft/trident#1069",
            "Closes https://github.com/microsoft/trident/issues/1069.",
        ):
            with self.subTest(body=body):
                problems = self.check(doc(self.entry()), pr_body=body)
                self.assertIn("closes #1069", problems[0])
        self.assertEqual(self.check(doc(self.entry()), pr_body="Relates to #1069"), [])
        self.assertEqual(self.check(doc(), pr_body="Fixes #1069"), [])


if __name__ == "__main__":
    unittest.main()
