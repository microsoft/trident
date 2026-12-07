"""Hermetic acquisition tests; generated VHDX fixtures contain no operating system."""

import hashlib
import io
import json
import lzma
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import acquire_azl4 as acquire


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / "input.vhdx"
        subprocess.run(
            ["qemu-img", "create", "-q", "-f", "vhdx", str(self.source), "1M"],
            check=True,
        )
        self.data = self.source.read_bytes()
        self.destination = self.root / "artifacts/base.vhdx"

    def stage(self, source=None, **kwargs):
        return acquire.stage(
            self.destination,
            "amd64",
            disk=source or self.source,
            source_arch="amd64",
            **kwargs
        )

    def test_local_raw_and_xz_publish_matching_disk_and_provenance(self):
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                source = self.root / "input.vhdx.xz" if compressed else self.source
                if compressed:
                    source.write_bytes(lzma.compress(self.data))
                provenance = self.stage(source)
                self.assertEqual(self.destination.read_bytes(), self.data)
                self.assertEqual(
                    provenance["decodedSha256"], hashlib.sha256(self.data).hexdigest()
                )
                self.assertEqual(
                    json.loads(
                        (
                            self.destination.resolve().parent / "provenance.json"
                        ).read_text()
                    ),
                    provenance,
                )

    def test_failed_local_selection_never_calls_public_source_or_changes_previous_pair(
        self,
    ):
        self.stage()
        previous = self.destination.readlink()
        for source in (self.root / "missing.vhdx", self.root / "bad.vhdx.xz"):
            if source.name.startswith("bad"):
                source.write_bytes(lzma.compress(self.data)[:-8])
            with patch.object(acquire, "acquire_oci") as public:
                with self.assertRaises((ValueError, FileNotFoundError, lzma.LZMAError)):
                    self.stage(source)
                public.assert_not_called()
            self.assertEqual(self.destination.readlink(), previous)
        self.assertEqual(
            len(list((self.destination.parent / ".azl4-inputs").iterdir())), 1
        )

    def test_corrupt_trailing_and_non_disk_payloads_are_rejected(self):
        source = self.root / "bad.vhdx.xz"
        compressed = lzma.compress(self.data)
        corrupt = bytearray(compressed)
        corrupt[len(corrupt) // 2] ^= 0x80
        for payload in (
            bytes(corrupt),
            compressed + b"junk",
            compressed + compressed,
            lzma.compress(b"not a disk"),
        ):
            source.write_bytes(payload)
            with self.assertRaises((ValueError, lzma.LZMAError)):
                self.stage(source)
            self.assertFalse(self.destination.exists())

    def test_hash_architecture_and_decoded_size_limits_are_enforced(self):
        with self.assertRaises(ValueError):
            self.stage(sha256="0" * 64)
        with self.assertRaises(ValueError):
            acquire.stage(
                self.destination, "arm64", disk=self.source, source_arch="amd64"
            )
        with self.assertRaises(ValueError):
            acquire.decode(self.source, self.root / "limited.vhdx", max_disk=10)
        self.assertFalse(self.destination.exists())

    def public_fixture(self, arch="amd64", duplicate=False):
        compressed = lzma.compress(self.data)
        layer = {
            "digest": "sha256:" + hashlib.sha256(compressed).hexdigest(),
            "size": len(compressed),
            "annotations": {"org.opencontainers.image.title": "image.vhdx.xz"},
        }
        image = json.dumps({"layers": [layer]}).encode()
        image_digest = "sha256:" + hashlib.sha256(image).hexdigest()
        descriptor = {
            "digest": image_digest,
            "platform": {"architecture": arch, "os": "linux"},
        }
        index = json.dumps(
            {"manifests": [descriptor] * (2 if duplicate else 1)}
        ).encode()
        return index, image, compressed

    def test_default_public_download_validates_and_records_selected_platform(self):
        for arch in ("amd64", "arm64"):
            with self.subTest(arch=arch):
                index, image, compressed = self.public_fixture(arch)
                with patch.object(
                    acquire.urllib.request,
                    "urlopen",
                    side_effect=[
                        io.BytesIO(index),
                        io.BytesIO(image),
                        io.BytesIO(compressed),
                    ],
                ) as request:
                    provenance = acquire.stage(self.destination, arch)
                self.assertEqual(provenance["architecture"], arch)
                self.assertEqual(provenance["reference"], acquire.DEFAULT_OCI)
                self.assertEqual(
                    provenance["indexDigest"],
                    "sha256:" + hashlib.sha256(index).hexdigest(),
                )
                self.assertIn("/blobs/sha256:", request.call_args.args[0])
                self.assertEqual(self.destination.read_bytes(), self.data)

    def test_wrong_platform_ambiguity_manifest_and_blob_corruption_fail_without_publication(
        self,
    ):
        index, image, compressed = self.public_fixture()
        wrong, _, _ = self.public_fixture("arm64")
        duplicate, _, _ = self.public_fixture(duplicate=True)
        for responses in (
            [wrong],
            [duplicate],
            [index, image + b" "],
            [index, image, compressed[:-1]],
            [index, image, b"x" * len(compressed)],
        ):
            with patch.object(
                acquire.urllib.request,
                "urlopen",
                side_effect=[io.BytesIO(item) for item in responses],
            ):
                with self.assertRaises(ValueError):
                    acquire.stage(self.destination, "amd64")
            self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
