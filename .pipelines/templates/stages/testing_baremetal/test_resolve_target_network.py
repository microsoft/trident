import subprocess
import sys
import unittest
from pathlib import Path


class ResolverDiagnosticsTests(unittest.TestCase):
    def run_resolver(self, environment, max_parallel):
        return subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("resolve_target_network.py")),
                "--max-parallel",
                str(max_parallel),
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_reports_selected_target_and_preserves_pipeline_variables(self):
        for max_parallel, agent_variable, index, suffix in (
            (5, "AGENTNAME", "7", "_7"),
            (0, "AGENT_NAME", "7", "_7"),
            (1, "AGENTNAME", "unindexed", ""),
        ):
            with self.subTest(max_parallel=max_parallel):
                environment = {agent_variable: "trident-lab 7"}
                addresses = {
                    "baremetal_controller.oam_ip": "192.0.2.17",
                    "baremetal_controller.bmc_ip": "192.0.2.27",
                    "baremetal_controller.oam_mac": "00:11:22:33:44:55",
                }
                for name, value in addresses.items():
                    environment[(name + suffix).upper().replace(".", "_")] = value
                result = self.run_resolver(environment, max_parallel)
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertIn("Agent name: 'trident-lab 7'", lines)
                self.assertIn(f"Max parallel: {max_parallel}", lines)
                self.assertIn(f"Target index: {index}", lines)
                for name, value in addresses.items():
                    self.assertIn(f"Resolved {name}: {value!r}", lines)
                    self.assertIn(
                        f"##vso[task.setvariable variable={name}]{value}", lines
                    )

    def test_failed_resolution_still_reports_agent_and_parallelism(self):
        result = self.run_resolver({"AGENTNAME": "trident-lab 7"}, 5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Agent name: 'trident-lab 7'", result.stdout)
        self.assertIn("Max parallel: 5", result.stdout)
        self.assertIn(
            "baremetal_controller.oam_ip_7 is missing or empty", result.stderr
        )
        self.assertNotIn("##vso[task.setvariable", result.stdout)
