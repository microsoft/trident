import argparse
import json
import os
import platform
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

IMDS = "http://169.254.169.254/metadata"
MAX_RESPONSE = 16384
IMAGE_ENDPOINT = (
    f"{IMDS}/instance/compute/storageProfile/imageReference?api-version=2025-04-07"
)
EVENTS_ENDPOINT = f"{IMDS}/scheduledevents?api-version=2020-07-01"
IMAGE_FIELDS = ("publisher", "offer", "sku", "version", "exactVersion", "id")
EVENT_TYPES = ("Freeze", "Reboot", "Redeploy", "Preempt", "Terminate")
PACKAGES = ("cloud-init", "libvirt-daemon-system", "qemu-system-x86", "systemd")
VERSION_PATTERN = r"[0-9]+\.[0-9]+\.[0-9]+"


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def read_metadata(endpoint):
    if endpoint not in (IMAGE_ENDPOINT, EVENTS_ENDPOINT):
        raise ValueError("Unapproved metadata endpoint")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirects())
    request = urllib.request.Request(endpoint, headers={"Metadata": "true"})
    try:
        with opener.open(request, timeout=1) as response:
            content = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as error:
        return {"status": "unavailable", "error": "http-status", "code": error.code}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"status": "unavailable", "error": "transport"}
    if len(content) > MAX_RESPONSE:
        return {"status": "error", "error": "response-too-large"}
    try:
        data = json.loads(content)
    except (ValueError, UnicodeError):
        return {"status": "error", "error": "invalid-json"}
    if not isinstance(data, dict):
        return {"status": "error", "error": "invalid-object"}
    return {"status": "ok", "data": data}


def image_reference():
    result = read_metadata(IMAGE_ENDPOINT)
    if result["status"] != "ok":
        return result
    image = {}
    invalid = []
    for key in IMAGE_FIELDS:
        value = result["data"].get(key)
        if value is None or value == "":
            image[key] = None
        elif (
            isinstance(value, str)
            and len(value) <= 2048
            and re.fullmatch(r"[A-Za-z0-9/_.()-]+", value)
        ):
            image[key] = value
        else:
            image[key] = None
            invalid.append(key)
    return {
        "status": "error" if invalid else "ok",
        "image": image,
        "invalid_fields": invalid,
        "immutable_version_available": any(
            value and re.fullmatch(VERSION_PATTERN, value) is not None
            for value in (image["exactVersion"], image["version"])
        )
        or bool(
            image["id"]
            and re.search(rf"/versions/{VERSION_PATTERN}$", image["id"], re.IGNORECASE)
        ),
    }


def scheduled_events():
    result = read_metadata(EVENTS_ENDPOINT)
    if result["status"] != "ok":
        return result
    events = result["data"].get("Events")
    if not isinstance(events, list) or len(events) > 16:
        return {"status": "error", "error": "invalid-events"}
    selected = []
    for event in events:
        if not isinstance(event, dict):
            return {"status": "error", "error": "invalid-event"}
        event_type = event.get("EventType")
        source = event.get("EventSource")
        not_before = event.get("NotBefore")
        if (
            event_type not in EVENT_TYPES
            or source not in ("Platform", "User")
            or not isinstance(not_before, str)
            or not re.fullmatch(
                r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} "
                r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
                r"\d{4} \d{2}:\d{2}:\d{2} GMT",
                not_before,
            )
        ):
            return {"status": "error", "error": "invalid-event-fields"}
        selected.append(
            {
                "event_type": event_type,
                "event_source": source,
                "not_before": not_before,
            }
        )
    return {"status": "ok", "events": selected}


def host_versions():
    result = {
        "kernel": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
        }
    }
    result["selected_image"] = {}
    for key in ("ImageOS", "ImageVersion"):
        value = os.environ.get(key)
        if value and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value):
            result["selected_image"][key] = {"status": "ok", "value": value}
        else:
            result["selected_image"][key] = {
                "status": "invalid" if value else "unavailable"
            }
    try:
        release = platform.freedesktop_os_release()
        result["os"] = {
            "status": "ok",
            "fields": {
                key: release.get(key) for key in ("ID", "VERSION_ID", "PRETTY_NAME")
            },
        }
    except OSError:
        result["os"] = {"status": "unavailable"}
    try:
        packages = subprocess.run(
            ["dpkg-query", "-W", "-f=${Package} ${Version}\\n", *PACKAGES],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        result["packages"] = {"status": "unavailable"}
    else:
        versions = {}
        for line in packages.stdout.splitlines():
            fields = line.split()
            if (
                len(fields) == 2
                and fields[0] in PACKAGES
                and re.fullmatch(r"[A-Za-z0-9.+:~_-]{1,128}", fields[1])
            ):
                versions[fields[0]] = fields[1]
        result["packages"] = {
            "status": "ok" if packages.returncode == 0 else "partial",
            "versions": versions,
            "missing": [package for package in PACKAGES if package not in versions],
            "exit": packages.returncode,
        }
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    result = {
        "image_reference": image_reference(),
        "scheduled_events": scheduled_events(),
        "versions": host_versions(),
    }
    with options.output.open("x") as output:
        json.dump(result, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    main()
