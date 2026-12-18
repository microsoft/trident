import stat
import unittest

from harness import docker_data as runner
from harness.tests import test_docker_data


class DockerConfigModeTests(unittest.TestCase):
    """Extends the ported fixture, which stays byte-identical to the source."""

    fixture = test_docker_data.DockerStorageTests.fixture

    def test_restore_preserves_a_non_default_config_mode(self):
        with self.fixture() as fixture:
            _, _, reports, config, original, _, _, _ = fixture
            config.chmod(0o600)
            transaction = runner.Transaction(reports)
            transaction.prepare()
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
            runner.Transaction(reports).restore()
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
