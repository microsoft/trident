import copy
from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import tarfile
import tempfile
import threading
import unittest
from unittest import mock
import yaml

spec = importlib.util.spec_from_file_location(
    "cohort", Path(__file__).with_name("build-e2e-cohort.py")
)
cohort = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cohort)


class CloneContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.metadata = {
            "osRelease": {"ID": "azurelinux", "VERSION_ID": "3.0"},
            "images": [
                {"fsUuid": "first-root", "fsType": "ext4", "mountPoint": "/"},
                {"fsUuid": "first-esp", "fsType": "vfat", "mountPoint": "/boot/efi"},
            ],
            "osPackages": [
                {"name": "trident-service", "version": "1.2.3", "release": "dev.42"}
            ],
        }

    def write_clone(self, name, metadata, duplicate=False, link=False):
        path = self.root / f"{name}.cosi"
        content = json.dumps(metadata).encode()
        with tarfile.open(path, "w") as archive:
            member = tarfile.TarInfo("metadata.json")
            member.size = len(content)
            if link:
                member.type = tarfile.SYMTYPE
                member.linkname = "/foreign"
                archive.addfile(member)
            else:
                archive.addfile(member, io.BytesIO(content))
            if duplicate:
                archive.addfile(member, io.BytesIO(content))
        return path

    def pair(self, second=None):
        if second is None:
            second = copy.deepcopy(self.metadata)
            second["images"] = [{"fsUuid": "second-root"}, {"fsUuid": "second-esp"}]
        return [
            self.write_clone("first", self.metadata),
            self.write_clone("second", second),
        ]

    def test_distinct_real_clones_preserve_exact_package_cohort(self):
        result = cohort.verify_clones(self.pair(), "1.2.3", "dev.42")
        self.assertEqual(len(result), 2)

    def test_derived_installer_preserves_source_and_uses_only_base_policy_cohort(self):
        source = cohort.ROOT / "tests/images/trident-installer/base/baseimg.yaml"
        original = source.read_bytes()
        record = {
            "basePolicyAdmission": {"version": "base-policy"},
            "rpmVersion": "1.2.3",
            "rpmRelease": "dev.42",
        }
        destination = self.root / "derived"
        path = cohort.derive_policy_config("trident-installer", destination, record)
        config = yaml.safe_load(path.read_text())
        expected = yaml.safe_load(original)
        packages = expected["os"]["packages"]["install"]
        packages.remove("selinux-policy")
        packages.remove("selinux-policy-devel")
        self.assertEqual(config["os"], expected["os"])
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(
            config["scripts"]["postCustomization"][0],
            expected["scripts"]["postCustomization"][0],
        )
        query_step = config["scripts"]["finalizeCustomization"][-2]
        self.assertEqual(
            query_step,
            {
                "path": "files/installer-loop-diagnostics.sh",
                "interpreter": "/bin/bash",
                "arguments": ["query-contract", "installed"],
            },
        )
        self.assertEqual(
            (destination / query_step["path"]).read_bytes(),
            (source.parent / query_step["path"]).read_bytes(),
        )
        for key, phase in (
            ("postCustomization", "candidate"),
            ("finalizeCustomization", "final"),
        ):
            step = config["scripts"][key][-1]
            self.assertEqual(step["arguments"], [phase, "base-policy", "1.2.3-dev.42"])
            self.assertEqual(
                (destination / step["path"]).read_bytes(),
                (
                    cohort.ROOT / "scripts/cloud-agent/image-policy-admission.sh"
                ).read_bytes(),
            )
        manifest = record["derivedConfigs"]["trident-installer"]
        self.assertEqual(
            manifest["sourceRecipeSha256"], cohort.functional.digest(source)
        )
        for name, digest in manifest["files"].items():
            self.assertEqual(digest, cohort.functional.digest(destination / name))

    def test_derived_clone_has_no_installer_audit_contract(self):
        source = cohort.ROOT / "tests/images/trident-testimage/base/baseimg.yaml"
        original = source.read_bytes()
        record = {
            "basePolicyAdmission": {"version": "base-policy"},
            "rpmVersion": "1.2.3",
            "rpmRelease": "dev.42",
        }
        config = yaml.safe_load(
            cohort.derive_policy_config(
                "trident-testimage", self.root / "clone-derived", record
            ).read_text()
        )
        expected = yaml.safe_load(original)
        self.assertEqual(config["os"], expected["os"])
        self.assertEqual(source.read_bytes(), original)
        for steps in config["scripts"].values():
            self.assertTrue(
                all("query-contract" not in step.get("arguments", []) for step in steps)
            )

    def test_base_policy_probe_failure_retains_exact_admission_inputs(self):
        record = {"inputs": {"customizer": "pinned-mic", "baseSha256": "base-sha"}}

        def fail(*args, **kwargs):
            config = yaml.safe_load(
                Path(args[args.index("--config-file") + 1]).read_text()
            )
            self.assertNotIn("os", config)
            self.assertEqual(
                [step["arguments"] for step in config["scripts"]["postCustomization"]],
                [["query-contract", "stock"], ["base"]],
            )
            query_script = (
                Path(args[args.index("--config-file") + 1]).parent
                / config["scripts"]["postCustomization"][0]["path"]
            )
            self.assertEqual(
                query_script.read_bytes(),
                (
                    cohort.ROOT
                    / "tests/images/trident-installer/base/files/installer-loop-diagnostics.sh"
                ).read_bytes(),
            )
            self.assertEqual(
                record["basePolicyAdmission"]["queryScriptSha256"],
                cohort.functional.digest(query_script),
            )
            raise subprocess.CalledProcessError(23, args)

        with (
            mock.patch.object(cohort.functional, "command", side_effect=fail),
            mock.patch.object(
                cohort,
                "prepare_formatter_fixture",
                return_value={
                    "status": "not-qualified",
                    "reason": "existing-compiler-or-header-unavailable",
                    "loadedNullAcceptance": False,
                },
            ),
        ):
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                cohort.qualify_base_policy(
                    self.root / "cohort",
                    record,
                    lambda: cohort.save_record(self.root, record),
                )
        saved = json.loads((self.root / "cohort.json").read_text())
        self.assertEqual(failure.exception.returncode, 23)
        self.assertEqual(saved["basePolicyAdmission"]["status"], "failed")
        self.assertEqual(saved["basePolicyAdmission"]["baseSha256"], "base-sha")
        self.assertNotIn("version", saved["basePolicyAdmission"])
        self.assertEqual(
            saved["basePolicyAdmission"]["formatterContract"]["status"],
            "not-qualified",
        )

    def test_missing_optional_formatter_compiler_preserves_capture_only_status(self):
        with mock.patch.object(cohort.shutil, "which", return_value=None):
            result = cohort.prepare_formatter_fixture(self.root)
        self.assertEqual(result["status"], "not-qualified")
        self.assertEqual(result["reason"], "existing-compiler-or-header-unavailable")
        self.assertFalse(result["loadedNullAcceptance"])
        self.assertNotIn("shimSha256", result)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_unreadable_optional_formatter_header_stays_unqualified(self):
        digest = cohort.functional.digest
        compiler = self.root / "cc"
        compiler.write_bytes(b"fixture compiler, never executed")

        def unavailable_header(path):
            if Path(path).name == "selinux.h":
                raise PermissionError(13, "fixture header is unreadable")
            return digest(path)

        for failure in ("predicate", "digest"):
            with (
                self.subTest(failure=failure),
                mock.patch.object(cohort.shutil, "which", return_value=str(compiler)),
                mock.patch.object(
                    cohort.Path,
                    "is_file",
                    return_value=True,
                    side_effect=(
                        PermissionError(13, "fixture header predicate failed")
                        if failure == "predicate"
                        else None
                    ),
                ),
                mock.patch.object(
                    cohort.functional, "digest", side_effect=unavailable_header
                ),
            ):
                result = cohort.prepare_formatter_fixture(self.root)
                self.assertEqual(result["status"], "not-qualified")
                self.assertEqual(result["reason"], "compiler-or-header-unavailable")
                self.assertEqual(result["errno"], 13)
                self.assertFalse(result["loadedNullAcceptance"])
                self.assertNotIn("shimSha256", result)

    def test_optional_formatter_failure_preserves_stock_and_capture_only_contracts(
        self,
    ):
        for marker, reason in (
            (
                '{"status":"not-qualified","exitCode":3,"scope":"formatter-only-injected-decisions"}',
                None,
            ),
            ('{"status":"passed","exitCode":3}', "invalid-native-result"),
            ("{invalid}", "invalid-native-result"),
            ("", "missing-or-duplicate-native-result"),
        ):
            with self.subTest(marker=marker):
                parent = self.root / str(len(list(self.root.iterdir())))
                parent.mkdir()
                record = {
                    "inputs": {"customizer": "pinned-mic", "baseSha256": "base-sha"}
                }

                def image(*args, **kwargs):
                    self.assertTrue(kwargs["capture"])
                    destination = Path(args[args.index("--output-dir") + 1])
                    (destination / "trident-container-testimage.cosi").write_bytes(
                        b"fixture image, not a native image"
                    )
                    return "formatter-contract-result: " + marker + "\n"

                formatter = {
                    "status": "compiled-not-qualified",
                    "scope": "formatter-only-injected-decisions",
                    "loadedNullAcceptance": False,
                }
                with (
                    mock.patch.object(
                        cohort, "prepare_formatter_fixture", return_value=formatter
                    ),
                    mock.patch.object(cohort.functional, "command", side_effect=image),
                    mock.patch.object(
                        cohort,
                        "parse_cosi_metadata",
                        return_value={
                            "osPackages": [
                                {
                                    "name": "selinux-policy",
                                    "version": "base",
                                    "release": "policy",
                                }
                            ]
                        },
                    ),
                ):
                    cohort.qualify_base_policy(parent / "output", record, lambda: None)
                admission = record["basePolicyAdmission"]
                self.assertEqual(admission["status"], "passed")
                self.assertEqual(
                    admission["formatterContract"]["status"], "not-qualified"
                )
                self.assertFalse(admission["formatterContract"]["loadedNullAcceptance"])
                if reason:
                    self.assertEqual(admission["formatterContract"]["reason"], reason)
                else:
                    self.assertEqual(admission["formatterContract"]["exitCode"], 3)

    def test_rejects_cloned_filesystem_identity(self):
        with self.assertRaisesRegex(RuntimeError, "share filesystem UUIDs"):
            cohort.verify_clones(self.pair(self.metadata), "1.2.3", "dev.42")

    def image_build_command(self, first, second):
        def build(*args, **kwargs):
            name = args[args.index("build") + 1]
            destination = Path(args[args.index("--output-dir") + 1])
            destination.mkdir(parents=True)
            if name == "trident-installer":
                (destination / f"{name}.iso").write_bytes(b"installer")
            else:
                self.assertIn("--serial-clones", args)
                for index, metadata in enumerate((first, second)):
                    self.write_clone(f"clone{index}", metadata).rename(
                        destination / f"{name}_{index}.cosi"
                    )

        return build

    def test_failed_clone_validation_retains_raw_metadata_and_exact_duplicates(self):
        second = copy.deepcopy(self.metadata)
        second["images"][0]["fsUuid"] = "second-root"
        record = {
            "inputs": {"customizer": "pinned-mic", "baseSha256": "pinned-base"},
            "rpmVersion": "1.2.3",
            "basePolicyAdmission": {"version": "test-base-policy"},
            "rpmRelease": "dev.42",
            "rpmSha256": {"candidate.rpm": "candidate-hash"},
            "images": {},
        }
        with mock.patch.object(
            cohort.functional,
            "command",
            side_effect=self.image_build_command(self.metadata, second),
        ):
            with self.assertRaisesRegex(RuntimeError, "first-esp"):
                cohort.build_images(
                    self.root / "cohort",
                    record,
                    lambda: cohort.save_record(self.root, record),
                )
        saved = json.loads((self.root / "cohort.json").read_text())
        self.assertEqual(saved["cloneMetadata"], [self.metadata, second])
        self.assertEqual(saved["inputs"], record["inputs"])
        self.assertEqual(saved["rpmSha256"], record["rpmSha256"])
        self.assertEqual(
            saved["duplicateFilesystemIdentities"],
            [
                {
                    "cloneIndex": index,
                    "mountPoint": "/boot/efi",
                    "fsType": "vfat",
                    "fsUuid": "first-esp",
                }
                for index in (0, 1)
            ],
        )
        self.assertEqual(len(saved["images"]["trident-testimage"]), 2)

    def test_missing_or_empty_uuid_retains_both_parsed_clone_records(self):
        for index, (clone_index, value) in enumerate(
            ((0, None), (1, None), (0, ""), (1, ""))
        ):
            with self.subTest(clone=clone_index, value=value):
                reports = self.root / str(index)
                reports.mkdir()
                first = copy.deepcopy(self.metadata)
                second = copy.deepcopy(self.metadata)
                clone = (first, second)[clone_index]
                if value is None:
                    clone["images"][0].pop("fsUuid")
                else:
                    clone["images"][0]["fsUuid"] = value
                record = {
                    "inputs": {"customizer": "pinned"},
                    "rpmVersion": "1.2.3",
                    "basePolicyAdmission": {"version": "test-base-policy"},
                    "rpmRelease": "dev.42",
                    "images": {},
                }
                with mock.patch.object(
                    cohort.functional,
                    "command",
                    side_effect=self.image_build_command(first, second),
                ):
                    with self.assertRaisesRegex(RuntimeError, "filesystem identities"):
                        cohort.build_images(
                            reports / "cohort",
                            record,
                            lambda: cohort.save_record(reports, record),
                        )
                saved = json.loads((reports / "cohort.json").read_text())
                self.assertEqual(saved["cloneMetadata"], [first, second])
                self.assertEqual(saved["status"], "images-building")

    def test_atomic_record_failure_preserves_previous_manifest(self):
        cohort.save_record(self.root, {"status": "previous"})
        with mock.patch.object(Path, "replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                cohort.save_record(self.root, {"status": "new"})
        self.assertEqual(
            json.loads((self.root / "cohort.json").read_text()), {"status": "previous"}
        )
        self.assertEqual(list(self.root.glob(".cohort-*")), [])

    def test_serial_clone_calls_are_ordered_and_share_ca_without_changing_default(self):
        with mock.patch.object(
            sys, "path", [str(cohort.ROOT / "tests/images"), *sys.path]
        ):
            builder = importlib.import_module("builder.builder")

        class Image:
            name = "fixture"

            def set_suffix(self, suffix):
                self.suffix = suffix

        ca = self.root / "shared-ca"
        for serial in (False, True):
            with self.subTest(serial=serial):
                state = {"active": 0, "peak": 0, "calls": []}
                lock = threading.Lock()
                barrier = threading.Barrier(2)

                def build(*args):
                    with lock:
                        state["active"] += 1
                        state["peak"] = max(state["peak"], state["active"])
                        state["calls"].append(args[1].suffix)
                    self.assertEqual(args[-1], ca)
                    if not serial:
                        barrier.wait(timeout=5)
                    with lock:
                        state["active"] -= 1
                    return args[1].suffix

                with mock.patch.object(builder, "build_one", side_effect=build):
                    result = builder.build_clones(
                        "pinned-mic",
                        Image(),
                        self.root,
                        2,
                        ca_nss_key_db=ca,
                        **({"serial_clones": True} if serial else {}),
                    )
                self.assertEqual(result, ["0", "1"])
                self.assertEqual(state["peak"], 1 if serial else 2)
                if serial:
                    self.assertEqual(state["calls"], ["0", "1"])

    def test_rejects_wrong_candidate_even_when_clones_agree(self):
        with self.assertRaisesRegex(RuntimeError, "exact candidate"):
            cohort.verify_clones(self.pair(), "1.2.3", "dev.41")

    def test_rejects_variant_and_package_drift(self):
        for field in ("osRelease", "osPackages"):
            with self.subTest(field=field):
                second = copy.deepcopy(self.metadata)
                second["images"] = [{"fsUuid": "second-root"}]
                if field == "osRelease":
                    second[field]["VARIANT_ID"] = "azurecontainerlinux"
                else:
                    second[field][0]["release"] = "dev.41"
                with self.assertRaisesRegex(RuntimeError, "different"):
                    cohort.verify_clones(self.pair(second), "1.2.3", "dev.42")

    def test_rejects_missing_duplicate_and_linked_metadata(self):
        for duplicate, link in ((True, False), (False, True)):
            with self.subTest(duplicate=duplicate, link=link):
                path = self.write_clone("invalid", self.metadata, duplicate, link)
                with self.assertRaisesRegex(RuntimeError, "regular COSI metadata"):
                    cohort.read_cosi_metadata(path)
        missing = copy.deepcopy(self.metadata)
        missing["images"][0].pop("fsUuid")
        with self.assertRaisesRegex(RuntimeError, "filesystem identities"):
            cohort.read_cosi_metadata(self.write_clone("missing", missing))

    def test_container_cleanup_requires_exact_owned_identity_or_output(self):
        output = Path("/mnt/storage/trident-e2e-42-1/cohort")
        record = {
            "builderImage": "builder:42-1",
            "builderContainerName": "builder-42-1",
            "packagerImage": "packager:42-1",
            "packagingContainer": "owned-id",
            "inputs": {"customizer": "mic@sha256:pinned"},
        }
        builder = {"Config": {"Image": "builder:42-1"}, "Name": "/builder-42-1"}
        self.assertTrue(cohort.owned_container(builder, record, output))
        builder["Name"] = "/foreign"
        self.assertFalse(cohort.owned_container(builder, record, output))
        packager = {"Config": {"Image": "packager:42-1"}, "Id": "foreign-id"}
        self.assertFalse(cohort.owned_container(packager, record, output))
        customizer = {
            "Config": {
                "Image": "mic@sha256:pinned",
                "Cmd": [
                    "--output-image-file",
                    "/host/mnt/storage/trident-e2e-42-1/cohort/trident-installer/trident-installer.iso",
                ],
            }
        }
        self.assertTrue(cohort.owned_container(customizer, record, output))
        customizer["Config"]["Cmd"][
            -1
        ] = "/host/mnt/storage/foreign/trident-installer.iso"
        self.assertFalse(cohort.owned_container(customizer, record, output))

    def test_interrupted_stock_policy_probe_is_owned_and_removed(self):
        output = Path("/mnt/storage/trident-e2e-42-1/cohort")
        identity = "b" * 64
        record = {"inputs": {"customizer": "mic@sha256:pinned"}}
        probe = {
            "Id": identity,
            "Config": {
                "Image": "mic@sha256:pinned",
                "Cmd": [
                    "--output-image-file",
                    "/host/mnt/storage/trident-e2e-42-1/policy-baseline/trident-container-testimage.cosi",
                ],
            },
            "State": {"Running": True},
        }
        self.assertTrue(cohort.owned_container(probe, record, output))
        with (
            mock.patch.object(
                cohort, "container_ids", side_effect=[[identity], [identity], []]
            ),
            mock.patch.object(
                cohort.functional, "command", return_value=json.dumps([probe])
            ) as command,
        ):
            cohort.cleanup_containers(record, output)
        self.assertEqual(record["containerCleanup"], "passed")
        self.assertEqual(
            command.call_args_list,
            [
                mock.call("docker", "inspect", identity, capture=True),
                mock.call("docker", "stop", "--time", "600", identity),
                mock.call("docker", "rm", "--", identity),
            ],
        )
        probe["Config"]["Cmd"][
            -1
        ] = "/host/mnt/storage/foreign/policy-baseline/trident-container-testimage.cosi"
        self.assertFalse(cohort.owned_container(probe, record, output))

    def test_foreign_container_is_rejected_before_any_teardown(self):
        identity = "a" * 64
        foreign = {"Id": identity, "Config": {"Image": "foreign"}}
        with (
            mock.patch.object(cohort, "container_ids", return_value=[identity]),
            mock.patch.object(
                cohort.functional, "command", return_value=json.dumps([foreign])
            ) as command,
        ):
            with self.assertRaisesRegex(RuntimeError, "refusing cohort teardown"):
                cohort.cleanup_containers({}, self.root)
            command.assert_called_once_with("docker", "inspect", identity, capture=True)

    def test_context_probe_cleanup_requires_created_id_name_and_image(self):
        record = {
            "contextProbeImage": "context:42-1",
            "contextProbeName": "context-42-1",
            "contextProbeContainer": "owned-id",
        }
        original = {
            "Config": {"Image": "context:42-1"},
            "Name": "/context-42-1",
            "Id": "owned-id",
        }
        self.assertTrue(cohort.owned_container(original, record, self.root))
        for field in ("Name", "Id", "Image"):
            foreign = copy.deepcopy(original)
            if field == "Image":
                foreign["Config"]["Image"] = "foreign"
            else:
                foreign[field] = "foreign"
            self.assertFalse(cohort.owned_container(foreign, record, self.root))

    def test_candidate_rpm_repository_must_be_fresh(self):
        repository = self.root / "RPMS"
        with mock.patch.object(cohort, "Path", return_value=repository):
            cohort.require_fresh_rpm_repository()
            repository.mkdir()
            (repository / "stale-higher-version.rpm").write_bytes(b"stale")
            with self.assertRaisesRegex(RuntimeError, "pre-existing"):
                cohort.require_fresh_rpm_repository()
            self.assertEqual(
                (repository / "stale-higher-version.rpm").read_bytes(), b"stale"
            )

    def test_image_identity_rejects_invalid_ids_and_layers(self):
        identity = "sha256:" + "a" * 64
        for image_id, layers in (
            ("foreign", [identity]),
            (identity, []),
            (identity, {"layers": [identity]}),
            (identity, ["foreign"]),
        ):
            with (
                self.subTest(image_id=image_id, layers=layers),
                mock.patch.object(
                    cohort.functional,
                    "command",
                    side_effect=[image_id, json.dumps(layers)],
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "Invalid Docker image"):
                    cohort.image_identity("candidate")

    def test_builder_identity_rejects_missing_and_mismatched_labels(self):
        expected = {"io.trident.source-revision": "a" * 40}
        for labels in (None, {}, {"io.trident.source-revision": "b" * 40}):
            with (
                self.subTest(labels=labels),
                mock.patch.object(
                    cohort,
                    "image_identity",
                    return_value={
                        "id": "sha256:" + "c" * 64,
                        "layers": ["sha256:" + "d" * 64],
                        "labels": labels,
                    },
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "provenance labels"):
                    cohort.builder_identity("candidate", expected)

    def test_primary_failure_and_cancellation_survive_cleanup_failure(self):
        for failure, expected in (
            (cohort.subprocess.CalledProcessError(42, ["build"]), 42),
            (SystemExit(143), 143),
        ):
            with (
                self.subTest(expected=expected),
                mock.patch(
                    "sys.argv",
                    [
                        "cohort",
                        "--reports",
                        str(self.root),
                        "--output",
                        str(self.root / "cohort"),
                    ],
                ),
                mock.patch.object(cohort.os, "chdir"),
                mock.patch.object(cohort, "validate_owned_paths"),
                mock.patch.object(cohort, "container_ids", return_value=[]),
                mock.patch.object(cohort.signal, "signal"),
                mock.patch.object(cohort, "build", side_effect=failure),
                mock.patch.object(
                    cohort,
                    "cleanup_containers",
                    side_effect=RuntimeError("cleanup failed"),
                ),
                redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as raised:
                    cohort.main()
                self.assertEqual(raised.exception.code, expected)
                record = json.loads((self.root / "cohort.json").read_text())
                self.assertEqual(record["exitCode"], expected)
                self.assertEqual(record["containerCleanup"], "failed")

    def test_packaging_copy_failure_is_not_replaced_by_container_removal(self):
        identity = "c" * 64
        for failure, expected in (
            (cohort.subprocess.CalledProcessError(42, ["docker", "cp"]), 42),
            (SystemExit(143), 143),
        ):

            def command(*args, **kwargs):
                if args[:3] == ("git", "rev-parse", "HEAD"):
                    return "a" * 40
                if args[:2] == ("git", "status"):
                    return ""
                if args[:3] == ("docker", "image", "inspect"):
                    if args[-1] == "{{.Id}}":
                        return "sha256:" + "d" * 64
                    if args[-1] == "{{json .RootFS.Layers}}":
                        layers = ["sha256:" + "e" * 64]
                        if args[3].startswith("trident-b3-"):
                            layers.append("sha256:" + "f" * 64)
                        if args[3].startswith("trident-b3-packager:"):
                            layers.append("sha256:" + "a" * 64)
                        return json.dumps(layers)
                    if args[-1] == "{{json .Config.Labels}}":
                        labels = {}
                        if args[3].startswith("trident-b3-"):
                            labels = {
                                "io.trident.source-revision": "a" * 40,
                                "io.trident.context-ignore-sha256": "sha256",
                                "io.trident.toolchain-recipe-sha256": "sha256",
                                "io.trident.toolchain-base": (
                                    cohort.CORE + "@sha256:" + "b" * 64
                                ),
                            }
                        return json.dumps(labels)
                    return json.dumps([cohort.CORE + "@sha256:" + "b" * 64])
                if args[:2] == ("python3", "scripts/get-version.py"):
                    return "1.2.3"
                if args[:2] == ("docker", "create"):
                    return identity
                if args[:2] == ("docker", "cp"):
                    raise failure
                if args[:2] == ("docker", "inspect"):
                    return json.dumps(
                        [
                            {
                                "Id": identity,
                                "Config": {"Image": "trident-b3-packager:42-1"},
                                "State": {"Running": False},
                            }
                        ]
                    )
                if args[:2] == ("docker", "rm"):
                    raise cohort.subprocess.CalledProcessError(77, args)
                return ""

            with (
                self.subTest(expected=expected),
                mock.patch.object(cohort, "verify_build_context"),
                mock.patch.dict(
                    cohort.os.environ,
                    {
                        "GITHUB_RUN_ID": "42",
                        "GITHUB_RUN_ATTEMPT": "1",
                    },
                ),
                mock.patch(
                    "sys.argv",
                    [
                        "cohort",
                        "--reports",
                        str(self.root),
                        "--output",
                        str(self.root / f"cohort-{expected}"),
                    ],
                ),
                mock.patch.object(cohort.os, "chdir"),
                mock.patch.object(cohort, "validate_owned_paths"),
                mock.patch.object(cohort, "require_fresh_rpm_repository"),
                mock.patch.object(
                    cohort, "container_ids", side_effect=[[], [identity], [identity]]
                ),
                mock.patch.object(cohort.signal, "signal"),
                mock.patch.object(
                    cohort.functional, "command", side_effect=command
                ) as commands,
                mock.patch.object(cohort.functional, "digest", return_value="sha256"),
                mock.patch.object(
                    cohort.functional,
                    "prepare_image_inputs",
                    return_value={"customizer": "mic@sha256:pinned"},
                ),
                mock.patch.object(cohort, "qualify_base_policy"),
                redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as raised:
                    cohort.main()
                self.assertEqual(raised.exception.code, expected)
                record = json.loads((self.root / "cohort.json").read_text())
                self.assertEqual(record["exitCode"], expected)
                self.assertEqual(record["containerCleanup"], "failed")
                packaging = next(
                    call.args
                    for call in commands.call_args_list
                    if call.args[:2] == ("docker", "build")
                )
                self.assertIn("AZL_IMAGE=trident-b3-builder:42-1", packaging)
                self.assertEqual(record["packagingBase"], record["builderImage"])
                layers = record["builderImageIdentity"]["layers"]
                self.assertEqual(
                    record["packagerImageIdentity"]["layers"][: len(layers)], layers
                )

    def test_image_phase_revalidates_same_run_source_and_rpm_inventory(self):
        rpms = self.root / "RPMS"
        rpms.mkdir()
        rpm = rpms / "candidate.rpm"
        rpm.write_bytes(b"candidate")
        output = self.root / "output"
        output.mkdir()
        original = {
            "candidate": "a" * 40,
            "runId": "42",
            "runAttempt": "1",
            "status": "rpms-built",
            "exitCode": 0,
            "containerCleanup": "passed",
            "images": {},
            "recipes": {"recipe.yaml": "recorded"},
            "rpmSha256": {str(rpm): "recorded"},
            "binaries": {"trident": "recorded"},
            "inputs": {"baseSha256": "recorded"},
            "basePolicyAdmission": {"status": "passed", "baseSha256": "recorded"},
        }
        for mutation in ("none", "run", "candidate", "hash", "extra-rpm"):
            with self.subTest(mutation=mutation):
                previous = copy.deepcopy(original)
                if mutation == "run":
                    previous["runAttempt"] = "2"
                if mutation == "candidate":
                    previous["candidate"] = "b" * 40
                if mutation == "hash":
                    previous["rpmSha256"][str(rpm)] = "changed"
                extra = rpms / "unexpected.rpm"
                if mutation == "extra-rpm":
                    extra.write_bytes(b"unexpected")
                (self.root / "cohort.json").write_text(json.dumps(previous))
                with (
                    mock.patch.dict(
                        cohort.os.environ,
                        {"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1"},
                    ),
                    mock.patch.object(
                        cohort.functional, "command", side_effect=["a" * 40, ""]
                    ),
                    mock.patch.object(
                        cohort.functional, "digest", return_value="recorded"
                    ),
                    mock.patch.object(
                        cohort,
                        "Path",
                        side_effect=lambda path: (
                            rpms if path == "bin/RPMS" else Path(path)
                        ),
                    ),
                    mock.patch.object(cohort, "build_images") as images,
                ):
                    if mutation == "none":
                        record = {}
                        cohort.build(self.root, output, record, phase="images")
                        images.assert_called_once()
                        self.assertEqual(record["candidate"], original["candidate"])
                    else:
                        with self.assertRaises(RuntimeError):
                            cohort.build(self.root, output, {}, phase="images")
                        images.assert_not_called()
                if extra.exists():
                    extra.unlink()


class PolicyAdmissionTests(unittest.TestCase):
    def test_native_optional_formatter_header_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            result = cohort.prepare_formatter_fixture(Path(directory))
            print("formatter-fixture-preflight: " + json.dumps(result, sort_keys=True))
            self.assertFalse(result["loadedNullAcceptance"])
            self.assertIn(result["status"], ("not-qualified", "compiled-not-qualified"))
            if result["status"] == "compiled-not-qualified":
                self.assertTrue(
                    (Path(directory) / "formatter-decision-fixture.so").is_file()
                )
                self.assertEqual(
                    result["publicABI"],
                    "libselinux-3.6-av-decision-24-byte-class16-vector32",
                )
            else:
                self.assertIn("reason", result)
                self.assertNotIn("shimSha256", result)

    def diagnostic_functions(self):
        return (
            (
                cohort.ROOT
                / "tests/images/trident-installer/base/files/installer-loop-diagnostics.sh"
            )
            .read_text()
            .split('case "${1:-}" in')[0]
        )

    def test_native_path_observation_redacts_other_environment_and_unsafe_path(self):
        for path, expected, output in (
            ("/usr/bin:/bin", 0, "/usr/bin:/bin"),
            ("", 0, "empty"),
            ("/usr/bin:/FAKE_SECRET_DIRECTORY", 1, ""),
            ("/usr/bin:/" + "x" * 1024, 1, ""),
        ):
            with self.subTest(path=path[:40]):
                result = subprocess.run(
                    [
                        "/usr/bin/bash",
                        "-c",
                        self.diagnostic_functions()
                        + '\nawk() { /usr/bin/awk "$@"; }\nprocess_path "$$"',
                    ],
                    capture_output=True,
                    text=True,
                    env={
                        **os.environ,
                        "PATH": path,
                        "OTHER_ENV": "FAKE_SECRET_OTHER_ENV",
                    },
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stdout.strip(), output)
                self.assertNotIn("FAKE_SECRET", result.stdout + result.stderr)

    def test_native_repart_observation_requires_stable_owned_process_identity(self):
        functions = (
            self.diagnostic_functions()
            .replace("/usr/bin/trident", "/usr/bin/bash")
            .replace("/usr/bin/systemd-repart", "/usr/bin/sleep")
            .replace("attempt<3000", "attempt<3")
        )
        setup = """
pid=$$
start="$(process_start "$pid")"
tr() { printf 'system_u:system_r:trident_t:s0'; }
timeout() { shift; "$@"; }
systemctl() { echo "$pid"; }
helper_file() { return 0; }
helper_policy() { return 0; }
"""
        child = """
/usr/bin/sleep 5 &
child=$!
trap 'kill "$child" 2>/dev/null || true; wait "$child" 2>/dev/null || true' EXIT
child_start="$(process_start "$child")"
"""
        for name, scenario, expected in (
            ("stable", child + 'observe_repart "$pid" "$start"', 0),
            ("missing", 'observe_repart 999999999 "$start"', 1),
            ("no helper", 'observe_repart "$pid" "$start"', 1),
            (
                "raced child",
                child
                + """
process_start() {
    if [[ "$1" == "$child" ]]; then echo "$((child_start+1))"; else echo "$start"; fi
}
observe_repart "$pid" "$start"
""",
                1,
            ),
        ):
            with self.subTest(name=name):
                result = subprocess.run(
                    ["bash", "-c", functions + setup + scenario],
                    env={**os.environ, "PATH": "/usr/bin:/bin"},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(
                    result.returncode, expected, result.stdout + result.stderr
                )
                self.assertEqual(
                    "LOOP_DIAG helper-repart:" in result.stdout, expected == 0
                )

    def test_native_repart_short_lived_capture_and_lost_child_are_bounded(self):
        functions = (
            self.diagnostic_functions()
            .replace("/usr/bin/trident", "/usr/bin/bash")
            .replace("/usr/bin/systemd-repart", "/usr/bin/sleep")
            .replace("attempt<3000", "attempt<3")
        )
        for duration, before, slow, expected in (
            ("5", "", "", 0),
            ("0.076", "", "", None),
            ("0.076", 'wait "$child"', "", 1),
            ("0.076", "", "/usr/bin/sleep 0.2;", None),
        ):
            with self.subTest(duration=duration, before=before, slow=bool(slow)):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        functions
                        + """
pid=$$
start="$(process_start "$pid")"
tr() { printf 'system_u:system_r:trident_t:s0'; }
timeout() { shift; "$@"; }
helper_file() { return 0; }
helper_policy() { return 0; }
printf 'fixture-bash: %s\\n' "$BASH_VERSION"
systemctl() { """
                        + slow
                        + """ echo "$pid"; }
/usr/bin/sleep """
                        + duration
                        + """ &
child=$!
"""
                        + before
                        + """
if child_start="$(process_start "$child")"; then
    echo 'fixture-start-identity: available'
else
    child_start=unavailable
    echo 'fixture-start-identity: unavailable'
fi
"""
                        + (
                            """
for ((attempt=0; attempt<100; attempt++)); do
    [[ "$(readlink "/proc/$child/exe")" == /usr/bin/sleep ]] && break
    /usr/bin/sleep 0.005
done
[[ "$(readlink "/proc/$child/exe")" == /usr/bin/sleep ]] || exit 2
"""
                            if duration == "5"
                            else ""
                        )
                        + """
status=0
observe_repart "$pid" "$start" || status=$?
wait "$child"
if [[ "$status" == 0 ]]; then
    echo "fixture-owned-child: $child start: $child_start parent: $pid start: $start"
    printf 'fixture-exe-file: %s\\n' "$(stat -Lc '%d %i' /usr/bin/sleep)"
fi
exit "$status"
""",
                    ],
                    env={**os.environ, "PATH": "/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                if expected is None:
                    self.assertIn(
                        result.returncode, (0, 1), result.stdout + result.stderr
                    )
                else:
                    self.assertEqual(
                        result.returncode, expected, result.stdout + result.stderr
                    )
                if result.returncode == 0:
                    identity = re.search(
                        r"^fixture-owned-child: ([0-9]+) start: ([0-9]+) parent: ([0-9]+) start: ([0-9]+)$",
                        result.stdout,
                        re.MULTILINE,
                    )
                    self.assertIsNotNone(identity, result.stdout)
                    child, child_start, parent, parent_start = identity.groups()
                    self.assertIn(
                        f"LOOP_DIAG helper-repart: pid: {child} start-time: {child_start} parent-pid: {parent} parent-start: {parent_start} context:",
                        result.stdout,
                    )
                    executable = re.search(
                        r"^fixture-exe-file: ([0-9]+ [0-9]+)$",
                        result.stdout,
                        re.MULTILINE,
                    )
                    self.assertIsNotNone(executable, result.stdout)
                    self.assertIn(
                        f"LOOP_DIAG helper-exe-file: pid={child} start={child_start} identity={executable[1]}",
                        result.stdout,
                    )
                else:
                    self.assertRegex(
                        result.stdout, r"helper-repart-failure: reason=(not-seen|raced)"
                    )
                    self.assertNotIn("LOOP_DIAG helper-repart:", result.stdout)
                    if before:
                        self.assertIn(
                            "fixture-start-identity: unavailable", result.stdout
                        )
                version = re.search(
                    r"^fixture-bash: (\S+)$", result.stdout, re.MULTILINE
                )
                self.assertIsNotNone(version, result.stdout)
                print(
                    f"native-repart-fixture: bash={version[1]} requested-sleep={duration} "
                    f"already-exited={bool(before)} slow-query={bool(slow)} "
                    f"snapshot={result.returncode == 0} bounded=true metadata=fixture-only"
                )

    def test_native_computed_policy_parent_and_query_failures_are_explicit(self):
        functions = self.diagnostic_functions().replace(
            "/usr/bin/trident", "/usr/bin/bash"
        )
        setup = """
pid=$$
start="$(process_start "$pid")"
tr() { printf 'system_u:system_r:trident_t:s0'; }
timeout() { shift; "$@"; }
systemctl() { echo "$pid"; }
helper_file() { printf 'LOOP_DIAG helper-file: fixture name=%s\\n' "$1"; }
helper_policy() {
    helper_query /usr/bin/bash -c 'exit "$1"' fixture "$FAIL_QUERY" || return
    if [[ "$LOSE_PARENT" == 1 ]]; then echo changed > "$PARENT_MARKER"; fi
    echo 'LOOP_DIAG helper-expected-transition: fixture only'
}
original_process_start="$(declare -f process_start)"
eval "${original_process_start/process_start/original_process_start}"
process_start() {
    if [[ -f "$PARENT_MARKER" ]]; then echo "$((start+1))"; else original_process_start "$@"; fi
}
if [[ "$MISSING_PARENT" == 1 ]]; then
    observe_computed_policy 999999999 "$start"
else
    observe_computed_policy "$pid" "$start"
fi
"""
        with tempfile.TemporaryDirectory() as directory:
            for query, raced, missing, expected in (
                ("0", "0", "0", 0),
                ("1", "0", "0", 1),
                ("0", "1", "0", 1),
                ("0", "0", "1", 1),
            ):
                with self.subTest(query=query, raced=raced, missing=missing):
                    marker = Path(directory) / f"{query}-{raced}-{missing}"
                    result = subprocess.run(
                        ["bash", "-c", functions + setup],
                        env={
                            **os.environ,
                            "PATH": "/usr/bin:/bin",
                            "FAIL_QUERY": query,
                            "LOSE_PARENT": raced,
                            "MISSING_PARENT": missing,
                            "PARENT_MARKER": str(marker),
                        },
                        capture_output=True,
                        text=True,
                        timeout=3,
                    )
                    self.assertEqual(
                        result.returncode, expected, result.stdout + result.stderr
                    )
                    self.assertEqual(
                        "computed-policy-observation: passed" in result.stdout,
                        expected == 0,
                    )
                    if query == "1":
                        self.assertIn(
                            "reason=query-failed stage=loaded-kernel", result.stdout
                        )
                        self.assertIn(
                            "computed-after-actual-trident-pid:", result.stdout
                        )
                        self.assertIn(
                            "computed-after-domain-observation: passed", result.stdout
                        )
                        self.assertIn(
                            "computed-policy-input-requalification: passed",
                            result.stdout,
                        )
                    if raced == "1":
                        self.assertIn("reason=raced stage=parent", result.stdout)
                    if missing == "1":
                        self.assertIn("reason=parent-exited", result.stdout)

    def test_native_helper_audit_preserves_query_status_and_bounds_redacted_records(
        self,
    ):
        record = (
            "type=AVC msg=audit(1.2:3): avc: denied { execute } for pid=42 "
            'comm="systemd-repart" name="mkswap" '
            "scontext=system_u:system_r:trident_t:s0 "
            "tcontext=system_u:object_r:fsadm_exec_t:s0 tclass=file permissive=0"
        )
        for query_status, content, stderr, expected in (
            (0, record + "\ntype=PROCTITLE proctitle=FAKE_SECRET\n", "", "passed"),
            (1, "", "", "passed"),
            (0, "", "", "failed"),
            (124, "", "", "failed"),
            (2, "", "", "failed"),
            (1, "", "FAKE_SECRET_UNEXPECTED_ERROR", "failed"),
            (1, "<no matches>\n", "", "failed"),
            (1, " \n", "", "failed"),
            (124, "<no matches>\n", "", "failed"),
            (1, record + "\n", "", "failed"),
            (0, (record + "\n") * 65, "", "failed"),
            (0, record + " scontext=" + "x" * 9000 + "\n", "", "failed"),
            (0, "FAKE_SECRET_UNEXPECTED_ERROR\n", "", "failed"),
        ):
            with self.subTest(query_status=query_status, expected=expected):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        self.diagnostic_functions()
                        + """
timeout() { shift; "$@"; }
ausearch() { printf '%s' "$AUDIT_INPUT"; printf '%s' "$AUDIT_STDERR" >&2; return "$QUERY_STATUS"; }
helper_audit systemd-repart
""",
                    ],
                    env={
                        **os.environ,
                        "PATH": "/usr/bin:/bin",
                        "QUERY_STATUS": str(query_status),
                        "AUDIT_INPUT": content,
                        "AUDIT_STDERR": stderr,
                    },
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"helper-audit: {expected}", result.stdout)
                self.assertNotIn("FAKE_SECRET", result.stdout)
                self.assertLessEqual(result.stdout.count("type=AVC"), 64)
                self.assertLess(len(result.stdout.encode()), 8500)
                if content == "" and stderr == "":
                    self.assertIn("shape=raw-empty bytes=0", result.stdout)

    def test_native_helper_file_requires_canonical_stable_executable_labels(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "helper"
            path.write_text("fixture")
            path.chmod(0o755)
            alias = Path(directory) / "alias"
            alias.symlink_to(path)
            setup = """
stat() {
    if [[ "$2" == %C ]]; then
        echo "$ACTUAL_CONTEXT"
    else
        command stat "$@"
    fi
}
matchpathcon() { echo 'system_u:object_r:fsadm_exec_t:s0'; }
helper_file mkswap "$HELPER_PATH"
"""
            for name, mode, context, helper in (
                ("valid", 0o755, "system_u:object_r:fsadm_exec_t:s0", str(path)),
                ("label", 0o755, "system_u:object_r:bin_t:s0", str(path)),
                ("mode", 0o644, "system_u:object_r:fsadm_exec_t:s0", str(path)),
                (
                    "absent",
                    0o755,
                    "system_u:object_r:fsadm_exec_t:s0",
                    str(path) + "-absent",
                ),
                (
                    "noncanonical",
                    0o755,
                    "system_u:object_r:fsadm_exec_t:s0",
                    str(alias),
                ),
            ):
                with self.subTest(name=name):
                    path.chmod(mode)
                    result = subprocess.run(
                        ["bash", "-c", self.diagnostic_functions() + setup],
                        env={
                            **os.environ,
                            "HELPER_PATH": helper,
                            "ACTUAL_CONTEXT": context,
                        },
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(
                        result.returncode == 0,
                        name == "valid",
                        result.stdout + result.stderr,
                    )
                    if name not in ("absent", "noncanonical"):
                        self.assertIn(f"path={helper} identity=", result.stdout)

    def test_native_query_contract_requires_audit_only_at_installed_boundary(self):
        for scope, expected in (
            ("stock", 0),
            ("installed", 1),
            ("", 1),
            ("invalid", 2),
        ):
            with self.subTest(scope=scope):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        self.diagnostic_functions()
                        + """
rpm() {
    if [[ "$*" == *audit* ]]; then echo 'package audit is not installed'; return 1; fi
    echo 'fixture metadata only'
}
query_contract $CONTRACT_SCOPE
""",
                    ],
                    env={**os.environ, "CONTRACT_SCOPE": scope},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(
                    result.returncode, expected, result.stdout + result.stderr
                )
                self.assertEqual(
                    "query-contract: passed" in result.stdout, scope == "stock"
                )
                self.assertNotIn("query-contract-audit: passed", result.stdout)
                if scope == "stock":
                    self.assertIn("query-contract-shell: passed", result.stdout)
                    self.assertIn("query-contract-audit: not-run", result.stdout)
                    self.assertNotIn("package audit is not installed", result.stdout)
                elif scope in ("", "installed"):
                    self.assertIn("package audit is not installed", result.stdout)

    def test_native_query_contract_rejects_newline_only_executable_output(self):
        with tempfile.TemporaryDirectory() as directory:
            query = Path(directory) / "ausearch"
            query.write_text('#!/usr/bin/bash\nprintf "%s" "$AUDIT_INPUT"\nexit 1\n')
            query.chmod(0o755)
            for output, expected in (("", 0), ("\n", 1), ("\n\n", 1), (" \n", 1)):
                with self.subTest(output=output):
                    result = subprocess.run(
                        [
                            "bash",
                            "-c",
                            self.diagnostic_functions()
                            + "\nrpm() { echo 'fixture metadata only'; }\nquery_contract",
                        ],
                        env={
                            **os.environ,
                            "PATH": directory + ":/usr/bin:/bin",
                            "AUDIT_INPUT": output,
                        },
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(
                        result.returncode, expected, result.stdout + result.stderr
                    )
                    self.assertEqual(
                        "query-contract: passed" in result.stdout, expected == 0
                    )
                    self.assertEqual(
                        "query-contract-audit: passed" in result.stdout, expected == 0
                    )

    def test_native_query_with_actual_executable_preserves_empty_and_error_shapes(self):
        for code, output, stderr, expected_output in (
            (0, "", "", ""),
            (1, "", "", ""),
            (2, "", "", ""),
            (7, "", "FAKE_SECRET_ERROR", "unexpected-query-stderr\n"),
            (1, "<no matches>\n", "", "<no matches>\n"),
        ):
            with self.subTest(code=code, output=output):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        self.diagnostic_functions()
                        + """
helper_query /usr/bin/bash -c 'printf "%s" "$QUERY_OUTPUT"; printf "%s" "$QUERY_STDERR" >&2; exit "$QUERY_STATUS"'
""",
                    ],
                    env={
                        **os.environ,
                        "QUERY_OUTPUT": output,
                        "QUERY_STDERR": stderr,
                        "QUERY_STATUS": str(code),
                    },
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assertEqual(result.stdout, expected_output)
                self.assertEqual(result.stderr, "")

    def test_native_query_drains_multiwrite_stderr_preserving_original_status(self):
        result = subprocess.run(
            [
                "bash",
                "-c",
                self.diagnostic_functions()
                + """
helper_query /usr/bin/bash -c '
    for ((i=0; i<10000; i++)); do
        printf "FAKE_SECRET_MULTIPLE_WRITES\\n" >&2 || exit 99
    done
    exit 7
'
""",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "unexpected-query-stderr\n")
        self.assertEqual(result.stderr, "")

    def test_native_loaded_transition_requires_successful_matching_output(self):
        for status, output, stderr, expected in (
            (0, "system_u:system_r:lvm_t:s0", "", 0),
            (0, "system_u:system_r:trident_t:s0", "", 1),
            (0, "FAKE_SECRET_INVALID_CONTEXT", "", 1),
            (3, "", "", 1),
            (0, "system_u:system_r:lvm_t:s0", "FAKE_SECRET_ERROR", 1),
        ):
            with self.subTest(status=status, output=output):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        self.diagnostic_functions()
                        + """
timeout() { shift; "$@"; }
selinuxexeccon() { printf '%s' "$QUERY_OUTPUT"; printf '%s' "$QUERY_STDERR" >&2; return "$QUERY_STATUS"; }
stat() { echo 'system_u:object_r:fsadm_exec_t:s0'; }
helper_access() { return 0; }
helper_policy system_u:system_r:trident_t:s0 system_u:system_r:lvm_t:s0
""",
                    ],
                    env={
                        **os.environ,
                        "QUERY_OUTPUT": output,
                        "QUERY_STDERR": stderr,
                        "QUERY_STATUS": str(status),
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    result.returncode, expected, result.stdout + result.stderr
                )
                self.assertNotIn("FAKE_SECRET", result.stdout + result.stderr)

    def test_native_loaded_access_queries_bound_output_and_preserve_failures(self):
        for status, output, stderr, expected in (
            (0, "allowed= { getattr open }\n", "", 0),
            (0, "allowed= { }\n", "", 0),
            (0, "allowed= null\n", "", 1),
            (0, "allowed= { 0x80000000 }\n", "", 1),
            (0, "allowed= { }\nauditdeny null\n", "", 1),
            (0, "allowed= { }\nallowed= { }\n", "", 1),
            (3, "allowed= { getattr }\n", "", 1),
            (124, "", "", 1),
            (0, "", "", 1),
            (0, "FAKE_SECRET_ERROR\n", "", 1),
            (0, "allowed= { }\n", "FAKE_SECRET_ERROR", 1),
            (0, "allowed= { " + "x" * 5000 + " }\n", "", 1),
        ):
            with self.subTest(status=status, output=output[:30]):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        self.diagnostic_functions()
                        + """
timeout() { shift; "$@"; }
compute_av() { printf '%s' "$QUERY_OUTPUT"; printf '%s' "$QUERY_STDERR" >&2; return "$QUERY_STATUS"; }
helper_access mkswap system_u:system_r:lvm_t:s0 system_u:object_r:fsadm_exec_t:s0 file
""",
                    ],
                    env={
                        **os.environ,
                        "QUERY_OUTPUT": output,
                        "QUERY_STATUS": str(status),
                        "QUERY_STDERR": stderr,
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    result.returncode, expected, result.stdout + result.stderr
                )
                self.assertIn(f"query-status={status}", result.stdout)
                self.assertNotIn("FAKE_SECRET", result.stdout + result.stderr)
                if output == "allowed= null\n":
                    self.assertIn(
                        "header=allowed= shape=null value=null", result.stdout
                    )
                    self.assertNotIn(
                        "helper-access: name=mkswap allowed=", result.stdout
                    )
                if "0x80000000" in output:
                    self.assertIn(
                        "shape=unsupported-hex value=unknown-bits:0x80000000",
                        result.stdout,
                    )
                self.assertLess(len(result.stdout.encode()), 4500)

    def test_native_observer_checks_process_start_service_pid_and_domain(self):
        script = (
            (
                cohort.ROOT
                / "tests/images/trident-installer/base/files/installer-loop-diagnostics.sh"
            )
            .read_text()
            .split('case "${1:-}" in')[0]
        )
        setup = """
pid=$$
start="$(process_start "$pid")"
counter="$1"
export EXPECTED_PID="$pid"
readlink() { echo /usr/bin/trident; }
tr() { printf 'system_u:system_r:trident_t:s0'; }
"""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            counter = directory / "counter"
            systemctl = directory / "systemctl"
            systemctl.write_text('#!/bin/bash\necho "$EXPECTED_PID"\n')
            systemctl.chmod(0o755)
            for name, scenario, expected in (
                ("stable", 'observe_trident "$pid" "$start"', 0),
                ("reused", 'observe_trident "$pid" "$((start+1))"', 1),
                ("disappeared", 'observe_trident 999999999 "$start"', 1),
                (
                    "changed while sampling",
                    """
process_start() {
    local count
    count="$(cat "$counter")"
    printf '%s' "$((count+1))" > "$counter"
    if [[ "$count" == 0 ]]; then echo "$start"; else echo "$((start+1))"; fi
}
observe_trident "$pid" "$start"
""",
                    1,
                ),
                (
                    "wrong main pid",
                    'export EXPECTED_PID="$((pid+1))"; observe_trident "$pid" "$start"',
                    1,
                ),
                (
                    "wrong domain",
                    'tr() { printf "system_u:system_r:initrc_t:s0"; }; observe_trident "$pid" "$start"',
                    1,
                ),
            ):
                with self.subTest(name=name):
                    counter.write_text("0")
                    result = subprocess.run(
                        [
                            "bash",
                            "-c",
                            script + setup + scenario,
                            "observer-test",
                            str(counter),
                        ],
                        text=True,
                        capture_output=True,
                        env={**os.environ, "PATH": f"{directory}:/usr/bin:/bin"},
                    )
                    self.assertEqual(
                        result.returncode, expected, result.stdout + result.stderr
                    )
                    if expected:
                        self.assertNotIn("domain-observation: passed", result.stdout)
                    else:
                        self.assertIn("domain-observation: passed", result.stdout)

    def test_config_override_resets_cache_without_mutating_image_definition(self):
        with mock.patch.object(
            sys, "path", [str(cohort.ROOT / "tests/images"), *sys.path]
        ):
            image_builder = importlib.import_module("builder")
            run = importlib.import_module("builder.run")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "image"
            source.mkdir()
            (source / "original.yaml").write_text("original: true\n")
            override = directory / "override.yaml"
            override.write_text("override: true\n")
            image = image_builder.ImageConfig(
                "image",
                source=str(directory),
                config_file=Path("original.yaml"),
                requires_trident=False,
            )
            self.assertEqual(image.base_ic_config, {"original": True})
            with mock.patch.object(run, "build_image") as build:
                run.build(
                    artifacts=None,
                    configs=[image],
                    name="image",
                    container_name="pinned",
                    output_dir=directory / "output",
                    clones=1,
                    dry_run=True,
                    force=True,
                    config_file=override,
                )
            selected = build.call_args.kwargs["image"]
            self.assertEqual(selected.base_ic_config, {"override": True})
            self.assertEqual(image.base_ic_config, {"original": True})
            self.assertEqual(image.config_file, Path("original.yaml"))
            image.image_customizer_convert = True
            with self.assertRaisesRegex(ValueError, "convert"):
                run.build(
                    artifacts=None,
                    configs=[image],
                    name="image",
                    container_name="pinned",
                    output_dir=directory / "output",
                    clones=1,
                    dry_run=True,
                    force=True,
                    config_file=override,
                )

    def test_native_rebuild_module_version_and_final_label_fail_closed(self):
        source = (
            cohort.ROOT / "scripts/cloud-agent/image-policy-admission.sh"
        ).read_text()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            helper = directory / "mkswap"
            alias = directory / "usr/sbin/mkswap"
            alias.parent.mkdir(parents=True)
            alias.symlink_to(helper)
            script = directory / "admission.sh"
            # Fixed alias observations stay inside the private fixture.
            script.write_text(
                source.replace(
                    "/sbin/mkswap|",
                    f"{json.dumps(str(helper))}|{json.dumps(str(alias))}|/sbin/mkswap|",
                    1,
                ).replace(
                    "for path in /sbin/mkswap /usr/sbin/mkswap /bin/mkswap /usr/bin/mkswap;",
                    f"for path in {json.dumps(str(helper))} {json.dumps(str(alias))};",
                )
            )
            commands = {
                "rpm": r"""
if [[ "$1" == -qf ]]; then
    exit_code="${OWNER_QUERY_EXIT:-0}"
    [[ "$exit_code" == 0 ]] || exit "$exit_code"
    echo "${HELPER_OWNER:-util-linux}"
else
    case "${*: -1}" in
        selinux-policy) echo "${POLICY_VERSION:-base}" ;;
        util-linux)
            if [[ "$3" == *FILENAMES* ]]; then
                [[ "$3" == '[%{FILENAMES} %{FILEMODES:octal}\n]' ]] || exit 21
                if [[ "${MISSING_HELPER:-0}" != 1 ]]; then echo "$HELPER_PATH 100755"; fi
                if [[ "${NO_COMPLETION:-0}" != 1 ]]; then
                    echo "/usr/share/bash-completion/completions/mkswap ${COMPLETION_MODE:-100644}"
                fi
                if [[ "${DUPLICATE_COMPLETION:-0}" == 1 ]]; then
                    echo "/usr/share/bash-completion/completions/mkswap 100644"
                fi
                if [[ "${ALIAS_RECORD:-0}" == 1 ]]; then echo "$HELPER_ALIAS 100755"; fi
                if [[ "${UNSAFE_RECORD:-0}" == 1 ]]; then echo "/private/secret-marker/mkswap 100755"; fi
                if [[ "${MANY_RECORDS:-0}" == 1 ]]; then
                    for index in {1..6}; do echo "$HELPER_PATH 100755"; done
                fi
            else
                echo "2.40.2-7.azl3.x86_64"
            fi ;;
        *) echo candidate ;;
    esac
fi
""",
                "semodule": 'if [[ "$1" == -B ]]; then exit "${REBUILD_EXIT:-0}"; fi; if [[ "$1" == -i ]]; then exit "${INSTALL_EXIT:-0}"; fi; echo "${MODULE_NAME:-trident} 1.0.0"',
                "matchpathcon": 'if [[ "$1" == -V ]]; then if [[ "${*: -1}" == */mkswap ]]; then exit "${HELPER_LABEL_EXIT:-0}"; fi; exit "${LABEL_EXIT:-0}"; fi; echo system_u:object_r:trident_exec_t:s0',
                "ls": "echo executable-label",
                "stat": 'if [[ "$2" == %C ]]; then echo "${HELPER_CONTEXT:-system_u:object_r:trident_exec_t:s0}"; else /usr/bin/stat "$@"; fi',
            }
            for name, content in commands.items():
                path = directory / name
                path.write_text("#!/bin/bash\n" + content + "\n")
                path.chmod(0o755)
            for phase, overrides, expected in (
                ("candidate", {}, 0),
                ("final", {}, 0),
                ("base", {}, 0),
                ("base", {"NO_COMPLETION": "1"}, 0),
                ("base", {"COMPLETION_MODE": "100755"}, 1),
                ("base", {"COMPLETION_MODE": "120777"}, 1),
                ("base", {"DUPLICATE_COMPLETION": "1"}, 1),
                ("base", {"REBUILD_EXIT": "23"}, 23),
                ("base", {"MISSING_HELPER": "1"}, 1),
                ("base", {"ALIAS_RECORD": "1"}, 1),
                ("base", {"UNSAFE_RECORD": "1"}, 1),
                ("base", {"MANY_RECORDS": "1"}, 1),
                ("base", {"ALIAS_RECORD": "1", "OWNER_QUERY_EXIT": "19"}, 1),
                ("base", {"MISSING_HELPER_FILE": "1"}, 1),
                ("base", {"HELPER_OWNER": "other"}, 1),
                ("base", {"HELPER_EXIT": "13"}, 13),
                ("candidate", {"POLICY_VERSION": "downlevel"}, 1),
                ("candidate", {"MODULE_NAME": "other"}, 1),
                ("candidate", {"INSTALL_EXIT": "17"}, 17),
                ("final", {"LABEL_EXIT": "31"}, 31),
                ("final", {"HELPER_LABEL_EXIT": "29"}, 29),
                ("final", {"HELPER_CONTEXT": "wrong-label"}, 1),
            ):
                with self.subTest(phase=phase, overrides=overrides):
                    helper.write_text(
                        '#!/bin/bash\necho "mkswap fixture"; exit "${HELPER_EXIT:-0}"\n'
                    )
                    helper.chmod(0o755)
                    if overrides.get("MISSING_HELPER_FILE") == "1":
                        helper.unlink()
                    environment = {
                        **os.environ,
                        "PATH": f"{directory}{os.pathsep}/usr/bin:/bin",
                        "HELPER_PATH": str(helper),
                        "HELPER_ALIAS": str(alias),
                        **overrides,
                    }
                    result = subprocess.run(
                        ["bash", str(script), phase, "base", "candidate"],
                        env=environment,
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(
                        result.returncode, expected, result.stdout + result.stderr
                    )
                    if expected:
                        self.assertNotIn("policy-admission: passed", result.stdout)
                    elif phase in ("base", "final") and not overrides.get(
                        "NO_COMPLETION"
                    ):
                        self.assertIn(
                            "mkswap-rpm-data: bash-completion regular-mode=100644 excluded-from-helper-count",
                            result.stdout,
                        )
                    if overrides.get("COMPLETION_MODE") or overrides.get(
                        "DUPLICATE_COMPLETION"
                    ):
                        self.assertIn(
                            "unexpected completion file mode or query shape",
                            result.stdout,
                        )
                    if overrides.get("MISSING_HELPER") == "1":
                        self.assertIn("mkswap-rpm-helper-count: 0", result.stdout)
                    if overrides.get("ALIAS_RECORD") == "1":
                        self.assertIn("mkswap-rpm-helper-count: 2", result.stdout)
                        if overrides.get("OWNER_QUERY_EXIT"):
                            self.assertIn("owner-query-failed exit=19", result.stdout)
                            self.assertIn(
                                "mkswap-record-observation: failed", result.stdout
                            )
                        else:
                            self.assertIn(
                                "mkswap-present-file-owner-identities: 1", result.stdout
                            )
                            self.assertIn(f"canonical={helper}", result.stdout)
                    if overrides.get("UNSAFE_RECORD") == "1":
                        self.assertIn("redacted=unsupported-record", result.stdout)
                        self.assertNotIn("secret-marker", result.stdout + result.stderr)
                    if overrides.get("MANY_RECORDS") == "1":
                        self.assertIn("mkswap-rpm-helper-count: 7", result.stdout)
                        self.assertEqual(result.stdout.count("mkswap-rpm-match:"), 4)
                    if any(
                        overrides.get(key)
                        for key in (
                            "MISSING_HELPER",
                            "ALIAS_RECORD",
                            "UNSAFE_RECORD",
                            "MANY_RECORDS",
                        )
                    ):
                        self.assertIn(
                            "mkswap-admission: failed (expected one RPM-owned helper)",
                            result.stdout,
                        )


if __name__ == "__main__":
    unittest.main()
