"""Canonical E2E schedules intersected with per-scenario distro eligibility."""

from dataclasses import dataclass
from pathlib import Path
import re

import yaml


DISTROS = ("azl3", "azl4")
HARDWARE = {"bareMetal": "bm", "virtualMachine": "vm"}
RUNTIMES = ("host", "container")
MARKER_KEYS = {
    "compatible",
    "weekly",
    "daily",
    "post_merge",
    "pullrequest",
    "validation",
}


@dataclass(frozen=True)
class Execution:
    configuration: str
    distro: str
    hardware: str
    runtime: str
    purpose: str
    name: str


def read_mapping(path):
    with Path(path).open() as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a mapping")
    return value


def read_selection(path):
    selection = read_mapping(path)
    unknown = set(selection) - MARKER_KEYS - {"distros"}
    if unknown:
        raise ValueError(f"{path}: unknown selection fields: {sorted(unknown)}")
    eligibility(selection, path)
    return selection


def restrictions(value, allowed, field, path):
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or item not in allowed for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(
            f"{path}: {field} must be a nonempty list of distinct {sorted(allowed)}"
        )
    return tuple(value)


def eligibility(selection, path):
    if "distros" not in selection:
        return {"azl3": {}}
    declarations = selection["distros"]
    if not isinstance(declarations, dict) or not declarations:
        raise ValueError(f"{path}: distros must be a nonempty mapping")
    result = {}
    for distro, limits in declarations.items():
        if distro not in DISTROS:
            raise ValueError(f"{path}: unknown distro: {distro}")
        if not isinstance(limits, dict) or set(limits) - {"hardware", "runtimes"}:
            raise ValueError(
                f"{path}: {distro} accepts only hardware/runtimes restrictions"
            )
        result[distro] = {}
        if "hardware" in limits:
            result[distro]["hardware"] = restrictions(
                limits["hardware"], HARDWARE.values(), "hardware", path
            )
        if "runtimes" in limits:
            result[distro]["runtimes"] = restrictions(
                limits["runtimes"], RUNTIMES, "runtimes", path
            )
    return result


def marker_instructions(selection):
    """Keep execution metadata out of the existing pytest marker grammar."""
    return {key: value for key, value in selection.items() if key != "distros"}


def schedule_rows(path):
    for hardware, runtimes in read_mapping(path).items():
        if hardware not in HARDWARE or not isinstance(runtimes, dict):
            raise ValueError(f"{path}: unsupported hardware schedule: {hardware}")
        for runtime, purposes in runtimes.items():
            if runtime not in RUNTIMES or not isinstance(purposes, dict):
                raise ValueError(f"{path}: unsupported runtime schedule: {runtime}")
            for purpose, names in purposes.items():
                if (
                    not isinstance(purpose, str)
                    or not isinstance(names, list)
                    or any(
                        not isinstance(name, str)
                        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name)
                        for name in names
                    )
                ):
                    raise ValueError(
                        f"{path}: malformed scenario list for {hardware}/{runtime}/{purpose}"
                    )
                for name in names:
                    yield HARDWARE[hardware], runtime, purpose, name


def executions(schedule):
    """Yield explicit executions; eligibility never broadens the source schedule."""
    schedule = Path(schedule)
    selections = {}
    seen = set()
    for hardware, runtime, purpose, configuration in schedule_rows(schedule):
        if configuration not in selections:
            path = (
                schedule.parent
                / "trident_configurations"
                / configuration
                / "test-selection.yaml"
            )
            selections[configuration] = eligibility(read_selection(path), path)
        for distro, limits in selections[configuration].items():
            if hardware not in limits.get(
                "hardware", HARDWARE.values()
            ) or runtime not in limits.get("runtimes", RUNTIMES):
                continue
            key = configuration, distro, hardware, runtime, purpose
            if key in seen:
                continue
            seen.add(key)
            name = configuration if distro == "azl3" else f"{configuration}-{distro}"
            yield Execution(configuration, distro, hardware, runtime, purpose, name)


def select_executions(schedule, hardware, runtime, purpose, distro):
    if hardware not in HARDWARE or runtime not in RUNTIMES or distro not in DISTROS:
        raise ValueError(
            f"Unsupported execution selection: {hardware}/{runtime}/{distro}"
        )
    source = read_mapping(schedule)
    if (
        hardware not in source
        or runtime not in source[hardware]
        or purpose not in source[hardware][runtime]
    ):
        raise ValueError(
            f"{schedule}: missing schedule for {hardware}/{runtime}/{purpose}"
        )
    selected = [
        record
        for record in executions(schedule)
        if (record.hardware, record.runtime, record.purpose, record.distro)
        == (HARDWARE[hardware], runtime, purpose, distro)
    ]
    if not selected and distro == "azl4":
        raise ValueError(
            f"No eligible {distro} executions for {hardware}/{runtime}/{purpose}"
        )
    return selected


def execution_secure_boot(configuration, distro):
    """Preserve root4's existing boot setting without weakening native base/split."""
    return not (
        distro == "azl4" and configuration in ("root-verity", "root-verity-azl4")
    )


def installer_iso_name(configuration, runtime, distro):
    if distro not in DISTROS:
        raise ValueError(f"Unknown distro: {distro}")
    if configuration == "split":
        if runtime != "host":
            raise ValueError("Split installers support host runtime only")
        name = "trident-split-installer"
    elif runtime == "container":
        name = "trident-container-installer"
    elif runtime == "host":
        name = "trident-installer"
    else:
        raise ValueError(f"Unknown runtime: {runtime}")
    if distro == "azl3":
        return name
    if configuration == "split":
        return "trident-split-installer-azl4"
    return (
        "trident-container-azl4-installer"
        if runtime == "container"
        else "trident-azl4-installer"
    )
