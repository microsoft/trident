import json
import unittest

from trident_test import report
from trident_test.common import (
    EXIT_OK,
    EXIT_PENDING,
    EXIT_TEST_FAILURE,
    UsageError,
    write_json,
)
from trident_test.tests.helpers import RepoTestCase


class ReportTests(RepoTestCase):
    def result(self, tier, status="passed", commit=None, dirty=False, partial=False):
        write_json(
            self.paths.results / f"{tier}.json",
            {
                "schemaVersion": 1,
                "kind": "local",
                "tier": tier,
                "commit": commit or self.git("rev-parse", "HEAD"),
                "dirty": dirty,
                "partial": partial,
                "startedAt": "2026-12-18T01:02:03Z",
                "durationSeconds": 5,
                "status": status,
                "checks": [
                    {
                        "name": "unit",
                        "command": "make test",
                        "status": status,
                        "summary": "3 passed, 0 failed, 0 ignored",
                        "log": f"logs/{tier}-unit.log",
                        "durationSeconds": 5,
                    }
                ],
            },
        )

    def change_api(self):
        self.write({"crates/trident_api/src/lib.rs": "// changed\n"})
        self.commit("api")

    def test_current_results_pass(self):
        self.change_api()
        self.result("t0")
        self.result("t1")
        rep = report.build_report(self.paths, {})
        self.assertEqual(
            [r["result"] for r in rep["rows"]], ["Passed", "Passed", "Not run"]
        )
        self.assertTrue(rep["complete"])
        self.assertEqual(report.exit_code(rep), EXIT_OK)
        md = report.render_markdown(rep)
        self.assertIn("## Validation", md)
        self.assertIn("Plan: T1 (rule `api`: crates/trident_api/src/lib.rs)", md)
        self.assertIn(
            "| T1 | `trident-test run t1` | Passed | 1/1 checks; unit: 3 passed", md
        )
        self.assertIn("| - | ACL, bare metal | Not run |", md)

    def test_missing_and_stale_results_are_pending(self):
        old = self.git("rev-parse", "HEAD")
        self.change_api()
        self.result("t0", commit=old)
        rep = report.build_report(self.paths, {})
        rows = {r["what"]: r for r in rep["rows"]}
        self.assertEqual(rows["trident-test run t0"]["result"], "Pending")
        self.assertIn("stale: ran on", rows["trident-test run t0"]["detail"])
        self.assertEqual(rows["trident-test run t1"]["detail"], "no result")
        self.assertFalse(rep["complete"])
        self.assertEqual(report.exit_code(rep), EXIT_PENDING)

    def test_dirty_partial_and_dirty_tree_are_stale(self):
        self.change_api()
        self.result("t0", dirty=True)
        self.result("t1", partial=True)
        rows = report.build_report(self.paths, {})["rows"]
        self.assertIn("dirty tree", rows[0]["detail"])
        self.assertIn("partial", rows[1]["detail"])

        self.result("t0")
        self.write({"crates/trident_api/src/lib.rs": "// edited again\n"})
        rep = report.build_report(self.paths, {})
        self.assertTrue(rep["dirty"])
        self.assertIn("uncommitted", rep["rows"][0]["detail"])

    def test_failure_wins_and_not_run_only_replaces_pending(self):
        self.change_api()
        self.result("t0", status="failed")
        rep = report.build_report(
            self.paths, {"t0": "no time", "t1": "needs a bigger VM"}
        )
        self.assertEqual(rep["rows"][0]["result"], "Failed")
        self.assertEqual(rep["rows"][1]["result"], "Not run")
        self.assertEqual(rep["rows"][1]["detail"], "needs a bigger VM")
        self.assertEqual(report.exit_code(rep), EXIT_TEST_FAILURE)

    def test_e2e_tier_reports_one_not_run_row(self):
        self.write({"crates/osutils/src/lib.rs": "// x\n"})
        self.commit("osutils")
        self.result("t0")
        self.result("t1")
        rep = report.build_report(self.paths, {})
        e2e = rep["rows"][2]
        self.assertEqual(
            (e2e["tier"], e2e["what"], e2e["result"]), ("T2", "E2E", "Not run")
        )
        self.assertEqual(
            e2e["detail"], "not run on agent runners; the internal pipelines cover it"
        )
        self.assertEqual(report.exit_code(rep), EXIT_OK)

    def test_unknown_not_run_step_is_usage_error(self):
        self.change_api()
        with self.assertRaises(UsageError):
            report.build_report(self.paths, {"smoke": "x"})
        with self.assertRaises(UsageError):
            report.parse_not_run(["t1"])

    def test_reuses_plan_with_raise_for_same_commit(self):
        from trident_test import plan

        self.change_api()
        raised = plan.make_plan(self.paths, raise_to="T2", raise_reason="needs a VM")
        write_json(self.paths.out / "plan.json", raised)
        rep = report.build_report(self.paths, {})
        self.assertEqual(rep["plan"]["tier"], "T2")
        self.assertIn(
            "Tier raised from T1 to T2: needs a VM.", report.render_markdown(rep)
        )

    def test_raise_survives_dirty_report_and_plan_json_is_not_rewritten(self):
        from trident_test import plan

        self.change_api()
        raised = plan.make_plan(self.paths, raise_to="T2", raise_reason="needs a VM")
        write_json(self.paths.out / "plan.json", raised)
        self.write({"docs/stray.md": "x"})
        self.assertEqual(report.build_report(self.paths, {})["plan"]["tier"], "T2")
        (self.repo / "docs/stray.md").unlink()
        self.assertEqual(report.build_report(self.paths, {})["plan"]["tier"], "T2")
        self.assertEqual(json.loads((self.paths.out / "plan.json").read_text()), raised)

    def test_narrow_plan_base_cannot_lower_report_tier(self):
        from trident_test import plan

        self.write({"crates/osutils/src/lib.rs": "// x\n"})
        self.commit("osutils")
        self.change_api()
        narrow = plan.make_plan(self.paths, base="HEAD")
        self.assertEqual(narrow["tier"], "none")
        write_json(self.paths.out / "plan.json", narrow)
        rep = report.build_report(self.paths, {})
        self.assertEqual(rep["plan"]["tier"], "T2")
        self.assertEqual(rep["base"], self.git("rev-parse", "origin/main"))
        self.assertIn(
            f"diffed against origin/main at {rep['base'][:12]}",
            report.render_markdown(rep),
        )

    def test_report_files_written(self):
        self.change_api()
        rep = report.build_report(self.paths, {})
        report.write_report(self.paths, rep)
        self.assertEqual(
            json.loads((self.paths.out / "report.json").read_text())["commit"],
            rep["commit"],
        )
        self.assertTrue(
            (self.paths.out / "report.md").read_text().startswith("## Validation")
        )

    def test_unsuccessful_regression_fails_exit_code(self):
        rep = {"rows": [{"result": "Passed"}], "regression": None}
        self.assertEqual(report.exit_code(rep), EXIT_OK)
        for status in ("failed", "error"):
            rep["regression"] = {"status": status}
            self.assertEqual(report.exit_code(rep), EXIT_TEST_FAILURE)

    def test_pipe_characters_are_escaped(self):
        self.assertEqual(report._cell("a|b\nc"), "a\\|b c")


if __name__ == "__main__":
    unittest.main()
