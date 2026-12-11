import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import verify


class VerificationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tailor-e2e-verify-")
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.artifacts = self.workspace / "artifacts"
        self.artifacts.mkdir()

    def plan(self, appliance=True, flavor=None):
        if appliance:
            cells = [
                {"image": "appliance", "slug": "appliance_net_amd64_cosi"},
                {"image": "appliance", "slug": "appliance_min_amd64_raw"},
            ]
            if flavor is not None:
                cells = [cell for cell in cells if f"_{flavor}_" in cell["slug"]]
        else:
            cells = [
                {"image": "base-os", "slug": "base-os_amd64_raw"},
                {"image": "derived", "slug": "derived_amd64_cosi"},
            ]
        names = [verify.EXPECTED_ARTIFACTS[cell["slug"]] for cell in cells]
        for name in names:
            data = (
                verify.ZSTD_MAGIC + b"synthetic frame"
                if name.endswith(".zst")
                else b"image"
            )
            (self.artifacts / name).write_bytes(data)
        return {
            "cells": cells,
            "steps": [{"output": f"artifacts/{name}"} for name in names],
        }

    def matrix_responses(self):
        return [
            "appliance_net_amd64_cosi\nappliance_min_amd64_raw\n",
            "appliance_net_amd64_vhd\n",
            "optional-output_amd64_vhd\n",
        ]

    def test_valid_artifacts_for_both_real_jobs(self):
        for appliance in [True, False]:
            with self.subTest(appliance=appliance), patch(
                "verify.subprocess.run"
            ) as run:
                verify.verify_artifacts(
                    self.plan(appliance), self.workspace, owner=os.getuid()
                )
                if appliance:
                    run.assert_called_once_with(
                        [
                            "zstd",
                            "-t",
                            str(self.artifacts / "appliance_min_amd64_raw.raw.zst"),
                        ],
                        check=True,
                    )
                else:
                    run.assert_not_called()

    def test_split_appliance_coordinates_verify_only_their_own_artifacts(self):
        for flavor in ["net", "min"]:
            with self.subTest(flavor=flavor), patch("verify.subprocess.run") as run:
                plan = self.plan(flavor=flavor)
                verify.verify_artifacts(plan, self.workspace, owner=os.getuid())
                self.assertEqual(run.call_count, int(flavor == "min"))
                for step in plan["steps"]:
                    (self.workspace / step["output"]).unlink()

    def test_producer_and_consumer_cannot_be_split(self):
        plan = self.plan(appliance=False)
        plan["cells"].pop()
        with self.assertRaisesRegex(RuntimeError, "must stay together"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())

    def test_unexpected_images_or_planned_outputs_fail(self):
        plan = self.plan()
        plan["cells"] = [{"image": "unexpected", "slug": "unexpected"}]
        with self.assertRaisesRegex(RuntimeError, "unexpected job cells"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())
        plan = self.plan()
        plan["steps"].pop()
        with self.assertRaisesRegex(RuntimeError, "unexpected planned artifacts"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())

    def test_missing_empty_or_wrongly_owned_artifacts_fail(self):
        plan = self.plan()
        artifact = self.artifacts / "appliance_net_amd64_cosi.cosi"
        artifact.unlink()
        with self.assertRaises(FileNotFoundError):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())
        artifact.touch()
        with self.assertRaisesRegex(RuntimeError, "missing content"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())
        artifact.write_bytes(b"image")
        with self.assertRaisesRegex(RuntimeError, "runner ownership"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid() + 1)

    def test_unremoved_original_invalid_magic_or_bad_zstd_frame_fail(self):
        plan = self.plan()
        compressed = self.artifacts / "appliance_min_amd64_raw.raw.zst"
        original = compressed.with_suffix("")
        original.touch()
        with self.assertRaisesRegex(RuntimeError, "uncompressed original"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())
        original.unlink()
        compressed.write_bytes(b"invalid")
        with self.assertRaisesRegex(RuntimeError, "not a zstd stream"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())
        compressed.write_bytes(verify.ZSTD_MAGIC + b"corrupt")
        with patch(
            "verify.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["zstd", "-t"]),
        ), self.assertRaises(subprocess.CalledProcessError):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())

    def test_consumer_older_than_producer_fails(self):
        plan = self.plan(appliance=False)
        os.utime(self.artifacts / "base-os_amd64_raw.raw", ns=(20, 20))
        os.utime(self.artifacts / "derived_amd64_cosi.cosi", ns=(10, 10))
        with self.assertRaisesRegex(RuntimeError, "predates"):
            verify.verify_artifacts(plan, self.workspace, owner=os.getuid())

    def test_skipped_output_inventory_selection_and_artifacts(self):
        for failure in ["none", "inventory", "explicit", "artifact"]:
            with self.subTest(failure=failure):
                responses = self.matrix_responses()
                if failure == "inventory":
                    responses[0] += "appliance_net_amd64_vhd\n"
                if failure == "explicit":
                    responses[1] = ""
                if failure == "artifact":
                    (self.artifacts / "optional-output_amd64_vhd.vhd").touch()
                with patch("verify.subprocess.check_output", side_effect=responses):
                    if failure == "none":
                        verify.verify_skipped_outputs(Path("tailor"), self.workspace)
                    else:
                        with self.assertRaises(RuntimeError):
                            verify.verify_skipped_outputs(
                                Path("tailor"), self.workspace
                            )

    def test_scratch_allows_only_the_runner_owned_lock(self):
        scratch = self.workspace / "scratch"
        verify.verify_scratch(scratch, owner=os.getuid())
        lock = scratch / ".tailor-lock"
        lock.mkdir(parents=True)
        (lock / "build.lock").touch()
        verify.verify_scratch(scratch, owner=os.getuid())
        leftover = scratch / "cell"
        leftover.mkdir()
        with self.assertRaisesRegex(RuntimeError, "not reaped"):
            verify.verify_scratch(scratch, owner=os.getuid())
        leftover.rmdir()
        with self.assertRaisesRegex(RuntimeError, "not owned"):
            verify.verify_scratch(scratch, owner=os.getuid() + 1)


if __name__ == "__main__":
    unittest.main()
