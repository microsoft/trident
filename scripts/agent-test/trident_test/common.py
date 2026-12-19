"""Shared constants, paths and file helpers."""

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

EXIT_OK = 0
EXIT_TEST_FAILURE = 1
EXIT_USAGE = 2
EXIT_HARNESS = 3
EXIT_PENDING = 4

TIERS = ["none", "T0", "T1", "T2", "T3", "T4", "T5"]

SCHEMA_VERSION = 1

AGENT_TEST_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REPO = AGENT_TEST_DIR.parent.parent


class UsageError(Exception):
    """Bad arguments or configuration (exit 2)."""


class HarnessError(Exception):
    """A check could not run: missing tool, git failure, permissions (exit 3)."""


def tier_rank(tier: str) -> int:
    try:
        return TIERS.index(tier)
    except ValueError:
        raise UsageError(f"unknown tier {tier!r}; expected one of {TIERS}") from None


def max_tier(a: str, b: str) -> str:
    return a if tier_rank(a) >= tier_rank(b) else b


@dataclass(frozen=True)
class Paths:
    repo: Path

    @property
    def out(self) -> Path:
        override = os.environ.get("TRIDENT_TEST_OUT")
        return Path(override) if override else self.repo / "target" / "trident-test"

    @property
    def results(self) -> Path:
        return self.out / "results"

    @property
    def logs(self) -> Path:
        return self.out / "logs"

    @property
    def tools(self) -> Path:
        return self.out / "tools"

    @property
    def test_map(self) -> Path:
        return self.repo / "tests" / "test-map.yaml"

    @property
    def known_failures(self) -> Path:
        return self.repo / "tests" / "known-failures.yaml"

    @property
    def tiers(self) -> Path:
        return self.repo / "scripts" / "agent-test" / "tiers.yaml"

    @property
    def batches(self) -> Path:
        return self.repo / "scripts" / "agent-test" / "batches.yaml"


def load_yaml(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        raise UsageError(f"{path} not found") from None
    except yaml.YAMLError as e:
        raise UsageError(f"{path}: invalid YAML: {e}") from None


def load_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
