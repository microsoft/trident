import unittest
from pathlib import Path

import yaml

from read_target_configurations import installer_iso_name


class InstallerRoutingTests(unittest.TestCase):
    def test_selects_installer_for_distro_and_role(self):
        for config, runtime, distro, expected in [
            ("base", "host", "azl3", "trident-installer"),
            ("split", "host", "azl3", "trident-split-installer"),
            ("base", "container", "azl3", "trident-container-installer"),
            ("base-azl4", "host", "azl4", "trident-azl4-installer"),
            ("split-azl4", "host", "azl4", "trident-split-installer-azl4"),
            ("base-azl4", "container", "azl4", "trident-container-azl4-installer"),
        ]:
            with self.subTest(config=config, runtime=runtime, distro=distro):
                self.assertEqual(installer_iso_name(config, runtime, distro), expected)

    def test_rejects_split_container_and_unknown_distro(self):
        for config, runtime, distro in [
            ("split", "container", "azl3"),
            ("split-azl4", "container", "azl4"),
            ("base", "host", "unknown"),
        ]:
            with self.subTest(config=config, runtime=runtime, distro=distro):
                with self.assertRaises(ValueError):
                    installer_iso_name(config, runtime, distro)


    def test_standard_routing_matches_native_producer_publications(self):
        repository = Path(__file__).resolve().parents[3]
        producer = repository / ".pipelines/templates/stages/trident_images/tailor-installer-images.yml"
        parameters = yaml.safe_load(producer.read_text())["parameters"]
        images = next(p["default"] for p in parameters if p["name"] == "images")
        for image in images:
            with self.subTest(image=image):
                self.assertEqual(installer_iso_name("base", image["runtime"], image["distro"]), image["name"])
