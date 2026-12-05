"""Exercise catalogue base selection without downloading an OS image."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[3]


class BaseSlotDownloadTests(unittest.TestCase):
    def scripts(self):
        paths = (
            "stages/build_image/build-image-template.yml",
            "stages/trident_images/trident-testimg-template.yml",
            "stages/trident_images/tailor-image-template.yml",
        )

        def find(node):
            if isinstance(node, dict):
                script = node.get("bash", "")
                if 'bases download "$slot"' in script:
                    yield script
                for value in node.values():
                    yield from find(value)
            elif isinstance(node, list):
                for value in node:
                    yield from find(value)

        found = []
        for relative in paths:
            path = ROOT / ".pipelines/templates" / relative
            if path.exists():
                found.extend(find(yaml.safe_load(path.read_text())))
        self.assertTrue(found, "No Tailor catalogue acquisition step was exercised")
        return found

    def run_download(self, script, slots):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            tool = source / "artifacts/tailor-tool/tailor"
            tool.parent.mkdir(parents=True)
            tool.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "if 'matrix' in sys.argv:\n"
                f"    print(json.dumps({[{'baseImage': slot} for slot in slots]!r}))\n"
                "else:\n"
                "    pathlib.Path('downloaded').write_text(sys.argv[-1])\n"
            )
            tool.chmod(0o755)
            env = dict(
                os.environ,
                SOURCE_DIRECTORY=str(source),
                ARCHITECTURE="amd64",
                TAILOR_IMAGE="vm",
                TAILOR_SELECT="arch=amd64,distro=azl4",
            )
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=source,
                env=env,
                text=True,
                capture_output=True,
            )
            output = source / "downloaded"
            return result, output.read_text() if output.exists() else None

    def test_cells_sharing_a_base_download_that_catalogue_slot(self):
        for script in self.scripts():
            with self.subTest(script=script):
                result, downloaded = self.run_download(script, ["azl4", "azl4"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(downloaded, "azl4")

    def test_empty_or_mixed_base_selection_fails_before_download(self):
        for script in self.scripts():
            for slots in ([], ["azl4", "azl4_arm64"]):
                with self.subTest(script=script, slots=slots):
                    result, downloaded = self.run_download(script, slots)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIsNone(downloaded)
