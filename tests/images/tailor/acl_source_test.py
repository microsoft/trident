import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class AclSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[3]
        templates = root / ".pipelines/templates/stages/testing_acl"
        path = templates / "image-jobs.yml"
        if not path.exists():
            path = templates / "vm_testing.yml"
        document = yaml.safe_load(path.read_text())
        jobs = document.get("jobs") or document["stages"][0]["jobs"]
        steps = next(
            job["steps"] for job in jobs if job.get("job") == "ResolveAclTemplate"
        )
        cls.selection = next(
            step["inputs"]["script"]
            for step in steps
            if step.get("displayName", "").startswith("Select latest successful")
        )
        cls.staging = next(
            step["bash"]
            for step in steps
            if step.get("displayName") == "Stage the unique ACL-T source image"
        )

    def run_selection(self, runs, fail_list=False):
        mock = r"""
az() {
  case "$1 $2" in
    "extension show") return 0 ;;
    "pipelines runs")
      if [[ "$MOCK_FAIL_LIST" == true ]]; then return 86; fi
      printf '%s\n' "$MOCK_BUILDS" ;;
    "devops invoke")
      local argument id
      for argument; do
        case "$argument" in runId=*) id="${argument#runId=}" ;; esac
      done
      jq -e --arg id "$id" '.[$id]' <<< "$MOCK_RUNS" ;;
    *) return 2 ;;
  esac
}
"""
        return subprocess.run(
            ["bash", "-c", mock + self.selection],
            env={
                **os.environ,
                "MOCK_BUILDS": json.dumps(list(runs)),
                "MOCK_RUNS": json.dumps(runs),
                "MOCK_FAIL_LIST": str(fail_list).lower(),
            },
            capture_output=True,
            text=True,
        )

    def source(self, identifier, **changes):
        run = {
            "id": identifier,
            "pipeline": {"id": 5304},
            "state": "completed",
            "result": "succeeded",
            "resources": {
                "repositories": {
                    "self": {"refName": "refs/heads/main"},
                    "azure_container_linux": {"refName": "refs/heads/aclmain"},
                }
            },
        }
        run.update(changes)
        return run

    def test_selects_first_matching_run_after_rejecting_incompatible_sources(self):
        wrong_ref = self.source(6)
        wrong_ref["resources"]["repositories"]["azure_container_linux"][
            "refName"
        ] = "refs/heads/other"
        runs = {
            "6": wrong_ref,
            "5": self.source(5, pipeline={"id": 42}),
            "4": self.source(4, id=99),
            "3": self.source(3, result="failed"),
            "2": self.source(2),
            "1": self.source(1),
        }
        result = self.run_selection(runs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("variable=ACL_TEMPLATE_RUN_ID]2", result.stdout)

    def test_no_matching_run_fails_without_emitting_a_selected_run(self):
        result = self.run_selection({"1": self.source(1, state="inProgress")})
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("variable=ACL_TEMPLATE_RUN_ID]", result.stdout)

    def test_list_failure_does_not_fall_back_to_an_arbitrary_run(self):
        result = self.run_selection({"1": self.source(1)}, fail_list=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("variable=ACL_TEMPLATE_RUN_ID]", result.stdout)

    def test_stages_only_a_unique_nonempty_image(self):
        for count, content in [(0, b""), (1, b""), (2, b"source"), (1, b"source")]:
            with self.subTest(count=count, content=content):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    source = root / "download"
                    output = root / "published"
                    source.mkdir()
                    output.mkdir()
                    destination = output / "acl_template_image.vhdx"
                    destination.write_bytes(b"previous")
                    for index in range(count):
                        directory = source / str(index)
                        directory.mkdir()
                        (directory / destination.name).write_bytes(content)
                    result = subprocess.run(
                        ["bash", "-c", self.staging],
                        env={
                            **os.environ,
                            "ACL_DOWNLOAD_DIR": str(source),
                            "ACL_OUTPUT_DIR": str(output),
                        },
                        capture_output=True,
                        text=True,
                    )
                    valid = count == 1 and bool(content)
                    self.assertEqual(result.returncode == 0, valid, result.stderr)
                    self.assertEqual(
                        destination.read_bytes(), content if valid else b"previous"
                    )
