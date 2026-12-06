import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "image_utils", Path(__file__).resolve().parents[2] / "tests/images/builder/utils.py"
)
utils = importlib.util.module_from_spec(spec)
spec.loader.exec_module(utils)


class ImageBuildStorageTests(unittest.TestCase):
    def test_default_container_scratch_is_unchanged(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(utils.build_directory(Path("image.cosi")), "/tmp")

    def test_output_clones_have_distinct_host_backed_scratch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with (
                mock.patch.dict(
                    os.environ, {"TRIDENT_IMAGE_BUILD_DIRECTORY": str(root)}
                ),
                mock.patch.object(utils, "build_path", side_effect=lambda path: path),
            ):
                first = utils.build_directory(Path("image_0.cosi"))
                second = utils.build_directory(Path("image_1.cosi"))
            self.assertEqual(first, root / "image_0")
            self.assertEqual(second, root / "image_1")
            self.assertTrue(first.is_dir())
            self.assertTrue(second.is_dir())

    def test_relative_missing_and_file_roots_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file = root / "not-a-directory"
            file.write_text("fixture")
            for selected in ("relative", str(root / "absent"), str(file)):
                with (
                    self.subTest(selected=selected),
                    mock.patch.dict(
                        os.environ, {"TRIDENT_IMAGE_BUILD_DIRECTORY": selected}
                    ),
                ):
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        utils.build_directory(Path("image.cosi"))

    def test_dry_run_does_not_create_output_scratch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with (
                mock.patch.dict(
                    os.environ, {"TRIDENT_IMAGE_BUILD_DIRECTORY": str(root)}
                ),
                mock.patch.object(utils, "build_path", side_effect=lambda path: path),
            ):
                self.assertEqual(
                    utils.build_directory(Path("image.cosi"), create=False),
                    root / "image",
                )
                self.assertFalse((root / "image").exists())

    @unittest.skipUnless(os.name == "posix", "requires native POSIX symlinks")
    def test_symlink_root_and_output_scratch_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            with mock.patch.dict(
                os.environ, {"TRIDENT_IMAGE_BUILD_DIRECTORY": str(link)}
            ):
                with self.assertRaises(ValueError):
                    utils.build_directory(Path("image.cosi"))
            (root / "image").symlink_to(target, target_is_directory=True)
            with mock.patch.dict(
                os.environ, {"TRIDENT_IMAGE_BUILD_DIRECTORY": str(root)}
            ):
                with self.assertRaises(ValueError):
                    utils.build_directory(Path("image.cosi"))
            self.assertEqual(list(target.iterdir()), [])

    def test_customize_and_injection_preserve_default_build_directory_contract(self):
        spec = importlib.util.spec_from_file_location(
            "image_customize",
            Path(__file__).resolve().parents[2] / "tests/images/builder/customize.py",
        )
        customize = importlib.util.module_from_spec(spec)
        with mock.patch.dict("sys.modules", {"builder": SimpleNamespace(utils=utils)}):
            spec.loader.exec_module(customize)
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(utils, "build_path", return_value="/host/fixture"),
            mock.patch.object(customize.subprocess, "run") as run,
        ):
            customize.build_config(
                "mic",
                "fixture",
                Path("config.yaml"),
                Path("base.vhdx"),
                "cosi",
                Path("output.cosi"),
            )
            args = run.call_args.args[0]
            self.assertEqual(args[args.index("--build-dir") + 1], "/tmp")
            customize.inject_files(
                "mic",
                Path("inject.yaml"),
                Path("unsigned.cosi"),
                "cosi",
                Path("output.cosi"),
            )
            args = run.call_args.args[0]
            self.assertEqual(args[args.index("--build-dir") + 1], "/tmp")


if __name__ == "__main__":
    unittest.main()
