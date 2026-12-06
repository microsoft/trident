from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import download


class BaseInputTests(unittest.TestCase):
    def source(self, destination):
        return SimpleNamespace(
            image=SimpleNamespace(path=destination, name="acl-t"),
            org="https://dev.azure.com/mariner-org/",
            project="ACL",
            pipeline_id=5304,
            artifact_name="drop_build_acl_template_amd64_customize_and_sign",
            filename="acl_template_image.vhdx",
            repository_name="acl-pipelines",
            repository_refs={
                "self": "refs/heads/main",
                "azure_container_linux": "refs/heads/aclmain",
            },
        )

    def test_selects_scheduled_run_matching_both_repository_refs(self):
        image = self.source(Path("unused"))

        def run(identifier, source):
            return {
                "id": identifier,
                "pipeline": {"id": 5304},
                "state": "completed",
                "result": "succeeded",
                "resources": {
                    "repositories": {
                        "self": {"refName": "refs/heads/main"},
                        "azure_container_linux": {"refName": source},
                    }
                },
            }

        with patch.object(
            download,
            "_az_json",
            side_effect=[
                [{"id": 2, "buildNumber": "new"}, {"id": 1, "buildNumber": "matching"}],
                run(2, "refs/heads/other"),
                run(1, "refs/heads/aclmain"),
            ],
        ) as invoke:
            self.assertEqual(download.select_pipeline_run(image)["id"], 1)
        self.assertIn("schedule", invoke.call_args_list[0].args[1])

    def test_rejects_successful_run_from_wrong_pipeline(self):
        image = self.source(Path("unused"))
        with patch.object(
            download,
            "_az_json",
            side_effect=[
                [{"id": 1, "buildNumber": "wrong"}],
                {
                    "id": 1,
                    "pipeline": {"id": 42},
                    "state": "completed",
                    "result": "succeeded",
                    "resources": {
                        "repositories": {
                            key: {"refName": ref}
                            for key, ref in image.repository_refs.items()
                        }
                    },
                },
            ],
        ):
            with self.assertRaises(RuntimeError):
                download.select_pipeline_run(image)

    def test_ambiguous_download_preserves_cached_base(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "base.vhdx"
            destination.write_bytes(b"cached fixture")
            image = self.source(destination)

            def populate(command, **kwargs):
                target = Path(command[command.index("--path") + 1])
                for name in ["one", "two"]:
                    (target / name).mkdir()
                    (target / name / image.filename).write_bytes(b"download fixture")

            with patch.object(
                download,
                "select_pipeline_run",
                return_value={"id": 1, "buildNumber": "test"},
            ), patch.object(download.subprocess, "run", side_effect=populate):
                with self.assertRaises(RuntimeError):
                    download.download_pipeline_artifact(image)
            self.assertEqual(destination.read_bytes(), b"cached fixture")


if __name__ == "__main__":
    unittest.main()
