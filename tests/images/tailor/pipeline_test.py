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
if "build" in args and "-vv" not in args:
    raise SystemExit("pipeline builds must enable full IC debug with -vv")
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


class StreamingParameterTests(unittest.TestCase):
    def test_conditionals_do_not_redefine_shared_streaming_parameters(self):
        template = ROOT / ".pipelines/templates/direct-streaming-image-jobs.yml"
        calls = []

        def check_mapping(mapping, inherited=frozenset()):
            shared = {key for key in mapping if not key.startswith("${{")}
            overlap = inherited & shared
            self.assertFalse(
                overlap, f"Streaming conditional redefines shared parameters: {overlap}"
            )
            for key, value in mapping.items():
                if key.startswith("${{") and isinstance(value, dict):
                    check_mapping(value, inherited | shared)

        def check_calls(node):
            if isinstance(node, dict):
                if node.get("template") == "stages/trident_images/build-image.yml":
                    calls.append(node)
                    with self.subTest(parameters=node["parameters"]):
                        check_mapping(node["parameters"])
                for value in node.values():
                    check_calls(value)
            elif isinstance(node, list):
                for value in node:
                    check_calls(value)

        check_calls(yaml.safe_load(template.read_text()))
        self.assertTrue(calls)


if __name__ == "__main__":
    unittest.main()
