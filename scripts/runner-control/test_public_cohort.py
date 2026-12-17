import copy
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import public_cohort as runner
import ubuntu_input


class PublicCohortTests(unittest.TestCase):
    def test_installer_console_copy_changes_only_approved_arguments(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source = root / "source"
            (source / "base").mkdir(parents=True)
            recipe = source / "base/baseimg.yaml"
            original = (
                b"os:\n  packages:\n    install:\n      - selinux-policy-devel\n"
                b"  selinux:\n    mode: enforcing\n"
                b"  additionalFiles:\n"
                b"    - source: files/getty@.service\n"
                b"      destination: /usr/lib/systemd/system/getty@.service\n"
                b"iso:\n  kernelCommandLine:\n    extraCommandLine:\n"
                b"      - console=tty0\n      - console=ttyS0\n      - rd.luks=0\n"
            )
            recipe.write_bytes(original)
            (source / "base/post-install.sh").write_bytes(b"unchanged")
            receipt = runner.installer_debug_config(source, root / "generated")
            changed = (root / "generated/base/baseimg.yaml").read_bytes()
            self.assertEqual(recipe.read_bytes(), original)
            self.assertEqual(
                changed,
                original.replace(
                    b"  additionalFiles:\n",
                    b"  additionalFiles:\n"
                    b"    - destination: /etc/systemd/network/99-karhu-test-dhcp.network\n"
                    b'      permissions: "0644"\n'
                    b"      content: |\n"
                    b"        [Match]\n"
                    b"        Name=en* eth*\n"
                    b"        [Network]\n"
                    b"        DHCP=yes\n",
                    1,
                ).replace(
                    b"      - selinux-policy-devel\n",
                    b"      - selinux-policy-devel\n      - cryptsetup\n",
                    1,
                )
                + "".join(
                    f"      - {arg}\n"
                    for arg in (
                        "systemd.journald.forward_to_console=1",
                        "systemd.journald.max_level_console=debug",
                        "systemd.log_level=info",
                        "modules-load=virtio_net",
                    )
                ).encode(),
            )
            self.assertEqual(
                (root / "generated/base/post-install.sh").read_bytes(), b"unchanged"
            )
            self.assertEqual(
                receipt["generatedSha256"],
                runner.common.digest(root / "generated/base/baseimg.yaml"),
            )
            self.assertEqual(
                receipt["addedNetworkFile"],
                {
                    "destination": "/etc/systemd/network/99-karhu-test-dhcp.network",
                    "permissions": "0644",
                    "content": "[Match]\nName=en* eth*\n[Network]\nDHCP=yes\n",
                    "ownership": "root:root (inline file created by root-run Image Customizer)",
                },
            )
            self.assertEqual(receipt["addedPackages"], ["cryptsetup"])
            recipe.write_bytes(original.replace(b"\n", b"\r\n"))
            runner.installer_debug_config(source, root / "crlf")
            self.assertEqual(
                (root / "crlf/base/baseimg.yaml").read_bytes(),
                changed.replace(b"\n", b"\r\n"),
            )
            for content in (
                original.replace(b"console=ttyS0", b"console=ttyS1"),
                original + b"otherField: true\n",
                changed,
                original.replace(b"  additionalFiles:", b"  otherFiles:"),
                original.replace(
                    b"files/getty@.service", b"files/99-karhu-test-dhcp.network"
                ),
                original.replace(b"      - selinux-policy-devel\n", b""),
                original.replace(
                    b"      - selinux-policy-devel\n",
                    b"      - selinux-policy-devel\n      - cryptsetup\n",
                ),
            ):
                recipe.write_bytes(content)
                with self.assertRaises(RuntimeError):
                    runner.installer_debug_config(source, root / "unexpected")
                self.assertFalse((root / "unexpected").exists())

    def signed_runtime(self, root, cert="Bag Attributes\n    friendlyName: Trident Testing CA\n-----BEGIN CERTIFICATE-----\nAAA=\n-----END CERTIFICATE-----\n",
                       fail_build=False, tools=runner.SIGNING_TOOLS, appear=()):
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for tool in tools:
            (bin_dir / tool).write_text("#!/bin/sh\n")
            (bin_dir / tool).chmod(0o755)
        calls = []
        containers = {}

        def command(name, argv, cwd=None, timeout=1200, required=True):
            calls.append((name, argv))
            if name in ("signed-containers-before", "signed-containers"):
                return "\n".join(containers)
            if name.startswith("signed-inspect-"):
                return json.dumps([{"Config": containers[argv[-1]]}])
            if name == "signed-group":
                return ""
            if name.startswith("signed-reap-"):
                containers.pop(argv[-1])
            if name == "azl-installer-build":
                containers.update(appear)
                if fail_build:
                    raise RuntimeError("stock azl-installer build failed")
                iso = bytearray(0x8006)
                iso[0x8001:0x8006] = b"CD001"
                (Path(argv[argv.index("--output-dir") + 1]) / "azl-installer.iso").write_bytes(bytes(iso))
            if name.startswith("signed-build-"):
                containers.update(appear)
                if fail_build:
                    raise RuntimeError("stock signed build failed")
                out = Path(argv[argv.index("--output-dir") + 1])
                image = argv[argv.index("build") + 1]
                for index in (0, 1):
                    (out / f"{image}_{index}.cosi").write_bytes(b"cosi")
                (out / "ca_cert.pem").write_text(cert)
            return ""

        runtime = SimpleNamespace(
            env={"PATH": str(bin_dir), "TMPDIR": str(root / "tmp")}, command=command, result={"images": {}},
            inspect=lambda container: self.fail("ledger inspect must not be used for builder containers"),
            read_cosi=lambda path: {"name": path.name}, persist=lambda: None,
            mic="mcr.microsoft.com/azurelinux/imagecustomizer@sha256:" + "0" * 64,
        )
        return runtime, calls

    def test_signed_cosis_use_stock_builder_and_record_public_cert_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "out").mkdir()
            runtime, calls = self.signed_runtime(root)
            metadata = runner.build_signed_cosis(runtime, root / "checkout", root / "out", ["usrverity"])
            build = dict(calls)["signed-build-usrverity"]
            self.assertEqual(build[:2], ["setsid", "--wait"])
            self.assertEqual(build[build.index("timeout"):build.index("timeout") + 4], ["timeout", "-k", "60", "2700"])
            start = build.index("python3")
            self.assertEqual(build[start:start + 4], ["python3", "./tests/images/testimages.py", "build", "trident-usrverity-testimage"])
            self.assertEqual(build[build.index("sh") + 4], runtime.result["signedBuild"]["pidFile"])
            self.assertEqual(build[build.index("--clones") + 1], "2")
            self.assertIn("--no-download", build)
            self.assertEqual(build[build.index("--container") + 1], runtime.mic)
            self.assertEqual(len(metadata["usrverity"]), 2)
            self.assertIn("trident-usrverity-testimage_1.cosi", runtime.result["images"])
            self.assertTrue(runtime.result["signingCerts"]["usrverity"]["path"].endswith("ca_cert.pem"))
            owner = dict(calls)["signed-owner"]
            self.assertEqual(owner[-3:], [str(root / "out/signed-usrverity"),
                                          str(root / "checkout/tests/images/trident-verity-testimage"),
                                          str(root / "tmp")])
            self.assertFalse(runtime.result["signedBuild"]["active"])

    def test_azl_installer_stages_pipeline_inputs_and_uses_stock_builder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cosi").write_bytes(b"first clone")
            (root / "liveinstaller").write_bytes(b"\x7fELF")
            runtime, calls = self.signed_runtime(root)
            record = runner.build_azl_installer(runtime, root / "checkout", root / "iso", root / "cosi",
                                                root / "liveinstaller")
            slots = root / "checkout/tests/images/azl-installer/iso"
            self.assertEqual((slots / "images/trident-testimage.cosi").read_bytes(), b"first clone")
            self.assertTrue(os.access(slots / "bin/liveinstaller", os.X_OK))
            build = dict(calls)["azl-installer-build"]
            start = build.index("python3")
            self.assertEqual(build[start:start + 4], ["python3", "./tests/images/testimages.py", "build", "azl-installer"])
            self.assertIn("--no-download", build)
            self.assertEqual(build[build.index("--container") + 1], runtime.mic)
            self.assertEqual(build[build.index("timeout"):build.index("timeout") + 4], ["timeout", "-k", "60", "1200"])
            self.assertEqual(dict(calls)["signed-owner"][-3:], [str(root / "iso"), str(slots.parent), str(root / "tmp")])
            self.assertFalse(runtime.result["signedBuild"]["active"])
            self.assertEqual(record["path"], str(root / "iso/azl-installer.iso"))
            with self.assertRaisesRegex(RuntimeError, "already populated"):
                runner.build_azl_installer(runtime, root / "checkout", root / "iso2", root / "cosi",
                                           root / "liveinstaller")

    def test_signed_cosis_refuse_key_material_failure_and_missing_tools(self):
        cases = (
            ({"cert": "-----BEGIN CERTIFICATE-----\n-----BEGIN PRIVATE KEY-----\n"}, "bare public certificate"),
            ({"fail_build": True}, "stock signed build failed"),
            ({"tools": ("certutil", "pesign", "veritysetup")}, "efikeygen"),
        )
        for options, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "out").mkdir()
                runtime, calls = self.signed_runtime(root, **options)
                with self.assertRaisesRegex(RuntimeError, message):
                    runner.build_signed_cosis(runtime, root / "checkout", root / "out", ["usrverity"])
                names = [name for name, _ in calls]
                if "tools" in options:
                    self.assertEqual(names, [])
                else:
                    # Ownership is always returned, even when the stock build fails.
                    self.assertIn("signed-owner", names)
                self.assertNotIn("signingCerts", runtime.result)

    def test_builder_group_is_signalled_until_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "g.pgid"
            pid_file.write_text("4242\n")
            alive = ["4242\n4243", "4242", ""]
            calls = []

            def command(name, argv, required=True):
                calls.append((name, argv))
                if name == "signed-group":
                    return alive.pop(0) if alive else ""
                return ""

            state = {"pidFile": str(pid_file)}
            with patch.object(runner.time, "sleep"):
                runner.stop_builder_group(SimpleNamespace(command=command), state)
            kills = [argv for name, argv in calls if name.startswith("signed-group-")]
            self.assertEqual(kills, [["sudo", "-n", "kill", "-TERM", "--", "-4242"]])
            self.assertEqual(state["groupStopped"], "4242")
            pid_file.write_text("1; rm -rf /")
            with self.assertRaisesRegex(RuntimeError, "not a PID"):
                runner.stop_builder_group(SimpleNamespace(command=command), {"pidFile": str(pid_file)})

    def test_signed_cleanup_reaps_only_stray_builder_containers(self):
        mic = "mcr.microsoft.com/azurelinux/imagecustomizer@sha256:" + "0" * 64
        stray = {"Image": mic, "Labels": {}}
        owned = {"Image": mic, "Labels": {"com.microsoft.trident.owned-ubuntu-input": "x"}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "out").mkdir()
            runtime, calls = self.signed_runtime(root, fail_build=True, appear={"stray": stray, "owned": owned})
            with self.assertRaisesRegex(RuntimeError, "stock signed build failed"):
                runner.build_signed_cosis(runtime, root / "checkout", root / "out", ["usrverity"])
            self.assertEqual(runtime.result["signedBuild"]["reaped"], ["stray"])
            self.assertEqual([argv[-1] for name, argv in calls if name.startswith("signed-reap-")], ["stray"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "out").mkdir()
            runtime, calls = self.signed_runtime(root, fail_build=True, appear={"x": {"Image": "other:1", "Labels": {}}})
            with self.assertRaisesRegex(RuntimeError, "Foreign container"):
                runner.build_signed_cosis(runtime, root / "checkout", root / "out", ["usrverity"])
            self.assertFalse(any(name.startswith("signed-reap-") for name, _ in calls))
        self.assertTrue(runner.public_certificate("-----BEGIN CERTIFICATE-----\nQQ==\n-----END CERTIFICATE-----\n"))
        self.assertFalse(runner.public_certificate(
            "-----BEGIN CERTIFICATE-----\nQQ==\n-----END CERTIFICATE-----\n" * 2))

    def test_default_cohort_recipes_are_unchanged_and_variants_are_stock(self):
        self.assertEqual(
            runner.RECIPES,
            (
                ("trident-installer", "trident-installer.iso", "iso"),
                ("trident-testimage", "trident-testimage_0.cosi", "cosi"),
                ("trident-testimage", "trident-testimage_1.cosi", "cosi"),
            ),
        )
        default = runner.recipes_for(runner.DEFAULT_COHORT)
        self.assertEqual([item[2] for item in default], ["minimal.vhdx", "baremetal.vhdx", "baremetal.vhdx"])
        self.assertEqual({item[1] for item in default}, {"base/baseimg.yaml"})
        builds = runner.recipes_for(
            {"installer": "container", "cosis": ["container-regular", "container-verity"], "containerArchive": True}
        )
        self.assertEqual(
            [(item[0], item[1], item[2], item[3], item[5]) for item in builds],
            [
                ("trident-container-installer", "base/baseimg.yaml", "baremetal.vhdx", "trident-container-installer.iso", "installer-container"),
                ("trident-container-testimage", "base/baseimg.yaml", "baremetal.vhdx", "trident-container-testimage_0.cosi", "container-regular"),
                ("trident-container-testimage", "base/baseimg.yaml", "baremetal.vhdx", "trident-container-testimage_1.cosi", "container-regular"),
                ("trident-verity-testimage", "base/baseimg-container.yaml", "baremetal.vhdx", "trident-container-verity-testimage_0.cosi", "container-verity"),
                ("trident-verity-testimage", "base/baseimg-container.yaml", "baremetal.vhdx", "trident-container-verity-testimage_1.cosi", "container-verity"),
            ],
        )
        split = runner.recipes_for({"installer": "split", "cosis": ["regular"], "containerArchive": False})
        self.assertEqual(split[0][:4], ("trident-installer", "base/baseimg-split.yaml", "baremetal.vhdx", "trident-split-installer.iso"))

    def test_container_clones_do_not_require_host_trident_rpm(self):
        item = lambda uuid: {"images": [{"fsUuid": uuid}], "osPackages": [], "osRelease": "x"}
        runner.verify_clones([item("a"), item("b")], "1", "2", host_rpm=False)
        with self.assertRaises(RuntimeError):
            runner.verify_clones([item("a"), item("b")], "1", "2")

    def test_installer_alone_selects_minimal_base_and_policy_gate_rejects_failures(
        self,
    ):
        self.assertEqual(
            [runner.image_base(name) for name, _, _ in runner.RECIPES],
            ["minimal.vhdx", "baremetal.vhdx", "baremetal.vhdx"],
        )
        policy = "selinux-policy-2.20240226-14.azl3.noarch"
        devel = "selinux-policy-devel-2.20240226-14.azl3.noarch"
        clean = (
            f"\x1b[36mDEBU\x1b[0m Installing/Updating: {policy}\n"
            f"DEBU Installing/Updating: {devel}\n"
        )
        self.assertEqual(runner.installer_policy_log("", clean), [policy, devel])
        for failure in (
            "Removing: selinux-policy-2.20250213-7.azl3.noarch",
            "Downgrading: selinux-policy 2.20240226-14",
            "Removing: selinux-policy-modules-2.20250213-7.azl3.noarch",
            "/usr/sbin/semodule:  Failed!",
            "Failed to resolve AST",
            "Failed to resolve typeattributeset statement at haproxy/cil:38",
        ):
            for stdout in (True, False):
                with self.subTest(failure=failure, stdout=stdout):
                    with self.assertRaises(RuntimeError):
                        runner.installer_policy_log(
                            failure if stdout else "",
                            clean if stdout else clean + failure,
                        )
        for missing in ("", f"Package {policy} is already installed."):
            with self.assertRaises(RuntimeError):
                runner.installer_policy_log("", missing)

    def test_installer_policy_gate_binds_full_streams_and_persists_failures(self):
        with tempfile.TemporaryDirectory() as name:
            reports = Path(name)
            record = {
                "command": ["docker", "start", "-a", "owned-installer"],
                "status": "PASS",
            }
            for kind in ("stdout", "stderr"):
                path = reports / ("installer." + kind)
                path.write_text(
                    (
                        ""
                        if kind == "stdout"
                        else "Installing/Updating: selinux-policy-2.20240226-14.azl3.noarch\n"
                        "Installing/Updating: selinux-policy-devel-2.20240226-14.azl3.noarch\n"
                    ),
                    encoding="utf-8",
                )
                record[kind] = str(path)
                record[kind + "Sha256"] = runner.common.digest(path)
            runtime = SimpleNamespace(
                result={"commands": {"installer-start": record}},
                reports=reports,
                persist=lambda: None,
            )
            runner.verify_installer_policy(runtime, "owned-installer")
            self.assertEqual(runtime.result["installerPolicyGate"]["status"], "PASS")
            path = Path(record["stderr"])
            path.write_text(path.read_text() + "\n/usr/sbin/semodule: Failed!\n")
            with self.assertRaisesRegex(RuntimeError, "recorded command stream"):
                runner.verify_installer_policy(runtime, "owned-installer")
            self.assertEqual(runtime.result["installerPolicyGate"]["status"], "FAIL")
            record["stderrSha256"] = runner.common.digest(path)
            with self.assertRaisesRegex(RuntimeError, "semodule failure"):
                runner.verify_installer_policy(runtime, "owned-installer")
            self.assertEqual(runtime.result["installerPolicyGate"]["status"], "FAIL")
            runtime.result["commands"] = {}
            with self.assertRaisesRegex(RuntimeError, "missing or ambiguous"):
                runner.verify_installer_policy(runtime, "owned-installer")

    def test_candidate_archive_and_bounded_copy_reject_unowned_shapes(self):
        for mode in ("normal", "escape", "symlink", "duplicate", "oversize", "empty"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                archive_path = root / "trident-rpms.tar.gz"
                member = tarfile.TarInfo(
                    "../escape.rpm" if mode == "escape" else "./RPMS/x86_64/test.rpm"
                )
                member.size = 3
                if mode == "symlink":
                    member.type, member.linkname, member.size = (
                        tarfile.SYMTYPE,
                        "/foreign",
                        0,
                    )
                with tarfile.open(archive_path, "w:gz") as archive:
                    if mode != "empty":
                        archive.addfile(member, io.BytesIO(b"rpm"))
                        if mode == "duplicate":
                            archive.addfile(member, io.BytesIO(b"rpm"))
                with patch.object(
                    runner, "MAX_RPM_ARCHIVE", 2 if mode == "oversize" else 4096
                ):
                    if mode == "normal":
                        result = runner.extract_rpms(archive_path, root / "rpms")
                        self.assertEqual(len(result), 1)
                        self.assertEqual(
                            (root / "rpms/x86_64/test.rpm").read_bytes(), b"rpm"
                        )
                    else:
                        with self.assertRaises(RuntimeError):
                            runner.extract_rpms(archive_path, root / "rpms")
                self.assertFalse((root / "escape.rpm").exists())
        for maximum in (3, 2):
            with tempfile.TemporaryDirectory() as name:
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode="w") as archive:
                    member = tarfile.TarInfo("package.tar.gz")
                    member.size = 3
                    archive.addfile(member, io.BytesIO(b"rpm"))
                stream.seek(0)
                path = Path(name) / "package.tar.gz"
                if maximum == 3:
                    ubuntu_input.copy_regular(stream, path, path.name, maximum)
                    self.assertEqual(path.read_bytes(), b"rpm")
                else:
                    with self.assertRaises(RuntimeError):
                        ubuntu_input.copy_regular(stream, path, path.name, maximum)

    def test_clone_cohort_checks_candidate_packages_and_disjoint_identities(self):
        metadata = [
            {
                "images": [{"fsUuid": identity}],
                "osRelease": {"ID": "azurelinux"},
                "osPackages": [
                    {
                        "name": "trident-service",
                        "version": "2.1.0",
                        "release": "dev.1.azl3",
                    }
                ],
            }
            for identity in ("filesystem-a", "filesystem-b")
        ]
        runner.verify_clones(metadata, "2.1.0", "dev.1.azl3")
        for mode in ("shared", "duplicate", "missing", "old-rpm", "packages", "os"):
            with self.subTest(mode=mode):
                changed = copy.deepcopy(metadata)
                if mode == "shared":
                    changed[1]["images"] = changed[0]["images"]
                elif mode == "duplicate":
                    changed[1]["images"] *= 2
                elif mode == "missing":
                    changed[1]["images"] = []
                elif mode == "old-rpm":
                    changed[1]["osPackages"][0]["release"] = "old"
                elif mode == "packages":
                    changed[1]["osPackages"].append({"name": "foreign"})
                else:
                    changed[1]["osRelease"]["ID"] = "different"
                with self.assertRaises(RuntimeError):
                    runner.verify_clones(changed, "2.1.0", "dev.1.azl3")

    def test_frozen_container_rejects_authority_and_environment_changes(self):
        container = "a" * 64
        expected = {
            "image": "sha256:" + "b" * 64,
            "imageId": "sha256:" + "b" * 64,
            "entrypoint": ["/usr/bin/cargo"],
            "user": "1000:1000",
            "network": "bridge",
            "privileged": False,
            "readonly": True,
            "mounts": [("/owned/source", "/work", True)],
            "workdir": "/work",
            "environment": {"HOME": "/work/.agent/home"},
        }
        ledger = {
            "kinds": {container: "public-build"},
            "owner": "unique-owner",
            "publicExpected": {"public-build": expected},
            "commands": {container: ["build", "--locked"]},
        }
        value = {
            "Id": container,
            "Image": expected["imageId"],
            "Config": {
                "Image": expected["image"],
                "Labels": {"owner": "unique-owner"},
                "Cmd": ["build", "--locked"],
                "Entrypoint": ["/usr/bin/cargo"],
                "User": "1000:1000",
                "WorkingDir": "/work",
                "Env": ["HOME=/work/.agent/home"],
            },
            "HostConfig": {
                "NetworkMode": "bridge",
                "IpcMode": "private",
                "Privileged": False,
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
            },
            "Mounts": [
                {
                    "Source": "/owned/source",
                    "Destination": "/work",
                    "RW": True,
                    "Propagation": "rprivate",
                }
            ],
        }
        runner.validate_container(value, ledger, container, "owner")
        mutations = [
            ("HostConfig", "Privileged", True),
            ("HostConfig", "CapDrop", []),
            ("HostConfig", "ReadonlyRootfs", False),
            ("HostConfig", "NetworkMode", "host"),
            ("HostConfig", "PidMode", "host"),
            ("Config", "User", "0:0"),
            ("Config", "WorkingDir", "/foreign"),
            ("Config", "Env", ["HOME=/foreign"]),
            ("Config", "Image", "unqualified:latest"),
            ("Config", "Labels", {"owner": "foreign"}),
        ]
        for section, key, replacement in mutations:
            with self.subTest(field=key):
                changed = copy.deepcopy(value)
                changed[section][key] = replacement
                with self.assertRaises(RuntimeError):
                    runner.validate_container(changed, ledger, container, "owner")
        changed = copy.deepcopy(value)
        changed["Mounts"][0]["Propagation"] = "rshared"
        with self.assertRaises(RuntimeError):
            runner.validate_container(changed, ledger, container, "owner")

    def test_owned_bind_identity_rejects_symlink_and_hardlink_aliases(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            source = root / "source"
            source.write_bytes(b"input")
            ledger = {
                "publicExpected": {
                    "public-input": {"mounts": [(str(source), "/input", False)]}
                }
            }
            actual = runner.mount_identities("public-input", ledger, root)
            self.assertIn(str(source), actual)
            alias = root / "alias"
            alias.symlink_to(source)
            ledger["publicExpected"]["public-input"]["mounts"][0] = (
                str(alias),
                "/input",
                False,
            )
            with self.assertRaises(RuntimeError):
                runner.mount_identities("public-input", ledger, root)
            alias.unlink()
            os.link(source, alias)
            ledger["publicExpected"]["public-input"]["mounts"][0] = (
                str(source),
                "/input",
                False,
            )
            with self.assertRaises(RuntimeError):
                runner.mount_identities("public-input", ledger, root)


if __name__ == "__main__":
    unittest.main()
