import copy
import io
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
