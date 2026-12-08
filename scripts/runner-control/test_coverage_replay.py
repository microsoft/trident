import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import coverage_replay as replay


class CoverageReplayTests(unittest.TestCase):
    def test_original_gate_retains_full_body_and_only_binds_parameters(self):
        source = Path(__file__).resolve().parents[2]
        original, bound, _ = replay.original_gate(source, Path("/private/frozen"))
        template = (source / replay.TEMPLATE).read_text()
        rebuilt = (
            "\n".join("      " + line if line else "" for line in original.splitlines())
            + "\n"
        )
        self.assertIn(rebuilt, template)
        self.assertIn("set -eux\n", bound)
        self.assertIn('echo "##vso[task.logissue type=error]', bound)
        self.assertIn('echo "$MEASURED_COVERAGE < $BASELINE" | bc -l', bound)
        self.assertEqual(
            bound,
            original.replace(
                "${{ parameters.tridentRepoDirectory }}", "/private/frozen"
            ).replace("${{ parameters.unitTestCoverageBaseline }}", "70"),
        )

    def test_changed_template_is_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            path = root / replay.TEMPLATE
            path.parent.mkdir(parents=True)
            path.write_text("changed original gate")
            with patch.object(
                replay.subprocess,
                "check_output",
                return_value=b"changed committed body",
            ), self.assertRaisesRegex(RuntimeError, "template hash"):
                replay.original_gate(root, root / "frozen")

    def test_exact_lf_and_crlf_checkout_cannot_change_canonical_gate_or_pin(self):
        source = Path(__file__).resolve().parents[2]
        canonical = subprocess.check_output(
            [
                "git",
                "-C",
                str(source),
                "cat-file",
                "blob",
                f"{replay.common.CANDIDATE}:{replay.TEMPLATE}",
            ]
        )
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            path = root / replay.TEMPLATE
            path.parent.mkdir(parents=True)
            outputs = []
            with patch.object(
                replay.subprocess, "check_output", return_value=canonical
            ):
                for content in (canonical, canonical.replace(b"\n", b"\r\n")):
                    path.write_bytes(content)
                    outputs.append(replay.original_gate(root, root / "frozen"))
                path.write_bytes(canonical.replace(b"BASELINE=", b"CHANGED="))
                with self.assertRaisesRegex(RuntimeError, "Working template differs"):
                    replay.original_gate(root, root / "frozen")
            self.assertEqual(outputs[0][:2], outputs[1][:2])
            self.assertEqual(outputs[0][2]["sha256"], outputs[1][2]["sha256"])
            self.assertNotEqual(
                outputs[0][2]["workingSha256"], outputs[1][2]["workingSha256"]
            )
            with patch.object(
                replay.subprocess,
                "check_output",
                return_value=canonical.replace(b"\n", b"\r\n"),
            ), self.assertRaisesRegex(RuntimeError, "committed coverage template hash"):
                replay.original_gate(root, root / "frozen")

    def test_incorrect_candidate_object_rejects(self):
        source = Path(__file__).resolve().parents[2]
        with patch.object(replay.common, "CANDIDATE", "0" * 40), self.assertRaises(
            subprocess.CalledProcessError
        ):
            replay.original_gate(source, Path("/private/frozen"))

    def archive(self, root, extra=None, generated_newer=True):
        archive = root / "source.tar.gz"
        with tarfile.open(archive, "w:gz") as package:
            for source, generated in replay.GENERATED_PAIRS:
                for name, mtime in (
                    (source, 10),
                    (generated, 20 if generated_newer else 10),
                ):
                    info = tarfile.TarInfo(f"bc-{replay.BC_VERSION}/{name}")
                    info.size = 1
                    info.mtime = mtime
                    package.addfile(info, io.BytesIO(b"x"))
            if extra:
                package.addfile(extra)
        return archive

    def test_release_generated_mtimes_survive(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            directory, metadata = replay.extract_bc(self.archive(root), root)
            self.assertEqual(directory.name, "bc-1.08.2")
            self.assertEqual(
                metadata["generated"]["bc/scan.c"]["mtimeNs"],
                [10_000_000_000, 20_000_000_000],
            )

    def test_escaping_and_symlink_archive_members_reject_before_extraction(self):
        for path, kind in (
            ("bc-1.08.2/../../escape", tarfile.REGTYPE),
            ("bc-1.08.2/link", tarfile.SYMTYPE),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                extra = tarfile.TarInfo(path)
                extra.type = kind
                extra.linkname = "/outside"
                with self.assertRaisesRegex(RuntimeError, "Unexpected member"):
                    replay.extract_bc(self.archive(root, extra), root)
                self.assertFalse((root / "bc-1.08.2").exists())

    def test_generated_sources_not_newer_is_explicit_failure(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            with self.assertRaisesRegex(RuntimeError, "not newer"):
                replay.extract_bc(self.archive(root, generated_newer=False), root)

    def test_missing_prerequisite_never_allocates_or_runs_gate(self):
        result = {}
        with patch.object(replay.shutil, "which", return_value=None), patch.object(
            replay.common, "allocate_tooling"
        ) as allocate, patch.dict(
            os.environ,
            {
                key: "1"
                for key in (
                    "GITHUB_RUN_ID",
                    "GITHUB_RUN_ATTEMPT",
                    "GITHUB_SHA",
                    "RUNNER_TEMP",
                )
            },
        ):
            replay.execute(Path("."), Path("."), result, lambda: None)
        allocate.assert_not_called()
        self.assertEqual(result["prerequisites"]["status"], "BLOCKED")

    def test_cleanup_error_retained_after_durable_poststate(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            reports = root / "trident-source-only-1-1"
            before = {"candidate": replay.common.CANDIDATE, "source": ""}

            def failing_cleanup(path):
                summary = json.loads((path / "summary.json").read_text())
                self.assertEqual(summary["cleanupPostState"], before)
                self.assertTrue(summary["cleanupPostStateVerified"])
                raise PermissionError("fixture cleanup error")

            env = {
                "RUNNER_TEMP": str(root),
                "GITHUB_RUN_ID": "1",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": "a" * 40,
                "SOURCE_CANDIDATE": replay.common.CANDIDATE,
            }
            with patch.dict(os.environ, env), patch(
                "sys.argv", ["replay", "--source", str(root), "--reports", str(reports)]
            ), patch.object(replay, "state", return_value=before), patch.object(
                replay, "execute"
            ), patch.object(
                replay.common, "cleanup_tooling", side_effect=failing_cleanup
            ):
                with self.assertRaisesRegex(PermissionError, "fixture cleanup"):
                    replay.main()
            result = json.loads((reports / "summary.json").read_text())
            self.assertEqual(result["cleanup"]["status"], "FAIL")
            self.assertIn("fixture cleanup error", result["cleanup"]["error"])


if __name__ == "__main__":
    unittest.main()
