import io
import json
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

import host_metadata as metadata


class MetadataTests(unittest.TestCase):
    def read(self, body):
        response = MagicMock()
        response.read.return_value = body
        response.__enter__.return_value = response
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(
            metadata.urllib.request, "build_opener", return_value=opener
        ) as build:
            result = metadata.read_metadata(metadata.IMAGE_ENDPOINT)
        self.assertEqual(build.call_args.args[0].proxies, {})
        self.assertIsInstance(build.call_args.args[1], metadata.NoRedirects)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Metadata"), "true")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 1)
        response.read.assert_called_once_with(metadata.MAX_RESPONSE + 1)
        return result

    def test_only_fixed_instance_and_event_endpoints(self):
        with self.assertRaises(ValueError):
            metadata.read_metadata(
                "http://169.254.169.254/metadata/identity/oauth2/token"
            )
        handler = metadata.NoRedirects()
        self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, "other"))

    def test_response_boundary_and_invalid_json_are_explicit(self):
        for body, error in (
            (b"x" * (metadata.MAX_RESPONSE + 1), "response-too-large"),
            (b"secret response", "invalid-json"),
            (b"[]", "invalid-object"),
        ):
            result = self.read(body)
            self.assertEqual(result, {"status": "error", "error": error})

    def test_transport_error_never_exports_response(self):
        opener = MagicMock()
        opener.open.side_effect = urllib.error.HTTPError(
            metadata.IMAGE_ENDPOINT, 403, "secret message", {}, io.BytesIO(b"secret")
        )
        with patch.object(metadata.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(
                metadata.read_metadata(metadata.IMAGE_ENDPOINT),
                {"status": "unavailable", "error": "http-status", "code": 403},
            )

    def test_image_fields_only_and_latest_is_not_immutable(self):
        data = {
            "version": "latest",
            "publisher": "Microsoft",
            "secret": "do-not-export",
        }
        with patch.object(
            metadata, "read_metadata", return_value={"status": "ok", "data": data}
        ):
            result = metadata.image_reference()
        self.assertFalse(result["immutable_version_available"])
        self.assertNotIn("do-not-export", json.dumps(result))
        self.assertEqual(set(result["image"]), set(metadata.IMAGE_FIELDS))

    def test_exact_version_or_versioned_id_qualifies_but_invalid_fields_do_not(self):
        for data in (
            {"version": "latest", "exactVersion": "2026.12.05"},
            {"id": "/galleries/runner/images/linux/versions/2026.12.05"},
        ):
            with patch.object(
                metadata, "read_metadata", return_value={"status": "ok", "data": data}
            ):
                self.assertTrue(
                    metadata.image_reference()["immutable_version_available"]
                )
        with patch.object(
            metadata,
            "read_metadata",
            return_value={"status": "ok", "data": {"id": "secret?token=abc"}},
        ):
            result = metadata.image_reference()
        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["image"]["id"])
        self.assertNotIn("token", json.dumps(result))
        for data in (
            {"exactVersion": "latest"},
            {"version": "preview"},
            {"id": "/versions/..."},
        ):
            with patch.object(
                metadata, "read_metadata", return_value={"status": "ok", "data": data}
            ):
                self.assertFalse(
                    metadata.image_reference()["immutable_version_available"]
                )

    def test_events_allowlist_excludes_ids_resources_and_descriptions(self):
        event = {
            "EventType": "Redeploy",
            "EventSource": "Platform",
            "NotBefore": "Fri, 05 Dec 2026 06:30:00 GMT",
            "EventId": "secret-id",
            "Resources": ["private-vm"],
            "Description": "private-text",
        }
        with patch.object(
            metadata,
            "read_metadata",
            return_value={"status": "ok", "data": {"Events": [event]}},
        ):
            result = metadata.scheduled_events()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["events"]), 1)
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("secret", json.dumps(result))

    def test_events_absence_unknown_or_truncated_is_not_no_events(self):
        for data in ({}, {"Events": [{}]}, {"Events": [{}] * 17}):
            with patch.object(
                metadata, "read_metadata", return_value={"status": "ok", "data": data}
            ):
                self.assertEqual(metadata.scheduled_events()["status"], "error")
        with patch.object(
            metadata,
            "read_metadata",
            return_value={"status": "unavailable", "error": "transport"},
        ):
            self.assertEqual(metadata.scheduled_events()["status"], "unavailable")

    def test_host_provenance_selects_only_os_image_and_exact_package_fields(self):
        packages = MagicMock()
        packages.returncode = 1
        packages.stdout = "systemd 249.11-0ubuntu3\nother-package private-value\n"
        with (
            patch.dict(
                metadata.os.environ,
                {"ImageOS": "ubuntu22", "ImageVersion": "invalid?secret"},
                clear=True,
            ),
            patch.object(
                metadata.platform,
                "freedesktop_os_release",
                return_value={
                    "ID": "ubuntu",
                    "VERSION_ID": "22.04",
                    "UNRELATED": "private-os",
                },
            ),
            patch.object(metadata.subprocess, "run", return_value=packages) as run,
        ):
            result = metadata.host_versions()
        self.assertEqual(result["packages"]["versions"], {"systemd": "249.11-0ubuntu3"})
        self.assertEqual(result["packages"]["status"], "partial")
        self.assertEqual(result["selected_image"]["ImageOS"]["value"], "ubuntu22")
        self.assertEqual(result["selected_image"]["ImageVersion"]["status"], "invalid")
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(run.call_args.args[0][3:], list(metadata.PACKAGES))
        self.assertEqual(run.call_args.kwargs["timeout"], 5)


if __name__ == "__main__":
    unittest.main()
