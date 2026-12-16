import base64
import http.server
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import yaml


HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "collect_storage_inventory.sh"


class StorageInventoryTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.payload = self.root / "payload.json"
        self.arguments = self.root / "curl-args.json"
        self.config = self.root / "config.yaml"
        self.environment = dict(
            os.environ,
            PATH=f"{self.bin}:{os.defpath}",
            INVENTORY_PAYLOAD=str(self.payload),
            INVENTORY_CURL_ARGS=str(self.arguments),
            INVENTORY_LSBLK='sda /dev/sda disk 100G sata "Lab disk" \\ serial\tvalue\x01\x1b\r\n',
        )
        stub = f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

name = Path(sys.argv[0]).name
if name == "curl":
    Path(os.environ["INVENTORY_PAYLOAD"]).write_text(sys.stdin.read())
    Path(os.environ["INVENTORY_CURL_ARGS"]).write_text(json.dumps(sys.argv[1:]))
    sys.exit(int(os.environ.get("INVENTORY_CURL_EXIT", "0")))
elif name == "lsblk":
    print(os.environ["INVENTORY_LSBLK"], end="")
    if os.environ.get("INVENTORY_LSBLK_EXIT"):
        print("lsblk fixture failure", file=sys.stderr)
        sys.exit(int(os.environ["INVENTORY_LSBLK_EXIT"]))
elif name == "ls":
    print("nvme-secondary -> ../../nvme1n1")
elif name == "cat":
    print("Personalities : [raid1]")
elif name == "lspci":
    print("00:17.0 SATA controller: Fixture controller")
    print("00:02.0 VGA compatible controller: Fixture display")
elif name == "uname":
    print("fixture-kernel")
"""
        for command in ("curl", "lsblk", "ls", "cat", "lspci", "uname"):
            path = self.bin / command
            path.write_text(stub)
            path.chmod(0o755)

    def run_inventory(self, url="http://192.0.2.1:4000/logstream", quote=""):
        self.config.write_text(f"trident:\n  logstream: {quote}{url}{quote}\n")
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.config)],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_uploads_read_only_inventory_with_json_escaping(self):
        for quote in ("", "'", '"'):
            with self.subTest(quote=quote):
                result = self.run_inventory(quote=quote)
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(self.payload.read_text())
                self.assertEqual(payload["level"], "info")
                self.assertEqual(payload["target"], "installer-storage-inventory")
                self.assertIn(self.environment["INVENTORY_LSBLK"], payload["message"])
                self.assertIn("nvme-secondary -> ../../nvme1n1", payload["message"])
                self.assertIn("Personalities : [raid1]", payload["message"])
                self.assertIn("SATA controller: Fixture controller", payload["message"])
                self.assertNotIn("Fixture display", payload["message"])
                arguments = json.loads(self.arguments.read_text())
                self.assertEqual(arguments[-1], "http://192.0.2.1:4000/logstream")
                self.assertEqual(arguments[arguments.index("--max-time") + 1], "8")
                self.assertEqual(arguments[arguments.index("--retry") + 1], "2")
                self.assertEqual(arguments[arguments.index("--noproxy") + 1], "*")

    def test_upload_failure_does_not_fail_installation(self):
        self.environment["INVENTORY_CURL_EXIT"] = "28"
        result = self.run_inventory()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Block devices", result.stdout)
        self.assertIn("upload failed; continuing installation", result.stderr)

    def test_collection_error_is_reported_without_losing_other_inventory(self):
        self.environment["INVENTORY_LSBLK_EXIT"] = "1"
        result = self.run_inventory()
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(self.payload.read_text())
        self.assertIn("lsblk fixture failure", payload["message"])
        self.assertIn("Personalities : [raid1]", payload["message"])

    def test_missing_endpoint_does_not_fail_installation(self):
        result = self.run_inventory(url="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipping upload", result.stderr)
        self.assertFalse(self.payload.exists())

    def test_real_http_logstream_upload(self):
        (self.bin / "curl").unlink()
        payloads = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                payloads.append(
                    (
                        self.path,
                        self.headers.get("Content-Type"),
                        json.loads(
                            self.rfile.read(int(self.headers["Content-Length"]))
                        ),
                    )
                )
                self.send_response(201)
                self.end_headers()

            def log_message(self, *args):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                result = self.run_inventory(
                    url=f"http://127.0.0.1:{server.server_port}/logstream"
                )
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(payloads), 1)
        path, content_type, payload = payloads[0]
        self.assertEqual(path, "/logstream")
        self.assertEqual(content_type, "application/json")
        self.assertIn("SATA controller", payload["message"])


class StorageInventoryPipelineTests(unittest.TestCase):
    def test_service_override_embeds_helper_for_host_and_container(self):
        pipeline = yaml.safe_load((HERE / "baremetal-testing.yml").read_text())
        job = next(job for job in pipeline["stages"][0]["jobs"] if "steps" in job)
        step = next(
            step
            for step in job["steps"]
            if step.get("displayName") == "Write Netlaunch and netlisten configuration"
        )
        root = HERE.parents[3]
        slot = root / "tests/images/tailor/common/files/live-override-placeholder.conf"
        slot_capacity = slot.read_bytes().index(b"\n") + 1
        for runtime in ("host", "container"):
            with self.subTest(
                runtime=runtime
            ), tempfile.TemporaryDirectory() as scratch:
                scratch = Path(scratch)
                helper = scratch / SCRIPT.relative_to(root)
                helper.parent.mkdir(parents=True)
                shutil.copyfile(SCRIPT, helper)
                script = step["bash"].replace("${{ parameters.runtimeEnv }}", runtime)
                for macro, value in {
                    "TRIDENT_SOURCE_DIR": str(scratch),
                    "baremetal_controller.https_proxy": "http://proxy.example.test:8080",
                    "baremetal_controller.bmc_ip": "192.0.2.24",
                    "baremetal_controller.bmc_username": "fixture-user",
                    "baremetal_controller.bmc_password": "fixture-password",
                }.items():
                    script = script.replace("$(" + macro + ")", value)
                subprocess.run(["bash", "-n"], input=script, text=True, check=True)
                subprocess.run(
                    ["bash", "-s"],
                    input=script,
                    text=True,
                    cwd=scratch,
                    capture_output=True,
                    check=True,
                )
                config = yaml.safe_load(
                    (scratch / "baremetal-netlaunch.yaml").read_text()
                )
                override = config["iso"]["serviceOverride"]
                self.assertLessEqual(len(override.encode()), slot_capacity)
                prestarts = [
                    line.strip()
                    for line in override.splitlines()
                    if line.strip().startswith("ExecStartPre=")
                ]
                self.assertEqual(len(prestarts), 1)
                self.assertTrue(prestarts[0].startswith("ExecStartPre=-"))
                executable = shlex.split(prestarts[0].removeprefix("ExecStartPre=-"))
                self.assertEqual(executable[:2], ["/bin/bash", "-c"])
                self.assertNotIn("$", executable[2])
                self.assertNotIn("%", executable[2])
                bootstrap = shlex.split(executable[2])
                self.assertEqual(bootstrap[0], "echo")
                self.assertEqual(base64.b64decode(bootstrap[1]), SCRIPT.read_bytes())
                self.assertEqual(bootstrap[2:], ["|", "base64", "-d", "|", "/bin/bash"])
                self.assertIn("HTTPS_PROXY", override)
                self.assertEqual(
                    config["isoHttps"], {"listenPort": 4001, "selfSigned": True}
                )
