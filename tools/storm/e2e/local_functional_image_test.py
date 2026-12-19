import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


MOCK_TAILOR = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import yaml

args = sys.argv[1:]
manifest = Path(args[args.index("--manifest") + 1])
config = yaml.safe_load(manifest.read_text())
selection = args[args.index("-s") + 1]
distro = dict(item.split("=") for item in selection.split(","))["distro"]
base = next(item for item in config["baseImages"] if item["name"] == "azl4_minimal_os")
assert (manifest.parent / base["path"]).resolve() == Path.cwd() / "artifacts/azl4_minimal_os.vhdx"
assert (manifest.parent / "trident-functest/image.yaml").is_file()
assert (manifest.parent / "common/input").read_text() == "shared input"
Path("tailor-call.json").write_text(json.dumps({
    "toolchain": config["toolchains"]["entries"][0],
    "distro": distro,
}))
if os.environ.get("FAIL_TAILOR"):
    sys.exit(19)
Path(f"artifacts/trident-functest_amd64_{distro}_qcow2.qcow2").write_text("image")
"""


@unittest.skipUnless(shutil.which("make"), "requires GNU Make")
class LocalFunctionalImageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        source = Path(__file__).resolve().parents[3]
        shutil.copyfile(source / "Makefile", self.root / "Makefile")
        self.manifest = self.root / "tests/images/tailor/tailor.yaml"
        self.manifest.parent.mkdir(parents=True)
        shutil.copyfile(source / "tests/images/tailor/tailor.yaml", self.manifest)
        self.original = self.manifest.read_bytes()
        for name, content in [
            (
                "tests/images/tailor/trident-functest/image.yaml",
                "name: trident-functest",
            ),
            ("tests/images/tailor/common/input", "shared input"),
            ("bin/tailor", MOCK_TAILOR),
        ]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        (self.root / "bin/tailor").chmod(0o755)
        (self.root / "artifacts").mkdir()

    def build(self, distro, fail=False):
        output = (
            f"artifacts/trident-functest{'-azl4' if distro == 'azl4' else ''}.qcow2"
        )
        result = subprocess.run(
            ["make", "--no-print-directory", "-o", "bin/tailor", output],
            cwd=self.root,
            env={**os.environ, "FAIL_TAILOR": "1" if fail else ""},
            text=True,
            capture_output=True,
        )
        self.assertEqual(self.manifest.read_bytes(), self.original)
        self.assertEqual(
            list((self.root / "tests/images").glob(".functional-azl4.*")), []
        )
        return result, self.root / output

    def test_azl4_uses_local_ic_without_modifying_the_workspace(self):
        result, output = self.build("azl4")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        call = json.loads((self.root / "tailor-call.json").read_text())
        self.assertEqual(call["distro"], "azl4")
        self.assertEqual(call["toolchain"]["container"], "imagecustomizer")
        self.assertEqual(call["toolchain"]["tag"], "dev")
        self.assertEqual(call["toolchain"]["pull"], "never")
        self.assertEqual(output.read_text(), "image")

    def test_azl3_keeps_the_released_ic(self):
        result, output = self.build("azl3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        call = json.loads((self.root / "tailor-call.json").read_text())
        self.assertEqual(call["distro"], "azl3")
        self.assertEqual(
            call["toolchain"]["container"],
            "mcr.microsoft.com/azurelinux/imagecustomizer",
        )
        self.assertEqual(call["toolchain"]["tag"], "latest")
        self.assertEqual(call["toolchain"]["pull"], "missing")
        self.assertEqual(output.read_text(), "image")

    def test_failed_azl4_build_cleans_up_without_publishing(self):
        result, output = self.build("azl4", fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(output.exists())
