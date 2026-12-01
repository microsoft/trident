import dataclasses
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import sys

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests/e2e_tests/helpers"))

from scenario_metadata import (
    eligibility,
    execution_secure_boot,
    executions,
    installer_iso_name,
    marker_instructions,
    read_selection,
    select_executions,
)


class ScenarioMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.schedule = self.root / "target-configurations.yaml"
        self.write(
            self.schedule,
            {
                "virtualMachine": {
                    "host": {"pullrequest": ["root-verity"], "daily": ["root-verity"]},
                    "container": {"pullrequest": ["root-verity"], "daily": []},
                },
                "bareMetal": {"host": {"daily": ["root-verity"]}},
            },
        )
        self.selection = (
            self.root / "trident_configurations/root-verity/test-selection.yaml"
        )

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(value, sort_keys=False))

    def test_omitted_metadata_supports_both_distros_without_adding_schedule_rows(self):
        self.write(self.selection, {"compatible": ["base"]})
        records = list(executions(self.schedule))
        self.assertEqual(len(records), 8)
        self.assertEqual({row.distro for row in records}, {"azl3", "azl4"})
        self.assertEqual(
            {row.name for row in records}, {"root-verity", "root-verity-azl4"}
        )
        self.assertEqual(
            select_executions(
                self.schedule, "virtualMachine", "container", "daily", "azl3"
            ),
            [],
        )

    def test_schedule_subsets_keep_rollout_separate_from_declared_support(self):
        self.write(self.selection, {"compatible": ["base"]})
        schedule = yaml.safe_load(self.schedule.read_text())
        for bucket in [
            schedule["virtualMachine"]["container"]["pullrequest"],
            schedule["bareMetal"]["host"]["daily"],
        ]:
            bucket[:] = [{"configuration": "root-verity", "distros": ["azl3"]}]
        self.write(self.schedule, schedule)
        records = list(executions(self.schedule))
        four = [row for row in records if row.distro == "azl4"]
        self.assertEqual(len(four), 2)
        self.assertEqual(
            {(row.hardware, row.runtime) for row in four}, {("vm", "host")}
        )
        self.assertEqual({row.configuration for row in four}, {"root-verity"})
        self.assertEqual({row.name for row in four}, {"root-verity-azl4"})
        with self.assertRaises(dataclasses.FrozenInstanceError):
            four[0].configuration = "other"

    def test_explicit_unsupported_selection_is_rejected(self):
        self.write(self.selection, {})
        schedule = yaml.safe_load(self.schedule.read_text())
        schedule["bareMetal"]["host"]["daily"] = [
            {"configuration": "root-verity", "distros": ["azl3"]}
        ]
        self.write(self.schedule, schedule)
        with self.assertRaises(ValueError):
            select_executions(self.schedule, "bareMetal", "host", "daily", "azl4")
        with self.assertRaises(ValueError):
            select_executions(
                self.schedule, "virtualMachine", "host", "unknown", "azl3"
            )

    def test_invalid_metadata_is_not_silently_ignored(self):
        for value in [
            None,
            [],
            "azl3",
            ["unknown"],
            ["azl3", "azl3"],
            ["azl3", 3],
            {},
            {"azl3": {}, "azl4": {"hardware": ["vm"]}},
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                eligibility({"distros": value}, self.selection)

    def test_execution_metadata_is_not_a_pytest_marker_instruction(self):
        selection = {
            "compatible": ["base", "root_verity"],
            "distros": ["azl3", "azl4"],
        }
        self.write(self.selection, selection)
        markers = marker_instructions(read_selection(self.selection))
        self.assertEqual(markers, {"compatible": ["base", "root_verity"]})

    def test_explicit_distro_list_does_not_implicitly_enable_azl3(self):
        self.write(self.selection, {"distros": ["azl4"]})
        records = list(executions(self.schedule))
        self.assertEqual(len(records), 4)
        self.assertEqual({row.distro for row in records}, {"azl4"})
        self.assertEqual({row.configuration for row in records}, {"root-verity"})

    def test_string_and_object_rows_share_defaults_and_deduplicate(self):
        self.write(self.selection, {})
        self.write(
            self.schedule,
            {
                "virtualMachine": {
                    "host": {
                        "pullrequest": [
                            "root-verity",
                            {"configuration": "root-verity"},
                        ]
                    }
                }
            },
        )
        self.assertEqual(
            [(row.configuration, row.distro) for row in executions(self.schedule)],
            [("root-verity", "azl3"), ("root-verity", "azl4")],
        )

    def test_schedule_subsets_cannot_expand_declared_support(self):
        self.write(self.selection, {"distros": ["azl3"]})
        self.write(
            self.schedule,
            {
                "virtualMachine": {
                    "host": {
                        "pullrequest": [
                            {"configuration": "root-verity", "distros": ["azl4"]},
                        ]
                    }
                }
            },
        )
        with self.assertRaisesRegex(ValueError, "not a subset") as error:
            list(executions(self.schedule))
        self.assertIn(str(self.schedule), str(error.exception))
        self.assertIn("virtualMachine/host/pullrequest[0]", str(error.exception))

    def test_malformed_schedule_entries_report_the_source_bucket(self):
        self.write(self.selection, {})
        for entry in [
            {},
            None,
            [],
            "",
            "../root-verity",
            {"distros": ["azl3"]},
            {"configuration": 3},
            {"configuration": "root-verity", "hardware": ["vm"]},
            {"configuration": "root-verity", "distros": []},
            {"configuration": "root-verity", "distros": ["unknown"]},
            {"configuration": "root-verity", "distros": ["azl3", "azl3"]},
            {"configuration": "root-verity", "distros": {"azl3": {}}},
        ]:
            self.write(
                self.schedule, {"virtualMachine": {"host": {"pullrequest": [entry]}}}
            )
            with self.subTest(entry=entry), self.assertRaises(ValueError) as error:
                list(executions(self.schedule))
            self.assertIn(str(self.schedule), str(error.exception))
            self.assertIn("virtualMachine/host/pullrequest[0]", str(error.exception))

    def test_both_cli_readers_share_default_subset_and_rejection_rules(self):
        source = Path(__file__).resolve().parents[3]
        repo = self.root / "repo"
        for relative in [
            "tests/e2e_tests/helpers/scenario_metadata.py",
            "tests/e2e_tests/helpers/read_target_configurations.py",
            "tools/storm/e2e/invert.py",
        ]:
            target = repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, target)
        generated = repo / "tools/storm/e2e/configurations/configurations.yaml"
        generated.parent.mkdir(parents=True, exist_ok=True)
        schedule = repo / "tests/e2e_tests/target-configurations.yaml"
        selection = (
            schedule.parent / "trident_configurations/root-verity/test-selection.yaml"
        )
        for support, entry, expected in [
            (None, "root-verity", ["azl3", "azl4"]),
            (None, {"configuration": "root-verity"}, ["azl3", "azl4"]),
            (None, {"configuration": "root-verity", "distros": ["azl3"]}, ["azl3"]),
            (["azl4"], "root-verity", ["azl4"]),
            (["azl3"], {"configuration": "root-verity", "distros": ["azl4"]}, None),
        ]:
            with self.subTest(support=support, entry=entry):
                self.write(selection, {} if support is None else {"distros": support})
                self.write(
                    schedule, {"virtualMachine": {"host": {"pullrequest": [entry]}}}
                )
                storm = subprocess.run(
                    [sys.executable, str(repo / "tools/storm/e2e/invert.py")],
                    capture_output=True,
                    text=True,
                )
                if expected is None:
                    self.assertNotEqual(storm.returncode, 0)
                    self.assertIn("not a subset", storm.stderr)
                else:
                    self.assertEqual(storm.returncode, 0, storm.stderr)
                    records = yaml.safe_load(generated.read_text())
                    self.assertEqual(
                        [row["distro"] for row in records.values()], expected
                    )
                    self.assertTrue(
                        all(
                            row["configuration"] == "root-verity"
                            for row in records.values()
                        )
                    )
                for distro in ["azl3", "azl4"]:
                    legacy = subprocess.run(
                        [
                            sys.executable,
                            str(
                                repo
                                / "tests/e2e_tests/helpers/read_target_configurations.py"
                            ),
                            "--configurations",
                            str(schedule),
                            "--env",
                            "virtualMachine",
                            "--runtimeEnv",
                            "host",
                            "--purpose",
                            "pullrequest",
                            "--distro",
                            distro,
                            "--matrix-name",
                            "test",
                        ],
                        capture_output=True,
                        text=True,
                    )
                    if expected is None:
                        self.assertNotEqual(legacy.returncode, 0)
                        self.assertIn("not a subset", legacy.stderr)
                    elif distro == "azl4" and distro not in expected:
                        self.assertNotEqual(legacy.returncode, 0)
                        self.assertIn("No eligible azl4", legacy.stderr)
                    else:
                        self.assertEqual(legacy.returncode, 0, legacy.stderr)
                        matrix = json.loads(legacy.stdout.split("]", 1)[1])
                        names = (
                            []
                            if distro not in expected
                            else [
                                (
                                    "root-verity"
                                    if distro == "azl3"
                                    else "root-verity-azl4"
                                )
                            ]
                        )
                        self.assertEqual(list(matrix), names)

    def test_installer_binding_preserves_split_and_rejects_split_container(self):
        self.assertEqual(
            installer_iso_name("split", "host", "azl3"), "trident-split-installer"
        )
        self.assertEqual(
            installer_iso_name("split", "host", "azl4"), "trident-split-installer-azl4"
        )
        self.assertEqual(
            installer_iso_name("root-verity", "container", "azl4"),
            "trident-container-azl4-installer",
        )
        with self.assertRaises(ValueError):
            installer_iso_name("split", "container", "azl4")

    def test_execution_boot_policy_does_not_weaken_native_base_or_split(self):
        for configuration in ["base", "split", "root-verity"]:
            self.assertTrue(execution_secure_boot(configuration, "azl3"))
        self.assertTrue(execution_secure_boot("base", "azl4"))
        self.assertTrue(execution_secure_boot("split", "azl4"))
        self.assertFalse(execution_secure_boot("root-verity", "azl4"))
