"""Guard RPM metadata paths that Tailor fingerprints without string interpolation."""

from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parent


class RpmMetadataTests(unittest.TestCase):
    def test_rpm_input_paths_do_not_use_ic_config_interpolation(self):
        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for child in value.values():
                    yield from strings(child)
            elif isinstance(value, list):
                for child in value:
                    yield from strings(child)

        inputs = []
        for path in ROOT.rglob("*.yaml"):
            for value in strings(yaml.safe_load(path.read_text())):
                if value.startswith(
                    ("../../../../bin/RPMS/", "../../../../artifacts/rpm-overrides/")
                ):
                    inputs.append(value)
                    with self.subTest(file=path.relative_to(ROOT), path=value):
                        self.assertNotIn("${", value)
        self.assertTrue(inputs)


if __name__ == "__main__":
    unittest.main()
