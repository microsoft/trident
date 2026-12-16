import io
import json
import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import arm64_build


class Arm64BuildTests(unittest.TestCase):
    def test_elf_gate_accepts_only_aarch64(self):
        header = bytearray(20)
        header[:5] = b"\x7fELF\x02"
        header[18:20] = b"\xb7\x00"
        self.assertTrue(arm64_build.elf_is_aarch64(bytes(header)))
        header[18:20] = b"\x3e\x00"
        self.assertFalse(arm64_build.elf_is_aarch64(bytes(header)))

    def test_mic_identity_accepts_both_docker_stores_but_stays_strict(self):
        manifest = arm64_build.MIC.split("@", 1)[1]
        good = {"Architecture": "arm64", "RepoDigests": [arm64_build.MIC]}
        self.assertTrue(arm64_build.mic_identity_ok({**good, "Id": arm64_build.MIC_ID}))
        self.assertTrue(arm64_build.mic_identity_ok({**good, "Id": manifest}))
        self.assertFalse(arm64_build.mic_identity_ok({**good, "Id": "sha256:" + "0" * 64}))
        self.assertFalse(arm64_build.mic_identity_ok({**good, "Id": manifest, "Architecture": "amd64"}))
        self.assertFalse(arm64_build.mic_identity_ok({**good, "Id": manifest, "RepoDigests": []}))

    def test_config_binding_resolves_repo_relative_recipe_inputs(self):
        specs = {spec[0]: spec for spec in arm64_build.IMAGES}
        checkout, vm = Path("/work/candidate"), Path("/work/vm-config")
        root, path = arm64_build.config_binding(checkout, vm, specs["trident-direct-streaming-installer-arm64"])
        self.assertEqual(root, checkout)
        self.assertEqual(path, "tests/images/trident-installer/base/baseimg-direct-streaming.yaml")
        # The recipe's ../../../../bin/rcp-agent must stay inside the mounted checkout.
        inside = PurePosixPath("/inputs/config") / PurePosixPath(path).parent / "../../../../bin/rcp-agent"
        self.assertEqual(os.path.normpath(str(inside)), "/inputs/config/bin/rcp-agent")
        self.assertEqual(
            arm64_build.config_binding(checkout, vm, specs["trident-vm-grub-testimage-arm64"]),
            (vm, "base/updateimg-grub.yaml"),
        )
        self.assertEqual(
            arm64_build.config_binding(checkout, vm, specs["ubuntu-direct-streaming-testimage-2404-arm64"]),
            (None, None),
        )
        self.assertIn("rcp-agent", arm64_build.GO_TOOLS_FOR_IMAGES)

    def test_image_selection_keeps_table_order_and_rejects_unknown(self):
        names = ["trident-vm-grub-verity-testimage-arm64", "trident-direct-streaming-installer-arm64"]
        self.assertEqual(
            [spec[0] for spec in arm64_build.select_images(names)],
            ["trident-direct-streaming-installer-arm64", "trident-vm-grub-verity-testimage-arm64"],
        )
        self.assertEqual(arm64_build.select_images(None), arm64_build.IMAGES)
        with self.assertRaises(ValueError):
            arm64_build.select_images(["nope-arm64"])

    def ds_build(self, directory, live):
        (Path(directory) / "reports").mkdir()
        with patch.dict(os.environ, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1"):
            build = arm64_build.Build(Path(directory), Path(directory) / "reports")
        build.logs.mkdir(parents=True, exist_ok=True)
        calls = []

        def output(argv, cwd=None):
            verb = argv[len(arm64_build.VIRSH)]
            if verb == "list":
                return "\n".join(live["domain"])
            if verb == "net-list":
                return "\n".join(live["network"])
            if verb == "pool-list":
                return "\n".join(live["pool"])
            if verb == "vol-list":
                return "disk0.qcow2\ndisk1.qcow2"
            raise AssertionError(argv)

        def command(name, argv, cwd=None, timeout=3600, check=True):
            calls.append(argv)
            verb = argv[len(arm64_build.VIRSH)] if argv[:2] == ["sudo", "-n"] and "virsh" in argv else None
            if verb == "undefine":
                live["domain"].remove(argv[-1])
            if verb == "pool-undefine":
                live["pool"].remove(argv[-1])
            if verb == "net-undefine":
                live["network"].remove(argv[-1])

        build.output, build.command = output, command
        return build, calls

    def test_ds_cleanup_removes_only_new_virtdeploy_resources(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(arm64_build.subprocess, "run") as run:
            live = {"domain": ["virtdeploy-vm-0"], "network": ["default", "virtdeploy-network"],
                    "pool": ["default", "virtdeploy-pool"]}
            build, calls = self.ds_build(directory, live)
            build.result["dsBaseline"] = {"domain": [], "network": ["default"], "pool": []}
            build.ds_cleanup()
            self.assertEqual(live, {"domain": [], "network": ["default"], "pool": []})
            deleted = [argv[-1] for argv in calls if "pool-delete" in argv]
            self.assertEqual(deleted, ["virtdeploy-pool"])
            self.assertEqual(len([argv for argv in calls if "vol-delete" in argv]), 2)
            removed = [argv[-1] for argv in (c.args[0] for c in run.call_args_list) if "rm" in argv]
            self.assertEqual(removed, list(arm64_build.DS_FIXED_LOGS))

    def test_ds_cleanup_refuses_foreign_resources(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(arm64_build.subprocess, "run"):
            live = {"domain": ["someone-else"], "network": ["default"], "pool": []}
            build, calls = self.ds_build(directory, live)
            build.result["dsBaseline"] = {"domain": [], "network": ["default"], "pool": []}
            with self.assertRaisesRegex(RuntimeError, "Unexpected libvirt domain"):
                build.ds_cleanup()
            self.assertEqual(calls, [])

    def test_ds_collisions_cover_virtdeploy_namespace_and_default_pool(self):
        clean = {"domain": ["other"], "network": ["default"], "pool": []}
        self.assertEqual(arm64_build.ds_collisions(clean), [])
        dirty = {"domain": ["virtdeploy-vm-0"], "network": ["default", "virtdeploy-network"], "pool": ["default"]}
        self.assertEqual(
            arm64_build.ds_collisions(dirty),
            ["virtdeploy-vm-0", "virtdeploy-network", "pool:default"],
        )

    def test_direct_streaming_requires_its_images(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1"):
            with self.assertRaisesRegex(ValueError, "Direct streaming needs"):
                arm64_build.Build(Path(directory), Path(directory) / "r", [arm64_build.DS_INSTALLER], True)

    def test_customize_uses_entrypoint_default_with_config_and_rpms(self):
        argv = arm64_build.ic_arguments("1-1", "cosi", "x.cosi", "base/baseimg.yaml", True)
        image = argv.index(arm64_build.MIC)
        self.assertEqual(argv[image + 1], "--config-file")
        self.assertIn("type=bind,source={config},target=/inputs/config,readonly", argv)
        self.assertEqual(argv[-2:], ["--rpm-source", "/rpms"])
        self.assertIn(f"{arm64_build.LABEL}=1-1", argv)

    def test_convert_is_named_and_has_no_config_or_rpms(self):
        argv = arm64_build.ic_arguments("1-1", "baremetal-image", "u.cosi")
        image = argv.index(arm64_build.MIC)
        self.assertEqual(argv[image + 1], "convert")
        self.assertNotIn("--config-file", argv)
        self.assertNotIn("--rpm-source", argv)
        self.assertFalse(any("/inputs/config" in part for part in argv))

    def test_output_validation(self):
        def cosi(path, metadata, payload=b"x" * 7):
            with tarfile.open(path, "w") as archive:
                for name, data in (("metadata.json", json.dumps(metadata).encode()), ("images/root.raw.zst", payload)):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "out"
            iso = bytearray(0x8006)
            iso[0x8001:0x8006] = b"CD001"
            path.write_bytes(bytes(iso))
            self.assertTrue(arm64_build.output_kind(path, "iso")[0])
            self.assertFalse(arm64_build.output_kind(path, "cosi")[0])
            fake = bytearray(1024)
            fake[257:262] = b"ustar"
            path.write_bytes(bytes(fake))
            self.assertFalse(arm64_build.output_kind(path, "baremetal-image")[0])
            image = {"images": [{"image": {"path": "images/root.raw.zst", "compressedSize": 7}}], "osArch": "arm64"}
            path.unlink()
            cosi(path, image)
            self.assertEqual(arm64_build.output_kind(path, "cosi"), (True, {"osArch": "arm64", "payloads": 1}))
            path.unlink()
            cosi(path, image, payload=b"short")
            self.assertFalse(arm64_build.output_kind(path, "cosi")[0])
            path.unlink()
            cosi(path, {**image, "osArch": "x86_64"})
            self.assertFalse(arm64_build.output_kind(path, "cosi")[0])

    def test_publish_refuses_private_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            (reports / "logs").mkdir()
            (reports / "summary.json").write_text(json.dumps({"status": "PASS"}))
            (reports / "logs" / "00-ok.log").write_text("built\n")
            (reports / "logs" / "01-key.log").write_text(
                "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n"
            )
            (reports / "logs" / "02-escaped.log").write_text(
                "-----BEGIN OPENSSH \x1b[0mPRIVATE KEY-----\nabc\n"
            )
            (reports / "logs" / "03-binary.log").write_bytes(b"vhdxfile\x00\xff\xfe")
            arm64_build.publish(reports)
            published = reports / "published"
            self.assertEqual(
                json.loads((published / "refused.json").read_text()),
                ["01-key.log", "02-escaped.log", "03-binary.log"],
            )
            self.assertTrue((published / "00-ok.log").exists())
            self.assertFalse((published / "01-key.log").exists())

    def test_images_cover_every_arm64_recipe_with_existing_config(self):
        names = [spec[0] for spec in arm64_build.IMAGES]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(name.endswith("-arm64") for name in names))
        source = os.environ.get("STORM_SOURCE")
        if not source:
            self.skipTest("STORM_SOURCE not set")
        for _, recipe, config_file, *_ in arm64_build.IMAGES:
            if recipe:
                self.assertTrue((Path(source) / "tests/images" / recipe / config_file).is_file())


if __name__ == "__main__":
    unittest.main()
