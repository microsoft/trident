// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { buildFactories } from "./factories.mjs";
import { readFactoryStage } from "./factory-stage.mjs";

/** Run a test body in a fresh temp directory that is always removed. */
async function withTempDir(body) {
  const cwd = await mkdtemp(join(tmpdir(), "tf-stage-files-"));
  try {
    await body(cwd);
  } finally {
    await rm(cwd, { recursive: true, force: true });
  }
}

test("AC-3: the newest .factory-work/<job>/status.md by mtime wins", () => withTempDir(async (cwd) => {
  const write = async (job, text, seconds) => {
    const path = join(cwd, ".factory-work", job, "status.md");
    await mkdir(join(cwd, ".factory-work", job), { recursive: true });
    await writeFile(path, text);
    await utimes(path, seconds, seconds);
  };
  // The newer job is written first, so directory order alone cannot pick it.
  await write("t2", "Stage: acceptance\n", 2_000_000_000);
  await write("t1", "Stage: spec\n", 1_000_000_000);
  assert.deepEqual(await readFactoryStage(cwd),
    { available: true, label: "acceptance", index: 9, job: "t2" });
}));

test("AC-3: without .factory-work, <cwd>/status.md is read with no job", () => withTempDir(async (cwd) => {
  await writeFile(join(cwd, "status.md"), "**Stage:** deliver\n");
  assert.deepEqual(await readFactoryStage(cwd),
    { available: true, label: "deliver", index: 10, job: null });
}));

test("buildFactories orders factories by lastActivityAt, newest first", async () => {
  const row = (id, lastActivityAt) => ({ key: `local:${id}`, sessionId: id, state: "working", lastActivityAt,
    agent: { current: "tf-supervisor", isFactoryRoot: true, members: [] } });
  const factories = await buildFactories(
    [row("old", "2026-01-01T09:00:00Z"), row("new", "2026-01-01T12:00:00Z"), row("mid", "2026-01-01T10:00:00Z")],
    { readStage: async () => ({ available: false, label: "Stage unavailable" }) });
  assert.deepEqual(factories.map((factory) => factory.key), ["session:local:new", "session:local:mid", "session:local:old"]);
});
