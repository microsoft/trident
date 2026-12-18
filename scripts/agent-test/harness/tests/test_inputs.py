from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from harness import common, inputs as runner

MIC = "mcr.microsoft.com/azurelinux/imagecustomizer@sha256:" + "1" * 64
MIC_CONFIG = "sha256:" + "2" * 64


class InputsTests(unittest.TestCase):
    def fixtures(self, temporary, mode="normal"):
        root, reports = temporary / "owned", temporary / "reports"
        root.mkdir()
        reports.mkdir()
        vhdx, qcow = b"vhdxfile-test-fixture", b"QFI\xfb-test-fixture"

        def info(value):
            return {"sha256": hashlib.sha256(value).hexdigest(), "bytes": len(value)}

        pins = {
            name: {
                **info(vhdx),
                "index": "index-" + name,
                "manifest": "manifest-" + name,
                "targets": targets,
            }
            for name, targets in (
                ("baremetal", ["baremetal.vhdx"]),
                ("minimal-os", ["qemu_guest.vhdx", "minimal.vhdx"]),
            )
        }
        ubuntu = {
            v: {**info(qcow), "release": "release-20260101"} for v in ("22.04", "24.04")
        }
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as package:
            member = tarfile.TarInfo("oras")
            member.size = 4
            package.addfile(member, io.BytesIO(b"oras"))
        raw_archive = archive.getvalue()
        layers = {
            "image.vhdx": vhdx,
            "image.vhdx.spdx.json": b"sbom",
            "image.vhdx.spdx.json.sig": b"signature",
        }

        def manifest(name, digest, directory):
            if digest == pins[name]["index"]:
                platform = (
                    "wrong" if mode == "platform-mismatch" else pins[name]["manifest"]
                )
                return {
                    "manifests": [
                        {
                            "platform": {"architecture": "amd64", "os": "linux"},
                            "digest": "sha256:" + platform,
                        }
                    ]
                }
            return {
                "layers": [
                    {
                        "annotations": {"org.opencontainers.image.title": title},
                        "size": len(value),
                        "digest": "sha256:" + hashlib.sha256(value).hexdigest(),
                    }
                    for title, value in layers.items()
                ]
            }

        def download(url, path, limit, expected=None):
            if path.name == "oras.tar.gz":
                value = raw_archive
            elif path.name == "SHA256SUMS":
                version = "22.04" if "22.04" in str(url) else "24.04"
                checksum = (
                    "0" * 64
                    if mode == "checksum-mismatch"
                    else ubuntu[version]["sha256"]
                )
                value = (
                    f"{checksum} *ubuntu-{version}-server-cloudimg-amd64.img\n".encode()
                )
            elif path.name == "SHA256SUMS.gpg":
                value = b"detached signature"
            else:
                value = b"corrupt" if mode == "corrupt-cloud" else qcow
            with path.open("xb") as out:
                out.write(value)

        calls = []

        def command(name, argv):
            calls.append(argv)
            if name.startswith("oras-") and name != "oras-version":
                output = Path(argv[argv.index("--output") + 1])
                output.mkdir()
                for title, value in layers.items():
                    (output / title).write_bytes(value)
                if mode == "corrupt-vhdx":
                    (output / "image.vhdx").write_bytes(b"corrupt")
                if mode == "extra-output":
                    (output / "foreign").touch()
            if name.startswith("canonical-signature-"):
                signer = "0" * 40 if mode == "wrong-signer" else runner.SIGNER
                (reports / (name + ".log")).write_text(
                    f"[GNUPG:] VALIDSIG {signer} date other-fields\n"
                )

        patches = (
            patch.object(runner, "MCR", pins),
            patch.object(runner, "UBUNTU", ubuntu),
            patch.object(
                runner, "ORAS_SHA256", hashlib.sha256(raw_archive).hexdigest()
            ),
            patch.object(runner, "manifest", side_effect=manifest),
            patch.object(runner, "download", side_effect=download),
        )
        return root, reports, calls, command, patches

    def test_stage_pins_digests_checks_signatures_and_rejects_mismatches(self):
        for mode in (
            "normal",
            "platform-mismatch",
            "corrupt-vhdx",
            "extra-output",
            "checksum-mismatch",
            "wrong-signer",
            "corrupt-cloud",
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                root, reports, calls, command, patches = self.fixtures(Path(name), mode)
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    if mode != "normal":
                        with self.assertRaises(RuntimeError):
                            runner.stage_bases(
                                root, reports, command, {}, lambda: None, ubuntu=True
                            )
                        continue
                    result = {}
                    artifacts = runner.stage_bases(
                        root, reports, command, result, lambda: None, ubuntu=True
                    )
                    self.assertEqual(len(result["inputs"]), 4)
                    self.assertEqual(len(list(artifacts.iterdir())), 5)
                    self.assertTrue(
                        all(
                            "@sha256:" in argv[2]
                            for argv in calls
                            if argv[1:2] == ["pull"]
                        )
                    )
                    self.assertFalse(
                        any(
                            Path(argv[0]).name in ("az", "make", "docker", "sudo")
                            for argv in calls
                        )
                    )
                    with self.assertRaises(FileExistsError):
                        runner.stage_bases(
                            root, reports, command, {}, lambda: None, ubuntu=True
                        )

    def test_mcr_only_staging_skips_ubuntu_and_ubuntu_uses_dated_release(self):
        for ubuntu in (False, True):
            with self.subTest(ubuntu=ubuntu), tempfile.TemporaryDirectory() as name:
                root, reports, calls, command, patches = self.fixtures(Path(name))
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    downloads = stack.enter_context(
                        patch.object(runner, "download", wraps=runner.download)
                    )
                    result = {}
                    runner.stage_bases(
                        root, reports, command, result, lambda: None, ubuntu=ubuntu
                    )
                urls = [str(args[0]) for args, _ in downloads.call_args_list]
                fetched = [url for url in urls if "cloud-images.ubuntu.com" in url]
                gpg = [argv for argv in calls if argv[0] == "gpg"]
                if ubuntu:
                    self.assertTrue(fetched and gpg)
                    self.assertTrue(all("/release-20260101/" in url for url in fetched))
                else:
                    self.assertEqual((fetched, gpg), ([], []))
                    self.assertEqual(
                        sorted(result["inputs"]), ["baremetal", "minimal-os"]
                    )

    def test_key_pin_is_checked_before_import(self):
        with tempfile.TemporaryDirectory() as name:
            root, reports, calls, command, patches = self.fixtures(Path(name))
            with ExitStack() as stack:
                for item in patches:
                    stack.enter_context(item)
                stack.enter_context(patch.object(runner, "KEY_SHA256", "0" * 64))
                with self.assertRaisesRegex(RuntimeError, "key pin"):
                    runner.stage_bases(
                        root, reports, command, {}, lambda: None, ubuntu=True
                    )
            self.assertFalse([argv for argv in calls if argv[0] == "gpg"])
        self.assertEqual(common.digest(runner.KEY), runner.KEY_SHA256)

    def test_manifest_digest_mismatch_fails_without_retry(self):
        body = json.dumps({"layers": []}).encode()
        with tempfile.TemporaryDirectory() as name, redirect_stdout(io.StringIO()):
            with patch.object(
                runner.urllib.request, "urlopen", return_value=io.BytesIO(body)
            ) as opened:
                with self.assertRaisesRegex(RuntimeError, "descriptor digest"):
                    runner.manifest("baremetal", "0" * 64, Path(name))
                digest = hashlib.sha256(body).hexdigest()
                opened.return_value = io.BytesIO(body)
                self.assertEqual(
                    runner.manifest("baremetal", digest, Path(name)), {"layers": []}
                )
            self.assertEqual(opened.call_count, 2)

    def test_download_bounds_hash_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as name, redirect_stdout(io.StringIO()):
            path = Path(name) / "image"
            for value, limit, expected in ((b"too long", 3, None), (b"x", 2, "wrong")):
                with patch.object(
                    runner.urllib.request, "urlopen", return_value=io.BytesIO(value)
                ):
                    with self.assertRaises(RuntimeError):
                        runner.download(
                            "https://example.invalid", path, limit, expected
                        )
                path.unlink()
            path.write_bytes(b"existing")
            with patch.object(
                runner.urllib.request, "urlopen", return_value=io.BytesIO(b"new")
            ):
                with self.assertRaises(FileExistsError):
                    runner.download("https://example.invalid", path, 3)
            self.assertEqual(path.read_bytes(), b"existing")

    def test_retry_only_429_5xx_and_resets_with_fixed_backoff(self):
        value = b"good"
        pin = hashlib.sha256(value).hexdigest()

        def http(code):
            return runner.urllib.error.HTTPError(
                "https://release-assets.example/input?sig=secret",
                code,
                "fixture",
                {},
                None,
            )

        URLError, HTTPError = (
            runner.urllib.error.URLError,
            runner.urllib.error.HTTPError,
        )
        for name, responses, attempts, delays, failure in (
            ("503-success", [http(503), io.BytesIO(value)], 2, [10], None),
            (
                "persistent-503",
                [http(503) for _ in range(4)],
                4,
                [10, 30, 90],
                HTTPError,
            ),
            ("404", [http(404), io.BytesIO(value)], 1, [], HTTPError),
            ("429-success", [http(429), io.BytesIO(value)], 2, [10], None),
            (
                "hash-mismatch",
                [io.BytesIO(b"bad!"), io.BytesIO(value)],
                1,
                [],
                RuntimeError,
            ),
            ("reset", [ConnectionResetError(), io.BytesIO(value)], 2, [10], None),
            (
                "wrapped-reset",
                [URLError(ConnectionResetError()), io.BytesIO(value)],
                2,
                [10],
                None,
            ),
            ("timeout", [URLError(TimeoutError())], 1, [], URLError),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "input"
                with patch.object(
                    runner.urllib.request, "urlopen", side_effect=responses
                ) as opened, patch.object(
                    runner.time, "sleep"
                ) as sleep, redirect_stdout(
                    io.StringIO()
                ) as output:
                    url = "https://example.invalid/input?token=secret"
                    if failure:
                        with self.assertRaises(failure):
                            runner.download(url, path, len(value), pin)
                    else:
                        runner.download(url, path, len(value), pin)
                        self.assertEqual(path.read_bytes(), value)
                self.assertEqual(opened.call_count, attempts)
                self.assertEqual(
                    [call.args[0] for call in sleep.call_args_list], delays
                )
                self.assertEqual(output.getvalue().count("status=START"), attempts)
                self.assertNotIn("secret", output.getvalue())

    def test_reset_restarts_the_same_exclusively_owned_file(self):
        class ResetAfterChunk(io.BytesIO):
            def read(self, size=-1):
                if self.tell():
                    raise ConnectionResetError()
                return super().read(2)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input"
            responses = [ResetAfterChunk(b"partial"), io.BytesIO(b"good")]
            inodes = []

            def opened(*args, **kwargs):
                inodes.append(path.stat().st_ino)
                return responses.pop(0)

            with patch.object(
                runner.urllib.request, "urlopen", side_effect=opened
            ), patch.object(runner.time, "sleep") as sleep, redirect_stdout(
                io.StringIO()
            ):
                runner.download(
                    "https://example.invalid",
                    path,
                    4,
                    hashlib.sha256(b"good").hexdigest(),
                )
            self.assertEqual(path.read_bytes(), b"good")
            self.assertEqual(len(set(inodes)), 1)
            sleep.assert_called_once_with(10)

    def test_image_identity_accepts_both_docker_stores_but_stays_strict(self):
        manifest = MIC.split("@", 1)[1]
        good = {"Architecture": "amd64", "RepoDigests": [MIC]}
        ok = runner.image_identity_ok
        self.assertTrue(ok({**good, "Id": MIC_CONFIG}, MIC, MIC_CONFIG, "amd64"))
        self.assertTrue(ok({**good, "Id": manifest}, MIC, MIC_CONFIG, "amd64"))
        self.assertFalse(
            ok({**good, "Id": "sha256:" + "0" * 64}, MIC, MIC_CONFIG, "amd64")
        )
        self.assertFalse(ok({**good, "Id": manifest}, MIC, MIC_CONFIG, "arm64"))
        self.assertFalse(
            ok({**good, "Id": manifest, "RepoDigests": []}, MIC, MIC_CONFIG, "amd64")
        )

    def test_pull_image_requires_digest_and_verifies_inspect(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            inspected = {
                "Id": MIC_CONFIG,
                "Architecture": "amd64",
                "RepoDigests": [MIC],
            }

            def command(name, argv):
                if name.startswith("image-inspect-"):
                    (reports / f"{name}.log").write_text(json.dumps([inspected]))

            with self.assertRaisesRegex(RuntimeError, "pinned by digest"):
                runner.pull_image(
                    "mcr.microsoft.com/x:latest", MIC_CONFIG, "amd64", reports, command
                )
            self.assertEqual(
                runner.pull_image(MIC, MIC_CONFIG, "amd64", reports, command)["id"],
                MIC_CONFIG,
            )
            inspected["Architecture"] = "arm64"
            with self.assertRaisesRegex(RuntimeError, "identity differs"):
                runner.pull_image(MIC, MIC_CONFIG, "amd64", reports, command)


if __name__ == "__main__":
    unittest.main()
