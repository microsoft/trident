from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness import common, publish as runner

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
CONSOLE_ARGS = ("console=ttyS0", "systemd.log_level=info")


class PublishTests(unittest.TestCase):
    def reports(self, directory):
        root = Path(directory).resolve()
        reports, docker = root / "reports", root / "docker"
        reports.mkdir()
        docker.mkdir()
        return reports, docker

    def test_serial_is_sanitized_scanned_and_checks_kernel_arguments(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source, output = root / "serial.log", root / "safe.log"
            arguments = "console=tty0 " + " ".join(CONSOLE_ARGS)
            raw = (
                b"\x1b[31m[ 0.0] Command line: "
                + arguments.encode()
                + b"\x1b[0m\x00\n\xff"
            )
            source.write_bytes(raw)
            receipt = runner.project_serial(source, output, CONSOLE_ARGS)
            self.assertEqual(receipt["kernelArgumentsStatus"], "PASS")
            self.assertEqual(receipt["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertIn("invalid-utf8-replaced-with-U+FFFD", receipt["transforms"])
            self.assertNotIn(b"\x1b", output.read_bytes())
            self.assertNotIn(b"\0", output.read_bytes())
            source.write_text("Command line: " + arguments.replace("ttyS0", "ttyS1"))
            output.unlink()
            self.assertEqual(
                runner.project_serial(source, output, CONSOLE_ARGS)[
                    "kernelArgumentsStatus"
                ],
                "FAIL",
            )
            self.assertNotIn(
                "kernelArgumentsStatus", runner.project_serial(source, output)
            )

    def test_serial_redacts_pem_pgp_blocks_neighbors_and_credentials_only(self):
        for label in ("RSA PRIVATE KEY", "PGP PRIVATE KEY BLOCK", "CERTIFICATE"):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as name:
                reports, docker = self.reports(name)
                source, output = (
                    reports.parent / "serial.log",
                    reports / "vm-serial.log",
                )
                lines = [
                    "safe start",
                    "before two",
                    "before one",
                    f"-----BEGIN {label}-----",
                    "opaque base64 payload",
                    f"-----END {label}-----",
                    "after one",
                    "after two",
                    "safe middle",
                    "gap one",
                    "gap two",
                    "Authorization: Bearer sensitive-value",
                    "trailing one",
                    "trailing two",
                    "safe end",
                ]
                raw = "\n".join(lines).encode()
                source.write_bytes(raw)
                receipt = runner.project_serial(source, output)
                actual = output.read_text().splitlines()
                for index in (*range(1, 8), *range(9, 14)):
                    self.assertTrue(
                        actual[index].startswith(f"[REDACTED line {index + 1}:")
                    )
                for index in (0, 8, 14):
                    self.assertEqual(actual[index], lines[index])
                counts = receipt["lineCounts"]["raw"]["matchedLineCounts"]
                self.assertEqual(
                    (counts["pem-block"], counts["secret-signature"]), (3, 1)
                )
                self.assertEqual(receipt["redactedSha256"], common.digest(output))
                self.assertEqual(
                    runner.publish(reports, {"docker": docker})["status"], "PASS"
                )
                published = reports / "published"
                manifest = json.loads(
                    (published / "publication-manifest.json").read_text()
                )
                self.assertEqual(
                    manifest["job-vm-serial.log"]["serialProjection"], receipt
                )
                for path in published.iterdir():
                    self.assertNotIn(b"sensitive-value", path.read_bytes())
                    self.assertNotIn(b"opaque base64 payload", path.read_bytes())

    def test_serial_rescans_after_redaction_and_handles_split_secrets(self):
        with tempfile.TemporaryDirectory() as name:
            source, output = Path(name) / "serial.log", Path(name) / "safe.log"
            source.write_bytes(b"password=still-sensitive")
            with patch.object(
                runner, "redact_serial_lines", side_effect=lambda data: (data, {})
            ):
                with self.assertRaises(runner.ReportRefused):
                    runner.project_serial(source, output)
            self.assertFalse(output.exists())
            receipt = json.loads(output.with_suffix(".redaction.json").read_text())
            self.assertNotIn("still-sensitive", json.dumps(receipt))
        for data in (
            b"prefix\npassword=\nvalue\nsuffix",
            b"prefix\npass\x00word=value\nsuffix",
            b"prefix\n-----BEGIN PGP SECRET KEY BLOCK-----\nunclosed payload\nsuffix",
        ):
            with self.subTest(data=data):
                redacted, _ = runner.redact_serial_lines(data)
                text, _ = runner.sanitized_text(redacted)
                redacted, _ = runner.redact_serial_lines(text.encode())
                self.assertFalse(runner.secret_rules(redacted))
                self.assertNotIn(b"value", redacted)
                self.assertNotIn(b"unclosed payload", redacted)

    def test_pem_block_ssh_key_and_cosi_payload_are_never_published(self):
        pem = b"-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
        ssh = b"-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjE=\n"
        with tempfile.TemporaryDirectory() as name:
            reports, docker = self.reports(name)
            (reports.parent / "vm-serial.log").write_bytes(b"boot\n" + pem + b"login\n")
            runner.project_serial(
                reports.parent / "vm-serial.log", reports / "vm-serial.log"
            )
            (reports / "id_rsa.log").write_bytes(ssh)
            (reports / "image.cosi").write_bytes(b"\x28\xb5\x2f\xfd" + b"\0" * 64)
            result = runner.publish(reports, {"docker": docker})
            refused = {item["path"]: item["rules"] for item in result["files"]}
            self.assertEqual(
                refused,
                {
                    "job/id_rsa.log": ["key-signature"],
                    "job/image.cosi": ["payload-type"],
                },
            )
            published = reports / "published"
            for path in published.iterdir():
                content = path.read_bytes()
                self.assertNotIn(b"MIIB", content)
                self.assertNotIn(b"b3BlbnNzaC1rZXktdjE=", content)
                self.assertNotIn(b"\x28\xb5\x2f\xfd", content)
            self.assertFalse((published / "job-image.cosi").exists())
            self.assertEqual(result["status"], "FAIL")

    def test_refused_files_are_listed_by_hash_while_safe_reports_publish(self):
        for data, rule in (
            (b"raw\0disk", "binary"),
            (b"\xff\xfe", "binary"),
            (b"ghp_" + b"A" * 36, "secret-signature"),
        ):
            with self.subTest(rule=rule), tempfile.TemporaryDirectory() as name:
                reports, docker = self.reports(name)
                (reports / "console.log").write_bytes(data)
                (reports / "summary.json").write_text('{"status":"FAIL"}')
                (docker / "safe.log").write_text("restore verified")
                result = runner.publish(reports, {"docker": docker})
                self.assertEqual(
                    result["files"],
                    [
                        {
                            "path": "job/console.log",
                            "bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "rules": [rule],
                        }
                    ],
                )
                published = reports / "published"
                self.assertFalse((published / "job-console.log").exists())
                self.assertTrue((published / "job-summary.json").exists())
                self.assertEqual(
                    (published / "docker-safe.log").read_text(), "restore verified"
                )
                self.assertEqual(
                    json.loads((published / "refusal-manifest.json").read_text()),
                    result,
                )

    def test_long_multibyte_serial_projection_is_stable_on_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            source = reports.parent / "serial.log"
            source.write_text("\U0001f642" * 80000 + "a")
            receipt = runner.project_serial(source, reports / "vm-serial.log")
            self.assertLessEqual(receipt["publishedBytes"], runner.MAX_PROJECTED_TEXT)
            (reports / "vm-serial.log").read_text(encoding="utf-8")
            self.assertEqual(runner.publish(reports)["status"], "PASS")

    def test_escape_hidden_key_in_stream_gets_no_sanitized_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            (reports / "console.stdout").write_bytes(
                b"\x1b]-----BEGIN OPENSSH PRIVATE KEY-----\x07\nb3BlbnNzaC1rZXk=\n"
                b"\x1b]-----END OPENSSH PRIVATE KEY-----\x07\n"
            )
            with redirect_stdout(io.StringIO()):
                result = runner.publish(reports)
            self.assertEqual(result["files"][0]["rules"], ["key-signature"])
            for path in (reports / "published").iterdir():
                self.assertNotIn(b"b3BlbnNzaC1rZXk=", path.read_bytes())

    def test_putty_key_is_redacted_through_its_mac_or_end_of_file(self):
        key = [
            "PuTTY-User-Key-File-3: ssh-ed25519",
            "Encryption: none",
            "Comment: fixture",
            "Public-Lines: 1",
            "AAAApublic",
            "Private-Lines: 1",
            "AAAAprivatepayload",
            "Private-MAC: 0f0f",
        ]
        for tail, kept in (
            (["after one", "after two", "safe end"], "safe end"),
            ([], None),
        ):
            with self.subTest(closed=bool(tail)):
                lines = ["safe start", "x", "y", *key[: len(key) if tail else 7], *tail]
                redacted, counts = runner.redact_serial_lines("\n".join(lines).encode())
                self.assertNotIn(b"privatepayload", redacted)
                self.assertNotIn(b"Private-MAC: 0f0f", redacted)
                self.assertTrue(redacted.startswith(b"safe start"))
                if kept:
                    self.assertTrue(redacted.endswith(kept.encode()))
                self.assertIn("key-block", counts["matchedLineCounts"])

    def test_hidden_key_header_next_to_a_credential_is_redacted(self):
        data = (
            b"password=fixture-value\ncontext\n-----BE\0GIN OPENSSH PRIVATE KEY-----\n"
            b"b3BlbnNzaC1rZXktYm9keQ==\nbodytwo\n-----END OPENSSH PRIVATE KEY-----\na1\na2\nsafe"
        )
        with tempfile.TemporaryDirectory() as name:
            source, output = Path(name) / "serial.log", Path(name) / "safe.log"
            source.write_bytes(data)
            runner.project_serial(source, output)
            published = output.read_bytes()
        self.assertNotIn(b"b3BlbnNzaC1rZXktYm9keQ==", published)
        self.assertNotIn(b"bodytwo", published)
        self.assertTrue(published.endswith(b"safe"))

    def test_putty_footer_text_inside_a_comment_does_not_end_redaction(self):
        data = "\n".join(
            [
                "safe",
                "x",
                "y",
                "PuTTY-User-Key-File-3: ssh-ed25519",
                "Comment: fixture Private-MAC: not-the-footer",
                "Public-Lines: 1",
                "AAAApublic",
                "Private-Lines: 1",
                "AAAAprivatepayload",
                "Private-MAC: 0f0f",
                "a1",
                "a2",
                "safe end",
            ]
        ).encode()
        redacted, _ = runner.redact_serial_lines(data)
        self.assertNotIn(b"privatepayload", redacted)
        self.assertTrue(redacted.endswith(b"safe end"))

    def test_credential_bearing_file_names_are_never_published(self):
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            for name in (
                "password=fixture-only-value.log",
                "token=fixture-only-value.bin",
            ):
                (reports / name).write_text("harmless")
            (reports / "safe.log").write_text("ok")
            result = runner.publish(reports)
            self.assertEqual(
                [item["rules"] for item in result["files"]], [["name-signature"]] * 2
            )
            for path in (reports / "published").iterdir():
                self.assertNotIn("fixture-only-value", path.name)
                self.assertNotIn(b"fixture-only-value", path.read_bytes())

    def test_nul_split_osc_wrapped_key_header_is_caught(self):
        header = b"\x1b]-----BE\0GIN OPENSSH PRIVATE KEY-----\x07"
        data = (
            b"boot\nx\ny\n"
            + header
            + b"\nb3BlbnNzaC1ib2R5\nbody2\n"
            + (b"-----END OPENSSH PRIVATE KEY-----\na1\na2\nsafe")
        )
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            serial = reports.parent / "s.log"
            serial.write_bytes(data)
            runner.project_serial(serial, reports / "vm-serial.log")
            (reports / "console.stdout").write_bytes(data)
            with redirect_stdout(io.StringIO()):
                result = runner.publish(reports)
            self.assertIn("key-signature", result["files"][0]["rules"])
            for path in (reports / "published").iterdir():
                self.assertNotIn(b"b3BlbnNzaC1ib2R5", path.read_bytes())

    def test_credential_named_junit_is_critical(self):
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            (reports / "a-safe.log").write_text("safe")
            (reports / "token=fixture-only-value.xml").write_text("<x/>")
            result = runner.publish(reports)
            self.assertTrue(result["critical"])
            self.assertEqual(
                [p.name for p in (reports / "published").iterdir()],
                ["refusal-manifest.json"],
            )

    def test_sentinel_prefixed_credentials_are_detected(self):
        for value, found in (
            (b'{"password":"true-sensitive-value"}', True),
            (b"token=nullify-me", True),
            (b'{"password": true, "token": null}', False),
            (b"password=none", False),
        ):
            with self.subTest(value=value):
                self.assertEqual(bool(runner.secret_rules(value)), found)

    def test_unread_junit_or_summary_is_also_critical(self):
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            (reports / "a-safe.log").write_text("safe but must not publish")
            (reports / "summary.json").write_bytes(b" " * (runner.MAX_STRUCTURED + 1))
            result = runner.publish(reports)
            self.assertTrue(result["critical"])
            self.assertEqual(result["files"][0]["rules"], ["oversize"])
            self.assertEqual(
                [path.name for path in (reports / "published").iterdir()],
                ["refusal-manifest.json"],
            )

    def test_refused_junit_or_summary_publishes_only_refusal_manifest(self):
        for name in ("z-junit.xml", "summary.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                reports, docker = self.reports(directory)
                (reports / "a-safe.log").write_text("safe but must not publish")
                (reports / name).write_bytes(b"raw\0critical")
                result = runner.publish(reports, {"docker": docker})
                self.assertTrue(result["critical"])
                self.assertEqual(
                    [path.name for path in (reports / "published").iterdir()],
                    ["refusal-manifest.json"],
                )

    def test_binary_stream_publishes_sanitized_text_with_exact_provenance(self):
        data = (
            b"\x1b[31mtrident ERROR\x1b[0m\0: failure\r\nlastError\tbad\xff\n"
            b"\x1b]0;title\x07\x1bPignored VT payload\x1b\\okay\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            (reports / "console.stdout").write_bytes(data)
            with redirect_stdout(io.StringIO()):
                result = runner.publish(reports)
            published = reports / "published"
            text = (published / "job-console.stdout.sanitized.txt").read_text()
            self.assertEqual(
                text, "trident ERROR: failure\nlastError\tbad\ufffd\nokay\n"
            )
            entry = json.loads((published / "publication-manifest.json").read_text())[
                "job-console.stdout.sanitized.txt"
            ]
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(
                entry["publishedSha256"], hashlib.sha256(text.encode()).hexdigest()
            )
            self.assertEqual(result["refused"], 1)

    def test_secret_anywhere_in_stream_blocks_sanitized_copy_and_echo(self):
        # Fixture text only; the name avoids a scanner's name-based heuristic.
        for sample in (
            b"-----BE\0GIN OPENSSH PRI\x1b[31mVATE KEY-----",
            b"password='fixture-credential'",
            b"x" * runner.MAX_PROJECTED_TEXT + b"\nclient_secret=fixture-credential",
        ):
            with self.subTest(
                prefix=sample[:12]
            ), tempfile.TemporaryDirectory() as name:
                reports, _ = self.reports(name)
                path = reports / "guest-scenario.stdout"
                path.write_bytes(b"trident ERROR useful detail\0\n" + sample)
                with redirect_stdout(io.StringIO()) as output:
                    result = runner.publish(reports)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(
                    sorted(p.name for p in (reports / "published").iterdir()),
                    ["publication-manifest.json", "refusal-manifest.json"],
                )
                self.assertTrue(result["diagnostics"][0]["rules"])

    def test_diagnostics_are_capped_across_streams_before_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            reports, _ = self.reports(directory)
            lines = [
                "\x1b[31mtrident ERROR failure\x1b[0m",
                "lastError: fixture",
                "access denied",
            ] + ["trident WARN " + "x" * 5000] * 400
            for suffix in ("stderr", "stdout"):
                (reports / f"guest.{suffix}").write_text("\n".join(lines))
            with redirect_stdout(io.StringIO()) as output:
                result = runner.publish(reports)
            emitted = output.getvalue().splitlines()
            self.assertEqual(len(emitted), runner.MAX_DIAGNOSTIC_LINES)
            self.assertTrue(
                all("\x1b" not in line and len(line) < 4300 for line in emitted)
            )
            self.assertEqual(sum(r["matchedLines"] for r in result["diagnostics"]), 806)

    def test_refusal_receipts_merge_and_invalid_receipts_fail(self):
        record = {
            "path": "storm/vm/serial.log",
            "bytes": 3,
            "sha256": "a" * 64,
            "rules": ["key-signature"],
        }
        for records, valid in (
            ([record], True),
            ([dict(record, path="../x")], False),
            ([dict(record, rules=["other"])], False),
        ):
            with self.subTest(valid=valid), tempfile.TemporaryDirectory() as name:
                reports, _ = self.reports(name)
                (reports / "storm-refusals.json").write_text(json.dumps(records))
                if valid:
                    self.assertEqual(runner.publish(reports)["files"], records)
                else:
                    with self.assertRaisesRegex(
                        RuntimeError, "Invalid refusal receipt"
                    ):
                        runner.publish(reports)

    def test_unterminated_escape_only_removes_its_own_line(self):
        text, transforms = runner.sanitized_text(
            b"before\nnoise \x1b]0;title never ends\nkept line\n\x1bPdcs\nlast"
        )
        self.assertEqual(text, "before\nnoise \nkept line\n\nlast")
        self.assertIn("ansi-vt-sequences-removed", transforms)

    def test_oversize_special_and_unreadable_files_are_refused_without_reading(self):
        with tempfile.TemporaryDirectory() as name:
            reports, _ = self.reports(name)
            (reports / "huge.json").write_bytes(
                b"[" + b" " * runner.MAX_STRUCTURED + b"]"
            )
            os.mkfifo(reports / "pipe.log")
            locked = reports / "locked.log"
            locked.write_text("secret-free but unreadable")
            locked.chmod(0)
            (reports / "safe.log").write_text("ok")
            try:
                with redirect_stdout(io.StringIO()):
                    result = runner.publish(reports)
            finally:
                locked.chmod(0o600)
            rules = {item["path"]: item["rules"] for item in result["files"]}
            expected = {
                "job/huge.json": ["oversize"],
                "job/pipe.log": ["special-file"],
            }
            if os.getuid() != 0:
                expected["job/locked.log"] = ["unreadable"]
            self.assertEqual(rules, expected)
            self.assertTrue(all("sha256" not in item for item in result["files"]))
            self.assertEqual((reports / "published/job-safe.log").read_text(), "ok")

    def test_root_files_keep_their_name_and_leftover_attempt_is_replaced(self):
        with tempfile.TemporaryDirectory() as name:
            reports, docker = self.reports(name)
            (reports / "e2e-results.json").write_text('{"status": "passed"}')
            (reports / "publishing").mkdir()
            (reports / "publishing" / "stale.log").write_text("from a killed attempt")
            result = runner.publish(
                reports, {"docker": docker}, root_files=("e2e-results.json",)
            )
            published = reports / "published"
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(
                sorted(p.name for p in published.iterdir()),
                [
                    "e2e-results.json",
                    "publication-manifest.json",
                    "refusal-manifest.json",
                ],
            )
            with self.assertRaisesRegex(RuntimeError, "already published"):
                runner.publish(reports)
        for extra, roots in (
            ({"job-x": Path("/")}, ()),
            ({}, ("refusal-manifest.json",)),
        ):
            with self.subTest(
                extra=extra, roots=roots
            ), tempfile.TemporaryDirectory() as name:
                reports, _ = self.reports(name)
                with self.assertRaisesRegex(RuntimeError, "prefix|root file"):
                    runner.publish(reports, extra, roots)

    def test_lane_receipt_listing_a_junit_is_critical(self):
        record = {
            "path": "storm/vm/junit.xml",
            "bytes": 3,
            "sha256": "a" * 64,
            "rules": ["binary"],
        }
        with tempfile.TemporaryDirectory() as name:
            reports, _ = self.reports(name)
            (reports / "a-safe.log").write_text("safe")
            (reports / "storm-refusals.json").write_text(json.dumps([record]))
            result = runner.publish(reports)
            self.assertTrue(result["critical"])
            self.assertEqual(
                [p.name for p in (reports / "published").iterdir()],
                ["refusal-manifest.json"],
            )

    def test_escaped_credential_in_a_lane_receipt_is_not_published(self):
        escaped = r"storm/pass\u0077ord=fixture-only-value.log"
        receipt = (
            '[{"path": "%s", "bytes": 3, "sha256": "%s", "rules": ["binary"]}]'
            % (escaped, "a" * 64)
        )
        with tempfile.TemporaryDirectory() as name:
            reports, _ = self.reports(name)
            (reports / "storm-refusals.json").write_text(receipt)
            result = runner.publish(reports)
            self.assertEqual(result["files"][0]["path"], "job/storm-refusals.json")
            self.assertIn("secret-signature", result["files"][0]["rules"])
            for path in (reports / "published").iterdir():
                self.assertNotIn(b"fixture-only-value", path.read_bytes())

    def test_cli_fails_after_publishing_safe_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            reports, docker = self.reports(directory)
            (reports / "unsafe.log").write_bytes(b"binary\0log")
            (docker / "safe.log").write_text("ok")
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "harness.publish",
                    "--reports",
                    str(reports),
                    "--extra",
                    f"docker={docker}",
                ],
                capture_output=True,
                cwd=PACKAGE_ROOT,
                env={**os.environ, "PYTHONPATH": str(PACKAGE_ROOT)},
            )
            self.assertEqual(
                (result.returncode, result.stdout, result.stderr), (1, b"", b"")
            )
            self.assertTrue((reports / "published/docker-safe.log").exists())


if __name__ == "__main__":
    unittest.main()
