from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import public_bases as runner


class PublicBasesTests(unittest.TestCase):
    def fixtures(self, temporary, mode="normal"):
        root = temporary / "owned"
        root.mkdir()
        reports = temporary / "reports"
        reports.mkdir()
        vhdx, qcow = b"vhdxfile-test-fixture", b"QFI\xfb-test-fixture"
        info = lambda value: {
            "sha256": hashlib.sha256(value).hexdigest(),
            "bytes": len(value),
        }
        pins = {
            name: {
                **info(vhdx),
                "index": "index-" + name,
                "manifest": "manifest-" + name,
                "targets": (
                    ["baremetal.vhdx"]
                    if name == "baremetal"
                    else ["qemu_guest.vhdx", "minimal.vhdx"]
                ),
            }
            for name in ("baremetal", "minimal-os")
        }
        ubuntu = {
            version: {**info(qcow), "release": "release-20260101"}
            for version in ("22.04", "24.04")
        }
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as package:
            member = tarfile.TarInfo("oras")
            member.size = 4
            package.addfile(member, io.BytesIO(b"oras"))
        raw_archive = archive.getvalue()
        layers = {
            filename: value
            for filename, value in (
                ("image.vhdx", vhdx),
                ("image.vhdx.spdx.json", b"sbom"),
                ("image.vhdx.spdx.json.sig", b"signature"),
            )
        }

        def manifest(name, digest, directory):
            if digest == pins[name]["index"]:
                return {
                    "manifests": [
                        {
                            "platform": {"architecture": "amd64", "os": "linux"},
                            "digest": "sha256:"
                            + (
                                "wrong"
                                if mode == "platform-mismatch"
                                else pins[name]["manifest"]
                            ),
                        }
                    ]
                }
            return {
                "layers": [
                    {
                        "annotations": {"org.opencontainers.image.title": filename},
                        "size": len(value),
                        "digest": "sha256:" + hashlib.sha256(value).hexdigest(),
                    }
                    for filename, value in layers.items()
                ]
            }

        def download(url, path, limit, expected=None):
            if path.name == "oras.tar.gz":
                value = raw_archive
            elif path.name == "SHA256SUMS":
                version = "22.04" if "22.04" in str(url) else "24.04"
                value = (
                    (
                        "0" * 64
                        if mode == "checksum-mismatch"
                        else ubuntu[version]["sha256"]
                    )
                    + f" *ubuntu-{version}-server-cloudimg-amd64.img\n"
                ).encode()
            elif path.name == "SHA256SUMS.gpg":
                value = b"detached signature"
            else:
                value = b"corrupt" if mode == "corrupt-cloud" else qcow
            with path.open("xb") as out:
                out.write(value)

        calls = []

        def command(name, argv):
            calls.append(argv)
            if name in ("oras-baremetal", "oras-minimal-os"):
                output = Path(argv[argv.index("--output") + 1])
                output.mkdir()
                for filename, value in layers.items():
                    (output / filename).write_bytes(value)
                if mode == "corrupt-vhdx":
                    (output / "image.vhdx").write_bytes(b"corrupt")
                if mode == "extra-output":
                    (output / "foreign").touch()
            if name.startswith("canonical-signature-"):
                signer = "0" * 40 if mode == "wrong-signer" else runner.SIGNER
                (reports / (name + ".log")).write_text(
                    f"[GNUPG:] VALIDSIG {signer} date other-fields\n"
                )

        return (
            root,
            reports,
            calls,
            command,
            (
                patch.object(runner, "MCR", pins),
                patch.object(runner, "UBUNTU", ubuntu),
                patch.object(
                    runner, "ORAS_SHA256", hashlib.sha256(raw_archive).hexdigest()
                ),
                patch.object(runner, "manifest", side_effect=manifest),
                patch.object(runner, "download", side_effect=download),
            ),
        )

    def test_public_stage_aliases_signature_formats_and_rejection(self):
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
                    result = {}
                    if mode != "normal":
                        with self.assertRaises(RuntimeError):
                            runner.stage_bases(
                                root, reports, command, result, lambda: None
                            )
                        continue
                    artifacts = runner.stage_bases(
                        root, reports, command, result, lambda: None
                    )
                    self.assertEqual(len(result["inputs"]), 4)
                    self.assertEqual(len(list(artifacts.iterdir())), 5)
                    self.assertEqual(
                        (artifacts / "qemu_guest.vhdx").read_bytes(),
                        (artifacts / "minimal.vhdx").read_bytes(),
                    )
                    self.assertTrue(
                        all(
                            "@sha256:" in argv[2]
                            for argv in calls
                            if len(argv) > 1 and argv[1] == "pull"
                        )
                    )
                    self.assertFalse(
                        any(
                            Path(argv[0]).name in ("az", "make", "docker", "sudo")
                            for argv in calls
                        )
                    )
                    with self.assertRaises(FileExistsError):
                        runner.stage_bases(root, reports, command, {}, lambda: None)

    def test_stock_cohort_skips_ubuntu_while_default_route_fetches_it(self):
        for ubuntu in (False, True):
            with self.subTest(ubuntu=ubuntu), tempfile.TemporaryDirectory() as name:
                root, reports, calls, command, patches = self.fixtures(
                    Path(name), "normal"
                )
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    downloads = stack.enter_context(
                        patch.object(runner, "download", wraps=runner.download)
                    )
                    result = {}
                    artifacts = runner.stage_bases(
                        root, reports, command, result, lambda: None, ubuntu=ubuntu
                    )
                urls = [str(args[0]) for args, _ in downloads.call_args_list]
                fetched = [url for url in urls if "cloud-images.ubuntu.com" in url]
                gpg = [argv for argv in calls if argv and argv[0] == "gpg"]
                names = sorted(path.name for path in artifacts.iterdir())
                if ubuntu:
                    self.assertTrue(fetched)
                    self.assertTrue(gpg)
                    # I25: never the rotating releases/<ver>/release/ alias.
                    self.assertTrue(all("/release-20260101/" in url for url in fetched))
                    self.assertEqual(len(result["inputs"]), 4)
                else:
                    self.assertEqual(fetched, [])
                    self.assertEqual(gpg, [])
                    self.assertEqual(sorted(result["inputs"]), ["baremetal", "minimal-os"])
                    self.assertEqual(
                        names, ["baremetal.vhdx", "minimal.vhdx", "qemu_guest.vhdx"]
                    )
                    self.assertFalse((root / "public-inputs/gnupg").exists())

    def test_cohort_build_requests_mcr_only_staging(self):
        source = Path(runner.__file__).with_name("public_cohort.py").read_text()
        call = source[source.index("public_bases.stage_bases(") :]
        self.assertIn("ubuntu=False", call[: call.index(")")])

    def test_download_length_hash_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as name:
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

    def test_public_download_retry_limits_and_integrity_failures(self):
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

        for name, responses, attempts, delays, failure in (
            ("503-success", [http(503), io.BytesIO(value)], 2, [10], None),
            (
                "persistent-503",
                [http(503) for _ in range(4)],
                4,
                [10, 30, 90],
                runner.urllib.error.HTTPError,
            ),
            (
                "404",
                [http(404), io.BytesIO(value)],
                1,
                [],
                runner.urllib.error.HTTPError,
            ),
            ("429-success", [http(429), io.BytesIO(value)], 2, [10], None),
            (
                "hash-mismatch",
                [io.BytesIO(b"bad!"), io.BytesIO(value)],
                1,
                [],
                RuntimeError,
            ),
            (
                "connection-reset",
                [ConnectionResetError(), io.BytesIO(value)],
                2,
                [10],
                None,
            ),
            (
                "wrapped-reset",
                [
                    runner.urllib.error.URLError(ConnectionResetError()),
                    io.BytesIO(value),
                ],
                2,
                [10],
                None,
            ),
            (
                "timeout",
                [runner.urllib.error.URLError(TimeoutError())],
                1,
                [],
                runner.urllib.error.URLError,
            ),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "input"
                with (
                    patch.object(
                        runner.urllib.request, "urlopen", side_effect=responses
                    ) as opened,
                    patch.object(runner.time, "sleep") as sleep,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    if failure:
                        with self.assertRaises(failure):
                            runner.download(
                                "https://example.invalid/input?token=secret",
                                path,
                                len(value),
                                pin,
                            )
                    else:
                        runner.download(
                            "https://example.invalid/input?token=secret",
                            path,
                            len(value),
                            pin,
                        )
                        self.assertEqual(path.read_bytes(), value)
                self.assertEqual(opened.call_count, attempts)
                self.assertEqual(
                    [call.args[0] for call in sleep.call_args_list], delays
                )
                self.assertEqual(output.getvalue().count("status=START"), attempts)
                self.assertNotIn("secret", output.getvalue())

    def test_connection_reset_restarts_only_the_exclusively_owned_partial_file(self):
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

            with (
                patch.object(runner.urllib.request, "urlopen", side_effect=opened),
                patch.object(runner.time, "sleep") as sleep,
                redirect_stdout(io.StringIO()),
            ):
                runner.download(
                    "https://example.invalid",
                    path,
                    4,
                    hashlib.sha256(b"good").hexdigest(),
                )
            self.assertEqual(path.read_bytes(), b"good")
            self.assertEqual(len(inodes), 2)
            self.assertEqual(inodes[0], inodes[1])
            sleep.assert_called_once_with(10)

    @unittest.skipUnless(os.name == "posix", "Real shared allocator/descriptor cleanup")
    def test_main_actual_allocator_state_serialization_and_always_cleanup(self):
        self.assertIsNotNone(
            shutil.which("gpg"), "Real GPG staging prerequisite missing"
        )
        modes = ["normal", "corrupt-vhdx", "real-gpg-import"]
        for mode in modes:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                temporary = Path(name)
                _, fixture_reports, calls, command, patches = self.fixtures(
                    temporary, mode
                )
                data = temporary / "data"
                data.mkdir()
                device = temporary / "device"
                device.touch()
                owned = data / "trident-source-tools-1-1"
                reports = temporary / "trident-public-bases-1-1"
                metadata = data.stat()
                real_stat, real_lstat, real_fstat = Path.stat, Path.lstat, os.fstat

                def changed(value, **fields):
                    return SimpleNamespace(
                        **{
                            key: fields.get(key, getattr(value, key))
                            for key in dir(value)
                            if key.startswith("st_")
                        }
                    )

                def path_stat(path, *args, **kwargs):
                    value = real_stat(path, *args, **kwargs)
                    if path == data:
                        return changed(value, st_uid=0)
                    if path == Path("/"):
                        return changed(value, st_dev=metadata.st_dev + 1)
                    if path == device:
                        return changed(
                            value, st_mode=stat.S_IFBLK | 0o600, st_rdev=metadata.st_dev
                        )
                    return value

                def fd_stat(fd):
                    value = real_fstat(fd)
                    if (value.st_dev, value.st_ino) == (
                        metadata.st_dev,
                        metadata.st_ino,
                    ):
                        return changed(value, st_uid=0)
                    return value

                descriptor = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    mount_id = runner.common.cleanup_mount_id(descriptor)
                finally:
                    os.close(descriptor)
                filesystem = {
                    "target": str(data),
                    "source": str(device),
                    "fstype": "ext4",
                    "options": "rw",
                    "maj:min": f"{os.major(metadata.st_dev)}:{os.minor(metadata.st_dev)}",
                    "id": mount_id,
                }

                def external(cwd, output, label, argv, env):
                    if label == "data-mount":
                        (output / "data-mount.log").write_text(
                            json.dumps({"filesystems": [filesystem]})
                        )
                    else:
                        if mode == "real-gpg-import" and label == "canonical-key":
                            subprocess.run(
                                argv, cwd=cwd, env=env, check=True, capture_output=True
                            )
                            keyring = Path(argv[argv.index("--homedir") + 1])
                            self.assertFalse(
                                any(path.is_socket() for path in keyring.iterdir())
                            )
                            frozen = Path(runner.__file__).parent / "inputs/ubuntu-2404"
                            verification = subprocess.run(
                                argv[: argv.index("--import")]
                                + [
                                    "--status-fd",
                                    "1",
                                    "--verify",
                                    str(frozen / "SHA256SUMS.gpg"),
                                    str(frozen / "SHA256SUMS"),
                                ],
                                cwd=cwd,
                                env=env,
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                            self.assertIn(
                                "[GNUPG:] VALIDSIG " + runner.SIGNER,
                                verification.stdout,
                            )
                            self.assertFalse(
                                any(path.is_socket() for path in keyring.iterdir())
                            )
                        command(label, argv)
                        if label.startswith("canonical-signature-"):
                            (output / (label + ".log")).write_bytes(
                                (fixture_reports / (label + ".log")).read_bytes()
                            )
                    return {"status": "PASS", "command": argv}

                env = {
                    "RUNNER_TEMP": str(temporary),
                    "GITHUB_RUN_ID": "1",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": "control-fixture",
                    "SOURCE_CANDIDATE": runner.common.CANDIDATE,
                }
                state = {
                    "candidate": runner.common.CANDIDATE,
                    "source": "",
                    "security": {},
                    "global": {},
                    "parent": [],
                }
                argv = ["stage", "--source", str(temporary), "--reports", str(reports)]
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    stack.enter_context(patch.dict(os.environ, env))
                    stack.enter_context(patch.object(runner.common, "DATA_DISK", data))
                    stack.enter_context(
                        patch.object(runner.common, "run", side_effect=external)
                    )
                    stack.enter_context(
                        patch.object(runner.replay, "state", return_value=state)
                    )
                    stack.enter_context(
                        patch.object(runner.platform, "system", return_value="Linux")
                    )
                    stack.enter_context(
                        patch.object(runner.platform, "machine", return_value="x86_64")
                    )
                    stack.enter_context(
                        patch.object(
                            runner.shutil, "which", return_value="/usr/bin/existing"
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            runner.shutil,
                            "disk_usage",
                            return_value=SimpleNamespace(free=100 * 1024**3),
                        )
                    )
                    stack.enter_context(
                        patch.object(Path, "is_mount", return_value=True)
                    )
                    stack.enter_context(patch.object(Path, "stat", path_stat))
                    stack.enter_context(
                        patch.object(
                            Path,
                            "lstat",
                            lambda path: (
                                changed(real_lstat(path), st_uid=0)
                                if path == data
                                else real_lstat(path)
                            ),
                        )
                    )
                    stack.enter_context(patch.object(os, "fstat", fd_stat))
                    with patch.object(sys, "argv", argv):
                        if mode != "corrupt-vhdx":
                            runner.main()
                        else:
                            with self.assertRaises(RuntimeError):
                                runner.main()
                    result = json.loads((reports / "summary.json").read_text())
                    self.assertEqual(result["cleanup"]["status"], "PASS")
                    self.assertFalse(owned.exists())
                    self.assertEqual(
                        result["status"],
                        "BLOCKED" if mode == "corrupt-vhdx" else "PASS",
                    )
                    with patch.object(sys, "argv", argv + ["--cleanup-only"]):
                        if mode != "corrupt-vhdx":
                            runner.main()
                        else:
                            with self.assertRaisesRegex(
                                RuntimeError, "Original public staging"
                            ):
                                runner.main()
                    result = json.loads((reports / "summary.json").read_text())
                    self.assertEqual(result["alwaysCleanup"]["status"], "PASS")
                    self.assertTrue(result["alwaysCleanup"]["afterStateVerified"])
                    self.assertFalse(owned.exists())


if __name__ == "__main__":
    unittest.main()
