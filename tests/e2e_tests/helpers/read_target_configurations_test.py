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
        producer = (
            repository
            / ".pipelines/templates/stages/trident_images/tailor-installer-images.yml"
        )
        parameters = yaml.safe_load(producer.read_text())["parameters"]
        images = next(p["default"] for p in parameters if p["name"] == "images")
        for image in images:
            with self.subTest(image=image):
                self.assertEqual(
                    installer_iso_name("base", image["runtime"], image["distro"]),
                    image["name"],
                )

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
        self.assertEqual(
            {name: row["executionSecureBoot"] for name, row in matrix.items()},
            {
                "base-azl4": "true",
                "split-azl4": "true",
                "root-verity-azl4": "false",
            },
        )
