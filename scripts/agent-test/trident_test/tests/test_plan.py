import unittest

from trident_test import plan
from trident_test.common import DEFAULT_REPO, HarnessError, Paths, UsageError, load_yaml
from trident_test.tests.helpers import RepoTestCase


class PlanTests(RepoTestCase):
    def plan(self, **kw):
        return plan.make_plan(self.paths, **kw)

    def test_no_changes_is_tier_none(self):
        p = self.plan()
        self.assertEqual(p["tier"], "none")
        self.assertEqual(p["steps"], [])
        self.assertEqual(p["notRunnable"], [])

    def test_docs_only_is_none(self):
        self.write({"docs/b.md": "x", "README.md": "changed\n"})
        p = self.plan()
        self.assertEqual(p["tier"], "none", p["reasons"])
        self.assertEqual(p["steps"], [])

    def test_osutils_is_t2_with_functional_step(self):
        self.write({"crates/osutils/src/lib.rs": "// changed\n"})
        p = self.plan()
        self.assertEqual(p["tier"], "T2")
        self.assertEqual([s["id"] for s in p["steps"]], ["t0", "t1", "functional"])
        self.assertTrue(p["dirty"])
        self.assertEqual(p["notRunnable"][0]["what"], "ACL, bare metal")

    def test_unmapped_defaults_to_t3_and_is_listed(self):
        self.write({"tools/new-thing/x.go": "package x\n"})
        p = self.plan()
        self.assertEqual(p["tier"], "T3")
        self.assertEqual(p["unmapped"], ["tools/new-thing/x.go"])
        self.assertEqual(
            [s["id"] for s in p["steps"]], ["t0", "t1", "functional", "smoke"]
        )

    def test_highest_tier_wins_and_selections_union(self):
        self.write(
            {
                "crates/trident_api/src/lib.rs": "// x\n",
                "crates/trident/src/raid.rs": "// x\n",
                "tools/rollback/x.go": "package y\n",
            }
        )
        p = self.plan()
        self.assertEqual(p["tier"], "T5")
        ids = [s["id"] for s in p["steps"]]
        self.assertIn("scenario:raid-mirrored_vm-host", ids)
        self.assertIn("lane:rollback", ids)
        self.assertNotIn("ring:ci", ids)
        self.assertEqual(p["notes"], ["raid note"])

    def test_ring_ci_rule_selects_whole_ring(self):
        self.write({"tools/storm/configs/base.yaml": "a: 2\n"})
        p = self.plan()
        self.assertEqual(p["tier"], "T4")
        self.assertIn("ring:ci", [s["id"] for s in p["steps"]])

    def test_committed_change_and_rename_map_both_paths(self):
        self.git("mv", "crates/osutils/src/lib.rs", "docs/moved.rs")
        head = self.commit("move")
        p = self.plan()
        self.assertEqual(p["commit"], head)
        self.assertFalse(p["dirty"])
        self.assertEqual(p["tier"], "T2")
        self.assertEqual(
            sorted(r["path"] for r in p["reasons"]),
            ["crates/osutils/src/lib.rs", "docs/moved.rs"],
        )

    def test_head_option_plans_a_commit(self):
        self.write({"crates/trident_api/src/lib.rs": "// x\n"})
        first = self.commit("api")
        self.write({"crates/osutils/src/lib.rs": "// y\n"})
        self.commit("osutils")
        p = self.plan(base=f"{first}^", head=first)
        self.assertEqual(p["commit"], first)
        self.assertEqual(p["tier"], "T1")

    def test_raise_is_recorded(self):
        self.write({"crates/trident_api/src/lib.rs": "// x\n"})
        p = self.plan(raise_to="T3", raise_reason="touches install path")
        self.assertEqual(p["tier"], "T3")
        self.assertEqual(p["computedTier"], "T1")
        self.assertEqual(
            p["raised"], {"from": "T1", "to": "T3", "reason": "touches install path"}
        )

    def test_cannot_lower_or_raise_without_reason(self):
        self.write({"crates/osutils/src/lib.rs": "// x\n"})
        with self.assertRaises(UsageError):
            self.plan(raise_to="T1", raise_reason="too slow")
        with self.assertRaises(UsageError):
            self.plan(raise_to="T4")

    def test_missing_base_is_harness_error(self):
        with self.assertRaises(HarnessError):
            self.plan(base="origin/does-not-exist")

    def test_plan_validates_against_schema(self):
        from trident_test import schema

        self.write({"tools/storm/configs/base.yaml": "a: 2\n", "x/new": "1"})
        self.assertEqual(schema.validate_named(self.plan(), "plan"), [])

    def test_batches_yaml_resolves_selections(self):
        self.write(
            {
                "scripts/agent-test/batches.yaml": (
                    "schemaVersion: 1\n"
                    "batches:\n"
                    "  - {name: smoke, kind: storm, ring: ci, scenarios: [base_vm-host]}\n"
                    "  - {name: H-R, kind: storm, ring: ci, scenarios: [raid-mirrored_vm-host]}\n"
                    "  - {name: VM, kind: vm, scenarios: []}\n"
                    "lanes: {rollback: VM}\n"
                ),
                "crates/trident/src/raid.rs": "// x\n",
                "tools/rollback/x.go": "package z\n",
            }
        )
        ids = [s["id"] for s in self.plan()["steps"]]
        self.assertEqual(
            ids, ["t0", "t1", "functional", "smoke", "batch:H-R", "batch:VM"]
        )


class CheckMapTests(RepoTestCase):
    def test_fixture_map_is_clean(self):
        self.assertEqual(plan.check_map(self.paths), [])

    def test_reports_dead_glob_and_unmapped_directory(self):
        self.write(
            {
                "tests/test-map.yaml": (
                    "schemaVersion: 1\ndefault: {tier: T3}\nrules:\n"
                    "  - {id: a, paths: ['nothing/**'], tier: T1}\n"
                )
            }
        )
        problems = plan.check_map(self.paths)
        self.assertIn("rule 'a': glob 'nothing/**' matches no tracked file", problems)
        self.assertIn("top-level directory 'crates' has no rule", problems)

    def test_invalid_map_is_usage_error(self):
        self.write(
            {
                "tests/test-map.yaml": (
                    "schemaVersion: 1\ndefault: {tier: T3}\nrules:\n"
                    "  - {id: a, paths: ['docs/**'], tier: T9}\n"
                    "  - {id: a, paths: ['docs/**'], tier: T1}\n"
                )
            }
        )
        with self.assertRaises(UsageError) as ctx:
            plan.check_map(self.paths)
        self.assertIn("T9", str(ctx.exception))
        self.assertIn("duplicate rule id 'a'", str(ctx.exception))


class RealMapTests(unittest.TestCase):
    """Fixture diffs against the checked-in tests/test-map.yaml."""

    @classmethod
    def setUpClass(cls):
        cls.map = plan.load_test_map(Paths(DEFAULT_REPO).test_map)

    def tier(self, *paths):
        return plan.classify(self.map, paths)["tier"]

    def test_expected_tiers(self):
        cases = {
            ("docs/Reference/Host-Configuration.md",): "none",
            ("README.md", "docs/x.md"): "none",
            (".pipelines/trident-pr.yml",): "T0",
            ("crates/trident_api/src/config/mod.rs",): "T1",
            ("crates/trident_api/Cargo.toml",): "T1",
            ("Cargo.lock",): "T3",
            ("scripts/agent-test/trident_test/plan.py",): "T1",
            ("crates/osutils/src/mount.rs",): "T2",
            ("crates/trident/src/engine/ab_update.rs",): "T3",
            ("tools/new-thing/x.go",): "T3",
            ("crates/trident/src/subsystems/storage/raid.rs",): "T4",
            ("crates/trident/src/engine/rollback.rs",): "T5",
            ("docs/x.md", "crates/osutils/src/mount.rs"): "T2",
        }
        for paths, want in cases.items():
            with self.subTest(paths=paths):
                self.assertEqual(self.tier(*paths), want)

    def test_unmapped_is_reported(self):
        result = plan.classify(self.map, ["brand-new/file.txt"])
        self.assertEqual(result["unmapped"], ["brand-new/file.txt"])

    def test_tiers_yaml_is_loadable(self):
        data = load_yaml(Paths(DEFAULT_REPO).tiers)
        self.assertEqual(sorted(data["tiers"]), ["t0", "t1"])


if __name__ == "__main__":
    unittest.main()
