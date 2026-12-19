import errno
import stat
import unittest
from unittest.mock import patch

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

    def test_damaged_report_summary_does_not_block_restore(self):
        with self.fixture() as fixture:
            _, _, reports, config, original, _, _, _ = fixture
            transaction = runner.Transaction(reports)
            transaction.prepare()
            (reports / "summary.json").write_text('{"truncated": ')
            runner.Transaction(reports).restore()
            self.assertEqual(config.read_bytes(), original)
            self.assertFalse(transaction.root.exists())
            self.assertFalse(list(transaction.root.parent.glob(".*.tmp")))

    def test_full_data_disk_does_not_block_restore(self):
        with self.fixture() as fixture:
            _, _, reports, config, original, _, _, _ = fixture
            transaction = runner.Transaction(reports)
            transaction.prepare()
            real = runner.common.write_json_atomic

            def full_disk(path, value):
                if path.name == "transaction.json":
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real(path, value)

            with patch.object(runner.common, "write_json_atomic", full_disk):
                runner.Transaction(reports).restore()
            self.assertEqual(config.read_bytes(), original)
            self.assertFalse(transaction.root.exists())

    def test_stale_temporary_file_does_not_block_restore(self):
        with self.fixture() as fixture:
            _, _, reports, config, original, _, _, _ = fixture
            transaction = runner.Transaction(reports)
            transaction.prepare()
            # What a run killed between creating and renaming its temp file leaves.
            (config.parent / ".trident-1-1").write_text("stale")
            runner.Transaction(reports).restore()
            self.assertEqual(config.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
