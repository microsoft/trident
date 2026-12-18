"""Test fixtures: throwaway git repositories with an `origin/main` ref."""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from unittest import mock
from pathlib import Path
from typing import Dict

from trident_test.common import Paths

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}

TEST_MAP = textwrap.dedent(
    """\
    schemaVersion: 1
    default: {tier: T3}
    rules:
      - id: docs
        paths: ["docs/**", "*.md"]
        tier: none
      - id: api
        paths: ["crates/trident_api/**"]
        tier: T1
      - id: osutils
        paths: ["crates/osutils/**"]
        tier: T2
      - id: raid
        paths: ["crates/trident/src/raid.rs"]
        tier: T4
        scenarios: [raid-mirrored_vm-host]
        note: "raid note"
      - id: storm-configs
        paths: ["tools/storm/configs/**"]
        tier: T4
        ring: ci
      - id: rollback
        paths: ["tools/rollback/**"]
        tier: T5
        lanes: [rollback]
      - id: pipelines
        paths: [".pipelines/**"]
        tier: T0
        note: "Pipeline YAML can't be validated outside ADO"
      - id: tooling
        paths: ["scripts/**", "tests/**"]
        tier: T1
    """
)

TIERS_YAML = textwrap.dedent(
    """\
    schemaVersion: 1
    tools:
      always:
        check: "true"
      never:
        check: "false"
    tiers:
      t0:
        checks:
          - name: ok
            command: echo fine
      t1:
        checks:
          - name: unit
            command: "echo 'test result: ok. 3 passed; 0 failed; 1 ignored'"
            summary: cargo-test
    notRunnable:
      - what: ACL, bare metal
        reason: not runnable on agent runners
        coveredBy: ADO pipelines
    """
)


class RepoTestCase(unittest.TestCase):
    """Creates a repo whose `origin/main` is the first commit."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="trident-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._env = dict(os.environ, **GIT_ENV)
        self.git("init", "-q", "-b", "main")
        self.write(
            {
                ".gitignore": "target/\n",
                "tests/test-map.yaml": TEST_MAP,
                "scripts/agent-test/tiers.yaml": TIERS_YAML,
                "README.md": "readme\n",
                "docs/a.md": "doc\n",
                "crates/osutils/src/lib.rs": "// osutils\n",
                "crates/trident_api/src/lib.rs": "// api\n",
                "crates/trident/src/raid.rs": "// raid\n",
                "tools/storm/configs/base.yaml": "a: 1\n",
                "tools/rollback/x.go": "package x\n",
                ".pipelines/ci.yml": "x: 1\n",
            }
        )
        self.commit("base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.paths = Paths(self.repo)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TRIDENT_TEST_OUT", None)
        os.environ.pop("CARGO_TARGET_DIR", None)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env=self._env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, files: Dict[str, str]) -> None:
        for rel, content in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")
