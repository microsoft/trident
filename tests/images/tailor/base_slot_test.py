"""Exercise the CI catalogue acquisition boundary without downloading a disk."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]


class BaseSlotDownloadTests(unittest.TestCase):
    def run_download(self, slots, arch="amd64", local_disk=""):
        template = (
            ROOT / ".pipelines/templates/stages/common_tasks/acquire-azl4-base.yml"
        )
        steps = yaml.safe_load(template.read_text())["steps"]
        script = next(
            step["bash"] for step in steps if "slot=$(" in step.get("bash", "")
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            tool = source / "artifacts/tailor-tool/tailor"
            tool.parent.mkdir(parents=True)
            tool.write_text(
                "#!/usr/bin/env python3\nimport json\n"
                + f"print(json.dumps({[{'baseImage': slot} for slot in slots]!r}))\n"
            )
            tool.chmod(0o755)
            helper = source / "tests/images/tailor/acquire_azl4.py"
            helper.parent.mkdir(parents=True)
            helper.write_text(
                "import json,pathlib,sys\npathlib.Path('acquired').write_text(json.dumps(sys.argv[1:]))\n"
            )
            env = dict(
                os.environ,
                ARCHITECTURE=arch,
                TAILOR_IMAGE="vm",
                TAILOR_SELECT=f"arch={arch},distro=azl4",
                AZL4_BASE_OCI_REFERENCE="public:pin",
                AZL4_BASE_AMD64_PATH=(
                    local_disk if arch == "amd64" else "wrong-arch.vhdx"
                ),
                AZL4_BASE_ARM64_PATH=(
                    local_disk if arch == "arm64" else "wrong-arch.vhdx"
                ),
            )
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=source,
                env=env,
                text=True,
                capture_output=True,
            )
            acquired = source / "acquired"
            return result, (
                json.loads(acquired.read_text()) if acquired.exists() else None
            )

    def test_shared_slots_use_public_source_for_each_architecture(self):
        for arch, slot in (
            ("amd64", "azl4_minimal_os"),
            ("arm64", "azl4_minimal_os_arm64"),
        ):
            result, args = self.run_download([slot, slot], arch)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                args, [f"artifacts/{slot}.vhdx", "--arch", arch, "--oci", "public:pin"]
            )

    def test_prestaged_disk_is_authoritative_and_architecture_specific(self):
        for arch, slot in (
            ("amd64", "azl4_minimal_os"),
            ("arm64", "azl4_minimal_os_arm64"),
        ):
            result, args = self.run_download([slot], arch, "source path/image.vhdx.xz")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                args[-4:],
                ["--disk", "source path/image.vhdx.xz", "--source-arch", arch],
            )
            self.assertNotIn("--oci", args)

    def test_empty_mixed_or_wrong_architecture_slots_fail_before_acquisition(self):
        for slots in (
            [],
            ["azl4_minimal_os", "azl4_minimal_os_arm64"],
            ["azl4_minimal_os_arm64"],
        ):
            result, acquired = self.run_download(slots)
            self.assertNotEqual(result.returncode, 0)
            self.assertIsNone(acquired)


if __name__ == "__main__":
    unittest.main()
