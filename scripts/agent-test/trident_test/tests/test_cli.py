import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from trident_test import cli, regress, schema
from trident_test.common import (
    DEFAULT_REPO,
    EXIT_OK,
    EXIT_USAGE,
    load_json,
)
from trident_test.schema import SCHEMA_DIR
from trident_test.tests.helpers import RepoTestCase


def run_cli(argv, repo):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv, repo=repo)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


class CliTests(RepoTestCase):
    def test_plan_json_writes_plan_file(self):
        self.write({"crates/osutils/src/lib.rs": "// x\n"})
        code, out, _ = run_cli(["plan", "--json"], self.repo)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(out)["tier"], "T2")
        self.assertEqual(load_json(self.paths.out / "plan.json")["tier"], "T2")

    def test_plan_lowering_and_bad_args_exit_2(self):
        self.write({"crates/osutils/src/lib.rs": "// x\n"})
        self.assertEqual(
            run_cli(["plan", "--raise", "T1", "--reason", "x"], self.repo)[0],
            EXIT_USAGE,
        )
        self.assertEqual(run_cli(["plan", "--reason", "x"], self.repo)[0], EXIT_USAGE)
        self.assertEqual(run_cli(["plan", "--raise", "T9"], self.repo)[0], EXIT_USAGE)
        for argv in (["nope"], ["run", "t2"], ["e2e"], ["guard"], ["known-failures"]):
            self.assertEqual(run_cli(argv, self.repo)[0], EXIT_USAGE, argv)

    def test_check_map(self):
        code, out, _ = run_cli(["plan", "--check-map"], self.repo)
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("test-map: OK", out)

    def test_report_exit_code_pending(self):
        self.write({"crates/osutils/src/lib.rs": "// x\n"})
        self.commit("x")
        code, out, _ = run_cli(["report"], self.repo)
        self.assertEqual(code, 4)
        self.assertIn("| T0 | `trident-test run t0` | Pending | no result |", out)


class RegressTests(unittest.TestCase):
    def test_outcome(self):
        self.assertEqual(
            regress.outcome(101, "test result: FAILED. 0 passed; 1 failed;"), "failed"
        )
        self.assertEqual(
            regress.outcome(0, "test result: ok. 1 passed; 0 failed;"), "passed"
        )
        self.assertEqual(
            regress.outcome(0, "test result: ok. 0 passed; 0 failed;"), "not-found"
        )
        self.assertEqual(
            regress.outcome(101, "error[E0425]: cannot find"), "build-failed"
        )

    def test_verdict_needs_fail_then_pass(self):
        self.assertEqual(regress.verdict("failed", "passed"), "passed")
        self.assertEqual(regress.verdict("passed", "passed"), "failed")
        self.assertEqual(regress.verdict("not-found", "passed"), "error")
        self.assertEqual(regress.verdict("failed", "failed"), "failed")
        self.assertEqual(regress.verdict("build-failed", "passed"), "error")

    def test_cargo_error_without_failed_test_is_build_failure(self):
        self.assertEqual(
            regress.outcome(101, "test result: ok. 1 passed; 0 failed;"),
            "build-failed",
        )


class SchemaTests(unittest.TestCase):
    def test_every_schema_is_valid_json(self):
        names = sorted(p.name for p in SCHEMA_DIR.glob("*.schema.json"))
        self.assertEqual(
            names,
            [
                f"{n}.schema.json"
                for n in (
                    "plan",
                    "regression",
                    "report",
                    "results",
                    "test-map",
                )
            ],
        )

    def test_validator_reports_problems(self):
        s = {
            "type": "object",
            "required": ["a"],
            "additionalProperties": False,
            "properties": {
                "a": {"type": "integer", "minimum": 1},
                "b": {"anyOf": [{"type": "null"}, {"type": "string"}]},
            },
        }
        self.assertEqual(schema.validate({"a": 1, "b": None}, s), [])
        errors = schema.validate({"a": True, "b": 3, "c": 1}, s)
        self.assertEqual(len(errors), 3, errors)

    def test_checked_in_map_validates(self):
        from trident_test.common import load_yaml

        data = load_yaml(DEFAULT_REPO / "tests" / "test-map.yaml")
        self.assertEqual(schema.validate_named(data, "test-map"), [])


if __name__ == "__main__":
    unittest.main()
