from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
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
        qcow = b"QFI\xfb-test-fixture"
        ubuntu = {
            version: {
                "sha256": hashlib.sha256(qcow).hexdigest(),
                "bytes": len(qcow),
                "release": "release-20260101",
            }
            for version in ("22.04", "24.04")
        }

        def download(url, path, limit, expected=None):
            if path.name == "SHA256SUMS":
                version = "22.04" if "22.04" in str(url) else "24.04"
                checksum = (
                    "0" * 64
                    if mode == "checksum-mismatch"
                    else ubuntu[version]["sha256"]
                )
                name = f"ubuntu-{version}-server-cloudimg-amd64.img"
                value = f"{checksum} *{name}\n".encode()
            elif path.name == "SHA256SUMS.gpg":
                value = b"detached signature"
            else:
                value = b"corrupt" if mode == "corrupt-cloud" else qcow
            with path.open("xb") as out:
                out.write(value)

        calls = []

        def command(name, argv):
            calls.append(argv)
            if name.startswith("canonical-signature-"):
                # Real layout: subkey fingerprint, date, timestamp, expiry,
                # version, reserved, key and hash algorithms, class, primary.
                other = "A" * 40
                subkey, primary = {
                    "wrong-signer": ("0" * 40, "0" * 40),
                    "primary-signer": (other, runner.SIGNER),
                    "middle-field": (other, other),
                }.get(mode, (runner.SIGNER, other))
                expiry = runner.SIGNER if mode == "middle-field" else "0"
                (reports / (name + ".log")).write_text(
                    "[GNUPG:] GOODSIG 1A5D6C4C7DB87C81 Ubuntu Cloud Image Builder\n"
                    f"[GNUPG:] VALIDSIG {subkey} 2026-10-17 1792000000 {expiry} "
                    f"4 0 1 10 00 {primary}\n"
                )

        patches = (
            patch.object(runner, "UBUNTU", ubuntu),
            patch.object(runner, "download", side_effect=download),
        )
        return root, reports, calls, command, patches

    def stage(self, mode="normal", **extra):
        with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
            root, reports, calls, command, patches = self.fixtures(Path(name), mode)
            for item in (*patches, *extra.values()):
                stack.enter_context(item)
            downloads = stack.enter_context(
                patch.object(runner, "download", wraps=runner.download)
            )
            result = {}
            try:
                artifacts = runner.stage_ubuntu_images(
                    root, reports, command, result, lambda: None
                )
                names = sorted(path.name for path in artifacts.iterdir())
                with self.assertRaises(FileExistsError):
                    runner.stage_ubuntu_images(root, reports, command, {}, lambda: None)
            except RuntimeError as error:
                return error, calls, []
            urls = [str(args[0]) for args, _ in downloads.call_args_list]
            listing = sorted(path.name for path in reports.iterdir())
            return result, calls, urls, names, listing

    def test_staging_checks_signer_checksum_and_image_pins(self):
        for mode in (
            "checksum-mismatch",
            "wrong-signer",
            "middle-field",
            "corrupt-cloud",
        ):
            with self.subTest(mode=mode):
                error = self.stage(mode)[0]
                self.assertIsInstance(error, RuntimeError)
        result, calls, urls, names, reports = self.stage()
        self.assertEqual(sorted(result["inputs"]), ["ubuntu-22.04", "ubuntu-24.04"])
        self.assertEqual(
            names,
            [
                "ubuntu-22.04-server-cloudimg-amd64.img",
                "ubuntu-24.04-server-cloudimg-amd64.img",
            ],
        )
        # I25: never the rotating releases/<ver>/release/ alias.
        self.assertTrue(urls)
        self.assertTrue(all("/release-20260101/" in url for url in urls))
        self.assertEqual({argv[0] for argv in calls}, {"gpg"})
        # Raw sums and signatures stay with the inputs; reports hold only logs.
        self.assertEqual(
            reports, ["canonical-signature-22.04.log", "canonical-signature-24.04.log"]
        )
        self.assertTrue(all("--no-auto-key-retrieve" in argv for argv in calls))

    def test_signature_by_the_pinned_primary_key_is_accepted(self):
        self.assertEqual(
            sorted(self.stage("primary-signer")[0]["inputs"]),
            ["ubuntu-22.04", "ubuntu-24.04"],
        )

    def test_key_pin_is_checked_before_import(self):
        error, calls, _ = self.stage(pin=patch.object(runner, "KEY_SHA256", "0" * 64))
        self.assertRegex(str(error), "key pin")
        self.assertEqual(calls, [])
        self.assertEqual(common.digest(runner.KEY), runner.KEY_SHA256)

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
