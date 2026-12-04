import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location(
    "functional", Path(__file__).with_name("run-functional.py")
)
functional = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(functional)


class FunctionalTests(unittest.TestCase):
    def test_namespace_rejects_prefix_siblings_before_creation(self):
        for kind in ("domain", "network", "pool"):
            inventory = {"domain": [], "network": [], "pool": []}
            inventory[kind] = ["owned-sibling-pool"]
            with self.subTest(kind=kind), self.assertRaises(RuntimeError):
                functional.check_resources("owned", inventory, initial=True)

    def test_cleanup_rejects_unexpected_selected_resource(self):
        with self.assertRaises(RuntimeError):
            functional.check_resources(
                "owned", {"domain": ["owned-vm-0", "owned-other-vm-0"]}
            )

    def test_prepare_rejects_inventory_changes_between_phases(self):
        before = {"domain": [], "network": ["default"], "pool": []}
        run = functional.FunctionalRun(Path("/reports"), "owned", before)
        with patch.object(
            functional, "inventory", return_value={**before, "domain": ["foreign"]}
        ), self.assertRaises(RuntimeError):
            run.prepare()
        self.assertFalse(run.armed)

    def test_network_avoids_routes_and_inactive_libvirt_networks(self):
        self.assertEqual(
            functional.select_network(
                [{"dst": "192.168.0.0/24"}, {"dst": "default"}],
                [
                    "<network><ip address='192.168.1.1' netmask='255.255.255.0'/></network>"
                ],
            ),
            "192.168.2.0/24",
        )

    def test_cleanup_preserves_foreign_inventory_without_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            before = {"domain": [], "network": ["default"], "pool": []}
            with patch.object(functional, "inventory", return_value=before):
                run = functional.FunctionalRun(Path(directory), "owned")
            run.armed = True
            after = {**before, "network": ["default", "foreign"]}
            with patch.object(
                functional, "inventory", return_value=after
            ), patch.object(functional, "command") as command:
                with self.assertRaises(RuntimeError):
                    run.cleanup()
                command.assert_not_called()

    def test_cleanup_rejects_wrong_pool_target_before_deletion(self):
        with tempfile.TemporaryDirectory() as directory:
            before = {"domain": [], "network": [], "pool": []}
            with patch.object(functional, "inventory", return_value=before):
                run = functional.FunctionalRun(Path(directory), "owned")
            run.armed = True
            after = {**before, "pool": ["owned-pool"]}
            with patch.object(
                functional, "inventory", return_value=after
            ), patch.object(
                functional,
                "command",
                return_value="<pool type='dir'><name>owned-pool</name><target><path>/foreign</path></target></pool>",
            ) as command:
                with self.assertRaises(RuntimeError):
                    run.cleanup()
                self.assertEqual(command.call_count, 1)

    def test_junit_rejects_empty_failed_and_all_skipped_results(self):
        for body in (
            "",
            "<testcase><failure/></testcase>",
            "<testcase><skipped/></testcase>",
            "<testcase/><testcase><skipped/></testcase>",
        ):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "results.xml"
                path.write_text(f"<testsuite>{body}</testsuite>")
                with self.assertRaises(RuntimeError):
                    functional.junit(path)

    def test_junit_requires_exact_generated_and_collected_cases(self):
        manifest = {"osutils": {"test_cases": {"rust_case": {}}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "results.xml"
            path.write_text("<testsuite><testcase classname='setup'/></testsuite>")
            with self.assertRaises(RuntimeError):
                functional.junit(path, manifest)
            path.write_text(
                "<testsuite><testcase classname='ft.json.osutils' name='rust_case'/>"
                "<testcase classname='test_setup' name='test_create_vm'/>"
                "</testsuite>"
            )
            collected = [
                ("ft.json.osutils", "rust_case"),
                ("test_setup", "test_create_vm"),
            ]
            self.assertEqual(functional.junit(path, manifest, collected)["rust"], 1)
            with self.assertRaises(RuntimeError):
                functional.junit(
                    path, manifest, collected + [("custom.test_helper", "test_custom")]
                )
            with self.assertRaises(RuntimeError):
                functional.junit(path, {"other_crate": manifest["osutils"]})

    def test_collection_preserves_generated_python_and_custom_identifiers(self):
        output = (
            "ft.json::osutils::functional_test::test_rust\n"
            "test_fixtures.py::test_fixture[one]\n"
            "custom/test_helper.py::test_custom\n"
            "\n3 tests collected\n"
        )
        self.assertEqual(
            functional.collected_cases(output),
            [
                ("ft.json.osutils.functional_test", "test_rust"),
                ("test_fixtures", "test_fixture[one]"),
                ("custom.test_helper", "test_custom"),
            ],
        )
        with self.assertRaises(RuntimeError):
            functional.collected_cases("no tests collected")

    def test_probe_timeout_terminates_and_reaps_child(self):
        with patch.object(functional.subprocess, "Popen") as start:
            child = start.return_value
            child.wait.side_effect = [subprocess.TimeoutExpired("probe", 120), 143]
            child.poll.return_value = None
            with self.assertRaises(subprocess.TimeoutExpired):
                functional.execute_probe(Path("/reports"), "failure")
            child.terminate.assert_called_once()
            self.assertEqual(child.wait.call_count, 2)
            self.assertIsNone(functional.ACTIVE_PROBE)

    def test_probe_stop_is_sent_only_once_during_cleanup(self):
        process = Mock()
        process.poll.return_value = None
        functional.PROBE_STOP_REQUESTED = False
        try:
            functional.request_probe_stop(process)
            functional.request_probe_stop(process)
            process.terminate.assert_called_once()
        finally:
            functional.PROBE_STOP_REQUESTED = False

    def test_phase_state_retains_namespace_and_initiating_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            before = {"domain": [], "network": ["default"], "pool": []}

            def first(run, result):
                run.armed = True
                functional.save_state(run, result)
                result["firstVM"] = {"name": run.namespace + "-vm-0", "uuid": "same-vm"}

            with patch.object(functional.os, "chdir"), patch.object(
                functional.signal, "signal"
            ), patch.object(
                functional, "command", return_value="candidate\n"
            ), patch.object(
                functional, "inventory", return_value=before
            ), patch.object(
                functional, "telemetry"
            ), patch.object(
                functional.FunctionalRun, "prepare"
            ), patch.object(
                functional, "network_plan", return_value={"selected": "192.168.0.0/24"}
            ), patch.object(
                functional, "build_image"
            ), patch.object(
                functional, "first_pass", side_effect=first
            ), patch.object(
                functional,
                "combined_coverage",
                side_effect=subprocess.CalledProcessError(23, "coverage"),
            ), patch.object(
                functional.FunctionalRun, "cleanup", return_value={"status": "passed"}
            ) as cleanup:
                namespaces = []
                for phase, expected in (
                    ("prepare", 0),
                    ("image", 0),
                    ("first", 0),
                    ("coverage", 23),
                    ("cleanup", 0),
                ):
                    with patch.object(
                        functional.sys,
                        "argv",
                        ["functional", "--reports", str(reports), "--phase", phase],
                    ):
                        self.assertEqual(functional.main(), expected)
                    state = json.loads((reports / "summary.json").read_text())
                    namespaces.append(state["namespace"])
                    if phase == "first":
                        self.assertTrue(state["armed"])
                        self.assertEqual(state["firstVM"]["uuid"], "same-vm")
                self.assertEqual(len(set(namespaces)), 1)
                self.assertEqual(state["before"], before)
                self.assertEqual(state["exitCode"], 23)
                self.assertEqual(state["status"], "failed")
                self.assertEqual(state["cleanup"]["status"], "passed")
                cleanup.assert_called_once()


if __name__ == "__main__":
    unittest.main()
