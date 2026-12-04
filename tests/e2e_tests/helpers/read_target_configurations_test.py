import unittest
import json
import subprocess
import sys
from pathlib import Path

import yaml

from read_target_configurations import execution_secure_boot, installer_iso_name


class InstallerRoutingTests(unittest.TestCase):
    def test_selects_installer_for_distro_and_role(self):
        for config, runtime, distro, expected in [
            ("base", "host", "azl3", "trident-installer"),
            ("split", "host", "azl3", "trident-split-installer"),
            ("base", "container", "azl3", "trident-container-installer"),
            ("base", "host", "azl4", "trident-azl4-installer"),
            ("split", "host", "azl4", "trident-split-installer-azl4"),
            ("base", "container", "azl4", "trident-container-azl4-installer"),
        ]:
            with self.subTest(config=config, runtime=runtime, distro=distro):
                self.assertEqual(installer_iso_name(config, runtime, distro), expected)

    def test_rejects_split_container_and_unknown_distro(self):
        for config, runtime, distro in [
            ("split", "container", "azl3"),
            ("split", "container", "azl4"),
            ("base", "host", "unknown"),
        ]:
            with self.subTest(config=config, runtime=runtime, distro=distro):
                with self.assertRaises(ValueError):
                    installer_iso_name(config, runtime, distro)

    def test_standard_routing_matches_native_producer_publications(self):
        repository = Path(__file__).resolve().parents[3]
        producer = repository / ".pipelines/templates/purpose-image-stages.yml"

        def installer_builds(value):
            if isinstance(value, dict):
                if Path(value.get("template", "")).name == "tailor-build-job.yml":
                    build = value["parameters"]["build"]
                    if (
                        build["tailorImage"] == "trident-installer"
                        and build.get("architecture", "amd64") == "amd64"
                    ):
                        yield build
                for child in value.values():
                    yield from installer_builds(child)
            elif isinstance(value, list):
                for child in value:
                    yield from installer_builds(child)

        actual = {
            (build["scenario"], build["runtimeEnv"], build["distro"]): build[
                "imageName"
            ]
            for build in installer_builds(yaml.safe_load(producer.read_text()))
        }
        expected = {
            (scenario, runtime, distro): installer_iso_name(scenario, runtime, distro)
            for scenario, runtime in [
                ("base", "host"),
                ("base", "container"),
                ("split", "host"),
            ]
            for distro in ["azl3", "azl4"]
        }
        self.assertEqual(actual, expected)

    def test_root_boot_exception_does_not_disable_native_base_or_split(self):
        for configuration in ["base", "split", "root-verity"]:
            self.assertTrue(execution_secure_boot(configuration, "azl3"))
        for configuration in ["base-azl4", "split-azl4"]:
            self.assertTrue(execution_secure_boot(configuration, "azl4"))
        self.assertFalse(execution_secure_boot("root-verity-azl4", "azl4"))

    def test_real_matrix_emission_preserves_mixed_boot_policy(self):
        repository = Path(__file__).resolve().parents[3]
        output = subprocess.check_output(
            [
                sys.executable,
                str(
                    repository / "tests/e2e_tests/helpers/read_target_configurations.py"
                ),
                "--configurations",
                str(repository / "tests/e2e_tests/target-configurations-azl4.yaml"),
                "--env",
                "virtualMachine",
                "--runtimeEnv",
                "host",
                "--purpose",
                "pullrequest",
                "--distro",
                "azl4",
                "--matrix-name",
                "test",
            ],
            text=True,
            stderr=subprocess.PIPE,
        )
        matrix = json.loads(output.split("]", 1)[1])
        expected = {
            entry["configuration"] if isinstance(entry, dict) else entry
            for entry in yaml.safe_load(
                (repository / "tests/e2e_tests/target-configurations.yaml").read_text()
            )["virtualMachine"]["host"]["pullrequest"]
        }
        self.assertEqual({row["configuration"] for row in matrix.values()}, expected)
        for name, row in matrix.items():
            self.assertEqual(row["distro"], "azl4")
            self.assertEqual(
                row["executionSecureBoot"],
                "false" if row["configuration"] == "root-verity" else "true",
            )

    def test_schedule_has_equal_distro_coverage_including_baremetal(self):
        from scenario_metadata import executions

        repository = Path(__file__).resolve().parents[3]
        records = list(
            executions(repository / "tests/e2e_tests/target-configurations.yaml")
        )
        by_distro = {
            distro: {
                (row.configuration, row.hardware, row.runtime, row.purpose)
                for row in records
                if row.distro == distro
            }
            for distro in ["azl3", "azl4"]
        }
        self.assertTrue(any(row[1] == "bm" for row in by_distro["azl4"]))
        self.assertEqual(by_distro["azl3"], by_distro["azl4"])
