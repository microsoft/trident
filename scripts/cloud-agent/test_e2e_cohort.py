import copy
from contextlib import redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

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
            "images": [{"fsUuid": "first-root"}, {"fsUuid": "first-esp"}],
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

    def test_rejects_cloned_filesystem_identity(self):
        with self.assertRaisesRegex(RuntimeError, "share filesystem UUIDs"):
            cohort.verify_clones(self.pair(self.metadata), "1.2.3", "dev.42")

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


if __name__ == "__main__":
    unittest.main()
