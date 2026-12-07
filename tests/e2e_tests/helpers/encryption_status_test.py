from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import encryption_test


class CryptsetupStatusTests(unittest.TestCase):
    def output(self, size, in_use=True):
        state = "active and is in use" if in_use else "active"
        return (
            f"/dev/mapper/test-root is {state}.\n"
            "  type: LUKS2\n"
            "  cipher: aes-xts-plain64\n"
            f"  keysize: {size}\n"
        )

    def test_accepts_both_cryptsetup_bit_unit_formats(self):
        for size in ["512 bits", "512 [bits]"]:
            for in_use in [False, True]:
                with self.subTest(size=size, in_use=in_use):
                    with patch.object(
                        encryption_test,
                        "sudo",
                        return_value=self.output(size, in_use),
                    ) as command:
                        status = encryption_test.check_cryptsetup_status(
                            None, "test-root", in_use
                        )
                    self.assertEqual(status["keysize"], size)
                    command.assert_called_once_with(None, "cryptsetup status test-root")

    def test_rejects_wrong_sizes_units_and_unbalanced_brackets(self):
        for size in ["256 bits", "256 [bits]", "512 bytes", "512 [bits", "512bits"]:
            with self.subTest(size=size):
                with patch.object(
                    encryption_test, "sudo", return_value=self.output(size)
                ):
                    with self.assertRaisesRegex(AssertionError, "Expected keysize"):
                        encryption_test.check_cryptsetup_status(None, "test-root", True)


if __name__ == "__main__":
    unittest.main()
