"""Exercise the shared CI build step without building an OS image."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[3]
STEP = ROOT / ".pipelines/templates/stages/trident_images/tailor-run.yml"
FAKE_TAILOR = """#!/usr/bin/env python3
import json
from pathlib import Path
import sys
args = sys.argv[1:]
control = json.loads(Path("control.json").read_text())
slug = "vm_amd64_grub_base_azl3_" + control["format"]
if "matrix" in args:
    print(json.dumps([{"slug": slug, "axes": {"arch": "amd64", "distro": "azl3"}}]))
else:
    clones = int(args[args.index("--clones") + 1])
    directory = Path(args[args.index("--output-dir") + 1])
    outputs = [directory / (slug + ("_clone" + str(i) if clones > 1 else "") + control["suffix"])
               for i in range(clones)]
    if "--plan" in args:
        steps = [{"slug": "dependency", "output": str(directory / "dependency.iso")}]
        steps += [{"slug": slug + ("_clone" + str(i) if clones > 1 else ""),
                   "cloneIndex": i if clones > 1 else None, "output": str(path)}
                  for i, path in reversed(list(enumerate(outputs)))]
        if control.get("incomplete"):
            steps.pop()
        print(json.dumps({"steps": steps}))
    else:
        Path("built").touch()
        directory.mkdir(parents=True, exist_ok=True)
        for i, path in enumerate(outputs):
            path.write_text("clone " + str(i))
"""


class PipelineStepTests(unittest.TestCase):
    def run_step(
        self,
        directory,
        *,
        clones=1,
        output_format="qcow2",
        suffix=".qcow2",
        incomplete=False,
    ):
        source = Path(directory)
        (source / "tests/images/tailor").mkdir(parents=True)
        (source / "tests/images/tailor/tailor.yaml").write_text("schemaVersion: 1\n")
        subprocess.run(["git", "init", "-q"], cwd=source, check=True)
        subprocess.run(["git", "add", "."], cwd=source, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "fixture",
            ],
            cwd=source,
            check=True,
        )
        (source / "bin/RPMS").mkdir(parents=True)
        for name in (
            "trident.azl3.x86_64.rpm",
            "trident.azl4.x86_64.rpm",
            "trident.azl3.aarch64.rpm",
        ):
            (source / "bin/RPMS" / name).write_text(name)
        (source / "artifacts").mkdir()
        (source / "artifacts/id_rsa").write_text("test-only private fixture")
        (source / "artifacts/id_rsa.pub").write_text("test-only public fixture")
        tool = source / "bin/tailor"
        tool.write_text(FAKE_TAILOR)
        tool.chmod(0o755)
        (source / "control.json").write_text(
            json.dumps(dict(format=output_format, suffix=suffix, incomplete=incomplete))
        )
        env = dict(
            os.environ,
            OUTPUT_DIRECTORY=str(source / "out"),
            IMAGE_NAME="public-image",
            TAILOR_IMAGE="vm",
            TAILOR_SELECT="arch=amd64,variant=grub,scenario=base,distro=azl3",
            TAILOR_PATH="bin/tailor",
            CLONES=str(clones),
            MIC_BUILD_TYPE="release",
            STAGE_SSH_KEYS="true",
            STAGE_RCP_AGENT="false",
            PUBLISH_SIGNING_CERTIFICATE="false",
        )
        script = yaml.safe_load(STEP.read_text())["steps"][0]["bash"]
        return subprocess.run(
            ["bash", "-c", script], cwd=source, env=env, text=True, capture_output=True
        )

    def test_clones_use_the_plan_and_publish_matching_keys_and_rpms(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_step(directory, clones=2)
            self.assertEqual(result.returncode, 0, result.stderr)
            source = Path(directory)
            self.assertEqual(
                (source / "out/public-image_0.qcow2").read_text(), "clone 0"
            )
            self.assertEqual(
                (source / "out/public-image_1.qcow2").read_text(), "clone 1"
            )
            self.assertFalse((source / "out/dependency.iso").exists())
            self.assertEqual(
                sorted(
                    path.name for path in (source / "bin/RPMS/azl3/amd64").glob("*.rpm")
                ),
                ["trident.azl3.x86_64.rpm"],
            )
            self.assertEqual(
                (source / "out/key_public-image_private.pem").read_text(),
                "test-only private fixture",
            )
            self.assertEqual(
                (
                    source / "tests/images/tailor/trident-vm-testimage/files/id_rsa.pub"
                ).read_text(),
                "test-only public fixture",
            )

    def test_fixed_vhd_uses_the_planned_suffix_not_the_format_name(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_step(directory, output_format="vhd-fixed", suffix=".vhd")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (Path(directory) / "out/public-image.vhd").read_text(), "clone 0"
            )

    def test_incomplete_plan_fails_before_building(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_step(directory, clones=2, incomplete=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(directory) / "built").exists())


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


if __name__ == "__main__":
    unittest.main()
