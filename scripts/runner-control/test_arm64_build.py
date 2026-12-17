import importlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import arm64_build
import public_bases
import ubuntu_input


class Arm64BuildTests(unittest.TestCase):
    def test_amd64_profile_selects_amd64_pins_names_and_virt_deploy_flags(self):
        try:
            arm64_build.configure("amd64")
            self.assertEqual(arm64_build.ARCH["virt_deploy"], [])
            self.assertEqual(arm64_build.MIC, ubuntu_input.MIC)
            self.assertEqual(arm64_build.BAREMETAL["manifest"], public_bases.MCR["baremetal"]["manifest"])
            self.assertTrue(all(pin["release"].startswith("release-") for pin in arm64_build.UBUNTU.values()))
            self.assertTrue(all(spec[0].endswith("-amd64") for spec in arm64_build.IMAGES))
            self.assertEqual(
                {arm64_build.DS_INSTALLER, *(image for _, image in arm64_build.DS_SCENARIOS)},
                {spec[0] for spec in arm64_build.IMAGES},
            )
            header = bytearray(20)
            header[:5] = b"\x7fELF\x02"
            header[18:20] = b"\x3e\x00"
            self.assertTrue(arm64_build.elf_is_target(bytes(header)))
            info = {"Id": ubuntu_input.MIC_AMD64_ID, "Architecture": "amd64", "RepoDigests": [ubuntu_input.MIC]}
            self.assertTrue(arm64_build.mic_identity_ok(info))
            with self.assertRaises(ValueError):
                arm64_build.configure("riscv64")
        finally:
            importlib.reload(arm64_build)
        self.assertEqual(arm64_build.ARCH["name"], "arm64")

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

    def ds_build(self, directory, live, fail=()):
        (Path(directory) / "reports").mkdir()
        with patch.dict(os.environ, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1"):
            build = arm64_build.Build(Path(directory), Path(directory) / "reports")
        build.logs.mkdir(parents=True, exist_ok=True)
        build.tmp_artifacts = lambda: []
        calls = []

        def output(argv, cwd=None):
            verb = argv[len(arm64_build.VIRSH)]
            return "\n".join(live[{"list": "domain", "net-list": "network", "pool-list": "pool"}[verb]])

        def run(argv, **kwargs):
            calls.append(argv)
            verb = argv[len(arm64_build.VIRSH)] if list(argv[:5]) == list(arm64_build.VIRSH) else None
            code = 1 if verb in fail else 0
            if verb == "vol-list" and not code:
                self.assertNotIn("--name", argv)
                table = " Name          Path\n-----------------------\n disk0.qcow2   /p/disk0.qcow2\n disk1.qcow2   /p/disk1.qcow2\n\n"
                return SimpleNamespace(returncode=0, stdout=table, stderr="")
            if verb == "pool-dumpxml" and not code:
                return SimpleNamespace(returncode=0, stdout="<pool><target><path>/p</path></target></pool>", stderr="")
            if argv[:4] == ["sudo", "-n", "test", "-e"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            if not code and verb == "undefine":
                live["domain"].remove(argv[-1])
            if not code and verb == "pool-undefine":
                live["pool"].remove(argv[-1])
            if not code and verb == "net-undefine":
                live["network"].remove(argv[-1])
            return SimpleNamespace(returncode=code, stdout="", stderr="boom" if code else "")

        build.output = output
        return build, calls, run

    def test_ds_cleanup_removes_only_new_virtdeploy_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            live = {"domain": ["virtdeploy-vm-0"], "network": ["default", "virtdeploy-network"],
                    "pool": ["default", "virtdeploy-pool"]}
            build, calls, run = self.ds_build(directory, live)
            build.result["dsBaseline"] = {"domain": [], "network": ["default"], "pool": []}
            with patch.object(arm64_build.subprocess, "run", side_effect=run):
                build.ds_cleanup()
            self.assertEqual(live, {"domain": [], "network": ["default"], "pool": []})
            verbs = [argv[5] for argv in calls if list(argv[:5]) == list(arm64_build.VIRSH)]
            self.assertEqual(verbs.count("vol-delete"), 2)
            self.assertLess(verbs.index("pool-start"), verbs.index("vol-list"))
            self.assertEqual([argv[-1] for argv in calls if "pool-delete" in argv], ["virtdeploy-pool"])
            self.assertEqual(build.result["dsCleanup"]["cleanup"], "PASS")

    def test_ds_cleanup_continues_past_failures_and_reports_them(self):
        with tempfile.TemporaryDirectory() as directory:
            live = {"domain": [], "network": ["default", "virtdeploy-network"], "pool": ["virtdeploy-pool"]}
            build, calls, run = self.ds_build(directory, live, fail=("vol-list",))
            build.result["dsBaseline"] = {"domain": [], "network": ["default"], "pool": []}
            with patch.object(arm64_build.subprocess, "run", side_effect=run):
                with self.assertRaisesRegex(RuntimeError, "list volumes virtdeploy-pool"):
                    build.ds_cleanup()
            # The network is still torn down after the pool listing failed.
            self.assertEqual(live["network"], ["default"])
            self.assertTrue(any("pool-undefine" in argv for argv in calls))

    def test_ds_cleanup_refuses_foreign_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            live = {"domain": ["someone-else"], "network": ["default"], "pool": []}
            build, calls, run = self.ds_build(directory, live)
            build.result["dsBaseline"] = {"domain": [], "network": ["default"], "pool": []}
            with patch.object(arm64_build.subprocess, "run", side_effect=run):
                with self.assertRaisesRegex(RuntimeError, "Unexpected libvirt domain"):
                    build.ds_cleanup()
            self.assertFalse(any("undefine" in argv for argv in calls))
            self.assertEqual(live["domain"], ["someone-else"])

    def test_probe_gates_on_storm_equivalent_sequence(self):
        for start_fails, storm_ok, stuck in (({"plain"}, True, False), ({"plain", "storm"}, False, False),
                                             (set(), True, False), (set(), False, True)):
            with tempfile.TemporaryDirectory() as directory:
                (Path(directory) / "reports").mkdir()
                with patch.dict(os.environ, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1"):
                    build = arm64_build.Build(Path(directory), Path(directory) / "reports")
                logs = Path(directory) / "logs"
                logs.mkdir()
                seen = []

                def run(argv, **kwargs):
                    if list(argv[:5]) != list(arm64_build.VIRSH):
                        return SimpleNamespace(returncode=0, stdout="", stderr="")
                    verb = argv[5]
                    seen.append(verb)
                    phase = "storm" if "undefine" in seen else "plain"
                    if verb == "start" and phase in start_fails:
                        return SimpleNamespace(returncode=1, stdout="", stderr="pflash size mismatch")
                    if verb == "domstate":
                        return SimpleNamespace(returncode=0, stdout="running\n" if stuck else "shut off\n", stderr="")
                    return SimpleNamespace(returncode=0, stdout="<domain/>" if verb == "dumpxml" else "", stderr="")

                with patch.object(arm64_build.subprocess, "run", side_effect=run), patch("builtins.print"):
                    probe = build.probe_domain("virtdeploy-vm-0", logs)
                self.assertEqual(probe["stormEquivalent"]["ok"], storm_ok)
                self.assertEqual(probe["plain"]["ok"], "plain" not in start_fails)
                self.assertEqual(seen[:1], ["dumpxml"])
                # Never undefine a domain that is not shut off.
                self.assertEqual("undefine" in seen, not stuck)

    def test_parse_vol_list_reads_libvirt8_table(self):
        table = " Name          Path\n-------------------------------\n disk0.qcow2   /p/disk0.qcow2\n disk1.qcow2   /p/disk1.qcow2\n\n"
        self.assertEqual(arm64_build.parse_vol_list(table), ["disk0.qcow2", "disk1.qcow2"])
        self.assertEqual(arm64_build.parse_vol_list(" Name   Path\n--------------\n\n"), [])

    def test_storm_tmp_paths_are_exact_reported_names(self):
        log = (
            "  ├ INFO[0000] VM serial log file path: /tmp/virtdeploy-vm-0-serial0.log \n"
            "  ├ INFO[0000] Using Trident config file: /tmp/host-config-4207021554.yaml \n"
            "  ├ INFO[0000] Using Trident config file: /tmp/../etc/passwd \n"
            "  ├ INFO[0000] VM serial log file path: /var/log/other.log \n"
        )
        self.assertEqual(
            arm64_build.storm_tmp_paths(log),
            ["/tmp/host-config-4207021554.yaml", "/tmp/virtdeploy-vm-0-serial0.log"],
        )

    def test_netlaunch_observation_and_evidence_echo(self):
        log = "INFO[0000] Starting netlaunch...\n  ├ ERRO[0007] failed to set boot uri\nINFO[0008] netlaunch stopped.\n"
        observed = arm64_build.netlaunch_observation(log)
        # Storm colours its level tags.
        coloured = arm64_build.netlaunch_observation("  ├ \x1b[36mINFO\x1b[0m[0009] netlaunch stopped.")
        self.assertEqual(coloured["netlaunchStoppedAtSeconds"], 9)
        self.assertEqual(observed["netlaunchStoppedAtSeconds"], 8)
        self.assertEqual(len(observed["errorLines"]), 1)
        self.assertIsNone(arm64_build.netlaunch_observation("INFO[0001] ok")["netlaunchStoppedAtSeconds"])
        with tempfile.TemporaryDirectory() as directory, patch("builtins.print") as printed:
            path = Path(directory) / "netlaunch.log"
            path.write_text("line\n-----BEGIN OPENSSH PRIVATE KEY-----\n")
            arm64_build.echo_tail(path, "x")
            self.assertIn("refused", printed.call_args_list[0].args[0])
            printed.reset_mock()
            # Key header outside the last 200 lines must still refuse the whole file.
            path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n" + "\n".join(f"b{i}" for i in range(300)))
            arm64_build.echo_tail(path, "z")
            self.assertEqual(len(printed.call_args_list), 1)
            self.assertIn("refused", printed.call_args_list[0].args[0])
            printed.reset_mock()
            path.write_text("\n".join(f"l{i}" for i in range(300)))
            arm64_build.echo_tail(path, "y")
            body = printed.call_args_list[1].args[0].splitlines()
            self.assertEqual((len(body), body[0]), (200, "l100"))
    def test_cleanup_detaches_only_job_owned_loops(self):
        with tempfile.TemporaryDirectory() as directory:
            build, _, _ = self.ds_build(directory, {"domain": [], "network": [], "pool": []})
            root = str(build.root)
            build.result.update(
                loopBaseline=[["/dev/loop0", "1", "7:0", "/var/lib/snapd/snaps/core.snap"]],
                host={"dockerRootDir": "/var/lib/docker"},
            )
            hostloop = ["/dev/loop8", "12", "8:2", "/var/lib/other/disk.img"]
            owned = ["/dev/loop5", "9", "8:1", root + "/inputs/base.vhdx (deleted)"]
            docker = ["/dev/loop6", "10", "8:1", "/mnt/storage/trident-docker-data-1-1/data/overlay2/x/raw"]
            snap = ["/dev/loop7", "11", "7:0", "/var/lib/snapd/snaps/lxd.snap"]
            listings = [[*build.result["loopBaseline"], owned, docker, snap, hostloop],
                        [*build.result["loopBaseline"], snap, hostloop]]
            build.loops = lambda: listings.pop(0) if len(listings) > 1 else listings[0]
            build.output = lambda argv, cwd=None: ""
            with patch.object(arm64_build.subprocess, "run") as run, \
                 patch.object(arm64_build.common, "cleanup_tooling", return_value="ok"):
                with self.assertRaisesRegex(RuntimeError, "new loop devices remain"):
                    build.cleanup()
            detached = [c.args[0][-1] for c in run.call_args_list if "losetup" in c.args[0]]
            self.assertEqual(detached, ["/dev/loop5", "/dev/loop6"])

    def test_preexisting_fixed_ds_path_blocks_direct_streaming(self):
        with tempfile.TemporaryDirectory() as directory:
            build, calls, run = self.ds_build(directory, {"domain": [], "network": [], "pool": []})
            build.root = Path(directory) / "root"
            build.tmp_artifacts = lambda: ["/tmp/virtdeploy-vm-0-serial0.log"]
            build.result["images"] = {}
            with patch.object(arm64_build.subprocess, "run", side_effect=run):
                build.run_direct_streaming()
            self.assertEqual({e["status"] for e in build.result["directStreaming"].values()}, {"BLOCKED"})
            self.assertNotIn("dsBaseline", build.result)
            self.assertIn("/tmp/virtdeploy-vm-0-serial0.log", arm64_build.DS_FIXED_LOGS)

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
