import dataclasses
from pathlib import Path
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

    def test_omitted_metadata_preserves_exact_azl3_schedule(self):
        self.write(self.selection, {"compatible": ["base"]})
        records = list(executions(self.schedule))
        self.assertEqual(len(records), 4)
        self.assertEqual({row.distro for row in records}, {"azl3"})
        self.assertEqual({row.name for row in records}, {"root-verity"})
        self.assertEqual(
            select_executions(
                self.schedule, "virtualMachine", "container", "daily", "azl3"
            ),
            [],
        )

    def test_distro_restrictions_narrow_without_enabling_unscheduled_cases(self):
        self.write(
            self.selection,
            {
                "compatible": ["base"],
                "distros": {
                    "azl3": {},
                    "azl4": {"hardware": ["vm"], "runtimes": ["host"]},
                },
            },
        )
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
        self.write(
            self.selection, {"distros": {"azl3": {}, "azl4": {"hardware": ["vm"]}}}
        )
        with self.assertRaises(ValueError):
            select_executions(self.schedule, "bareMetal", "host", "daily", "azl4")
        with self.assertRaises(ValueError):
            select_executions(
                self.schedule, "virtualMachine", "host", "unknown", "azl3"
            )

    def test_invalid_metadata_is_not_silently_ignored(self):
        for value in [
            {},
            {"other": {}},
            {"azl4": []},
            {"azl4": {"hardware": []}},
            {"azl4": {"hardware": ["vm", "vm"]}},
            {"azl4": {"hardware": ["azure"]}},
            {"azl4": {"runtimes": ["other"]}},
            {"azl4": {"schedule": "daily"}},
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                eligibility({"distros": value}, self.selection)

    def test_execution_metadata_is_not_a_pytest_marker_instruction(self):
        selection = {
            "compatible": ["base", "root_verity"],
            "distros": {"azl3": {}, "azl4": {}},
        }
        self.write(self.selection, selection)
        markers = marker_instructions(read_selection(self.selection))
        self.assertEqual(markers, {"compatible": ["base", "root_verity"]})

    def test_explicit_distro_mapping_does_not_implicitly_enable_azl3(self):
        self.write(self.selection, {"distros": {"azl4": {"hardware": ["vm"]}}})
        records = list(executions(self.schedule))
        self.assertEqual(len(records), 3)
        self.assertEqual({row.distro for row in records}, {"azl4"})
        self.assertEqual({row.configuration for row in records}, {"root-verity"})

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
