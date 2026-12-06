import importlib.util
import json
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
import tempfile
import unittest
import subprocess
import sys
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location(
    "functional", Path(__file__).with_name("run-functional.py")
)
functional = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(functional)


class FunctionalTests(unittest.TestCase):
    @unittest.skipUnless(
        sys.platform.startswith("linux"), "installed Linux virsh contract"
    )
    def test_installed_virsh_snapshot_command_contract(self):
        for name, flags in (
            ("pool-dumpxml", ()),
            ("net-uuid", ()),
            ("dumpxml", ()),
            ("list", ("--all", "--name")),
            ("net-list", ("--all", "--name")),
            ("pool-list", ("--all", "--name")),
        ):
            with self.subTest(command=name):
                help_text = functional.command("virsh", "help", name, capture=True)
                self.assertIn(name, help_text)
                for flag in flags:
                    self.assertRegex(help_text, rf"{flag}\b")

    def test_storage_switch_requires_actual_guard_without_resource_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            run = functional.FunctionalRun(
                base,
                "owned",
                before={"domain": [], "network": [], "pool": []},
                storage_directory=base / "guest-storage",
            )
            run.vm_identity = Mock(return_value={"uuid": "same"})
            for target in functional.pool_targets(
                run.namespace, run.storage_directory
            ).values():
                directory = Path(target)
                directory.mkdir(parents=True)
                (directory / "storage-entry").touch()

            def command(*args, **kwargs):
                if "vol-list" in args:
                    raise subprocess.CalledProcessError(
                        1,
                        args,
                        output="command 'vol-list' doesn't support option --name",
                    )
                if "create-one" in args:
                    raise subprocess.CalledProcessError(
                        1,
                        args,
                        output="custom storage namespace is not unused or owned: owned-vm-0",
                    )
                if "pool-dumpxml" in args:
                    name = args[-1]
                    target = functional.pool_targets(
                        run.namespace, run.storage_directory
                    )[name]
                    return (
                        f"<pool type='dir'><name>{name}</name><uuid>same</uuid>"
                        f"<target><path>{target}</path></target></pool>"
                    )
                return "unchanged"

            with patch.object(
                functional, "inventory", return_value={"domain": ["owned-vm-0"]}
            ), patch.object(functional, "command", side_effect=command) as called:
                evidence = functional.reject_storage_switch(
                    run, {"network": "192.168.0.0/24"}
                )
            self.assertEqual(evidence["status"], "passed")
            self.assertEqual(evidence["before"], evidence["after"])
            self.assertTrue(
                all(
                    pool["entries"] == ["storage-entry"]
                    for pool in evidence["before"]["pools"].values()
                )
            )
            create = next(
                call for call in called.call_args_list if "create-one" in call.args
            )
            self.assertEqual(
                create.args[create.args.index("--storage-directory") + 1],
                base / "rejected-storage-switch",
            )
            self.assertTrue(create.kwargs["capture_errors"])
            self.assertFalse((base / "rejected-storage-switch").exists())

            def other_failure(*args, **kwargs):
                if "create-one" in args:
                    raise subprocess.CalledProcessError(1, args, output="other failure")
                return command(*args, **kwargs)

            with patch.object(functional, "inventory", return_value={}), patch.object(
                functional,
                "command",
                side_effect=other_failure,
            ), self.assertRaises(subprocess.CalledProcessError):
                functional.reject_storage_switch(run, {"network": "192.168.0.0/24"})

    def test_storage_switch_rejects_changed_or_unreadable_storage_entries(self):
        for failure in ("changed", "unreadable"):
            with self.subTest(
                failure=failure
            ), tempfile.TemporaryDirectory() as directory:
                reports = Path(directory)
                storage = reports / "guest-storage"
                run = functional.FunctionalRun(
                    reports,
                    "owned",
                    {"domain": [], "network": [], "pool": []},
                    storage_directory=storage,
                )
                run.vm_identity = Mock(return_value={"uuid": "same"})
                for target in functional.pool_targets("owned", storage).values():
                    path = Path(target)
                    path.mkdir(parents=True)
                    (path / "original").touch()

                def command(*args, **kwargs):
                    if "pool-dumpxml" in args:
                        name = args[-1]
                        target = functional.pool_targets("owned", storage)[name]
                        return (
                            f"<pool type='dir'><name>{name}</name><uuid>same</uuid>"
                            f"<target><path>{target}</path></target></pool>"
                        )
                    if "create-one" in args:
                        (storage / "owned" / "unexpected").touch()
                        raise subprocess.CalledProcessError(
                            1,
                            args,
                            output="custom storage namespace is not unused or owned: owned-vm-0",
                        )
                    return "same"

                with patch.object(
                    functional, "inventory", return_value={}
                ), patch.object(functional, "command", side_effect=command) as called:
                    if failure == "unreadable":
                        with patch.object(
                            Path, "iterdir", side_effect=PermissionError("denied")
                        ), self.assertRaises(PermissionError):
                            functional.reject_storage_switch(
                                run, {"network": "192.168.0.0/24"}
                            )
                        self.assertFalse(
                            any(
                                "create-one" in call.args
                                for call in called.call_args_list
                            )
                        )
                    else:
                        with self.assertRaisesRegex(
                            RuntimeError, "changed existing resources"
                        ):
                            functional.reject_storage_switch(
                                run, {"network": "192.168.0.0/24"}
                            )

    def test_custom_cleanup_and_recreation_probes_keep_storage_and_namespace(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            (reports / "summary.json").write_text(
                json.dumps({"cleanup": {"status": "passed"}})
            )
            with patch.object(functional.subprocess, "Popen") as start:
                start.return_value.wait.return_value = 42
                start.return_value.poll.return_value = 42
                functional.execute_probe(reports, "failure", Path("/data"), "owned")
                args = start.call_args.args[0]
                self.assertEqual(
                    args[-4:],
                    ["--storage-directory", str(Path("/data")), "--namespace", "owned"],
                )
            before = {"domain": [], "network": [], "pool": []}
            run = functional.FunctionalRun(
                reports, "owned", before, True, Path("/data")
            )
            with patch.object(
                functional, "inventory", return_value=before
            ), patch.object(functional, "command") as command, patch.object(
                Path, "exists", return_value=False
            ), patch.object(
                Path, "is_symlink", return_value=False
            ):
                run.cleanup()
            self.assertEqual(
                command.call_args.args[-2:], ("--storage-directory", Path("/data"))
            )

    def test_storage_requires_owned_canonical_data_directory(self):
        data = PurePosixPath("/mnt/storage/trident-functional-123-1")
        storage = data / "guest-storage"

        def directory_stat(path):
            return SimpleNamespace(st_uid=1000, st_dev=1 if str(path) == "/" else 2)

        with patch.dict(functional.os.environ, {"FUNCTIONAL_DATA_DIR": str(data)}):
            with patch.object(functional, "Path", PurePosixPath), patch.object(
                PurePosixPath, "resolve", lambda path, **_: path, create=True
            ), patch.object(
                PurePosixPath, "is_dir", return_value=True, create=True
            ), patch.object(
                PurePosixPath, "stat", directory_stat, create=True
            ), patch.object(
                functional.os, "geteuid", return_value=1000, create=True
            ):
                self.assertEqual(
                    functional.validate_storage_directory(storage, data / "reports"),
                    storage,
                )
                for change in ("file", "symlink", "root-device", "foreign-owner"):
                    with self.subTest(change=change):
                        metadata = SimpleNamespace(
                            st_uid=0 if change == "foreign-owner" else 1000,
                            st_dev=1,
                        )
                        with patch.object(
                            PurePosixPath, "is_dir", return_value=change != "file"
                        ), patch.object(
                            PurePosixPath,
                            "resolve",
                            return_value=(
                                storage / "foreign" if change == "symlink" else storage
                            ),
                        ), patch.object(
                            PurePosixPath, "stat", return_value=metadata
                        ), self.assertRaises(
                            RuntimeError
                        ):
                            functional.validate_storage_directory(
                                storage, data / "reports"
                            )
            with patch.object(functional, "Path", PurePosixPath), patch.object(
                PurePosixPath, "resolve", create=True
            ) as resolve, self.assertRaises(RuntimeError):
                functional.validate_storage_directory(
                    data / ".." / "foreign", data / "reports"
                )
            resolve.assert_not_called()

    def test_storage_change_rejects_reuse_before_resources_or_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            state_path = reports / "summary.json"
            state = {"candidate": "candidate", "storageDirectory": "/old"}
            original = json.dumps(state)
            state_path.write_text(original)
            with patch.object(functional.os, "chdir"), patch.object(
                functional, "validate_storage_directory", return_value=Path("/new")
            ), patch.object(
                functional, "command", return_value="candidate\n"
            ), patch.object(
                functional, "inventory"
            ) as inventory, patch.object(
                functional.FunctionalRun, "cleanup"
            ) as cleanup, patch.object(
                functional.sys,
                "argv",
                [
                    "functional",
                    "--reports",
                    str(reports),
                    "--phase",
                    "rerun",
                    "--storage-directory",
                    "/new",
                ],
            ), self.assertRaisesRegex(
                RuntimeError, "selection changed"
            ):
                functional.main()
            inventory.assert_not_called()
            cleanup.assert_not_called()
            self.assertEqual(state_path.read_text(), original)

    def test_custom_storage_pool_target_mismatch_prevents_deletion(self):
        before = {"domain": [], "network": [], "pool": []}
        run = functional.FunctionalRun(
            Path("/reports"),
            "owned",
            before=before,
            armed=True,
            storage_directory="/data",
        )
        with patch.object(
            functional, "inventory", return_value={**before, "pool": ["owned-pool"]}
        ), patch.object(
            functional,
            "command",
            return_value="<pool type='dir'><name>owned-pool</name><target>"
            "<path>/var/lib/libvirt/owned</path></target></pool>",
        ) as command, patch.object(
            Path, "write_text"
        ), self.assertRaises(
            RuntimeError
        ):
            run.cleanup()
        self.assertEqual(command.call_count, 1)

    def test_cleanup_defers_missing_custom_pool_activation_to_native_cleanup(self):
        before = {"domain": [], "network": [], "pool": []}
        current = {**before, "pool": ["owned-pool"]}
        for custom in (False, True):
            with self.subTest(
                custom=custom
            ), tempfile.TemporaryDirectory() as directory:
                reports = Path(directory)
                storage = reports / "guest-storage" if custom else None
                run = functional.FunctionalRun(reports, "owned", before, True, storage)
                target = functional.pool_targets(run.namespace, storage)["owned-pool"]

                def command(*args, **kwargs):
                    if "pool-dumpxml" in args:
                        return (
                            "<pool type='dir'><name>owned-pool</name>"
                            f"<target><path>{target}</path></target></pool>"
                        )
                    if custom and "pool-start" in args:
                        raise subprocess.CalledProcessError(1, args)
                    return ""

                with patch.object(
                    functional, "inventory", side_effect=[current, before]
                ), patch.object(
                    functional, "command", side_effect=command
                ) as called, patch.object(
                    Path, "exists", return_value=False
                ), patch.object(
                    Path, "is_symlink", return_value=False
                ):
                    self.assertEqual(run.cleanup()["status"], "passed")
                starts = [
                    call for call in called.call_args_list if "pool-start" in call.args
                ]
                self.assertEqual(len(starts), 0 if custom else 1)
                clean = next(
                    call for call in called.call_args_list if "clean" in call.args
                )
                if custom:
                    self.assertEqual(clean.args[-2:], ("--storage-directory", storage))
                else:
                    self.assertNotIn("--storage-directory", clean.args)

    def test_custom_cleanup_does_not_mask_native_directory_deletion_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            storage = reports / "guest-storage"
            (storage / "owned").mkdir(parents=True)
            before = {"domain": [], "network": [], "pool": []}
            run = functional.FunctionalRun(reports, "owned", before, True, storage)
            with patch.object(
                functional, "inventory", return_value=before
            ), patch.object(functional, "command") as command, self.assertRaisesRegex(
                RuntimeError, "Native custom cleanup left storage directory"
            ):
                run.cleanup()
            self.assertEqual(command.call_count, 1)
            self.assertIn("clean", command.call_args.args)
            self.assertNotIn("sudo", command.call_args.args)

    def test_probe_inherits_selected_storage_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            (reports / "summary.json").write_text(
                json.dumps({"cleanup": {"status": "passed"}})
            )
            with patch.object(functional.subprocess, "Popen") as start:
                start.return_value.wait.return_value = 42
                start.return_value.poll.return_value = 42
                functional.execute_probe(reports, "failure", Path("/data"))
                self.assertEqual(
                    start.call_args.args[0][-2:],
                    ["--storage-directory", str(Path("/data"))],
                )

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
