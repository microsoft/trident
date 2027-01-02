// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { parseStage, readFactoryStage } from "./factory-stage.mjs";

test("AC-3: a Stage: line wins over an earlier H1 naming a stage", () => {
  const stage = parseStage("# Design\n\nSome notes.\n\nStage: task loop\n");
  assert.equal(stage.label, "task loop");
  assert.equal(stage.index, 7);
});

test("AC-3: the bold **Stage:** form is read and its asterisks stripped", () => {
  const stage = parseStage("# t7 status\n\n**Stage:** design review\n");
  assert.equal(stage.label, "design review");
  assert.equal(stage.index, 4);
});

test("AC-3: without a Stage: line, an H1 naming a protocol stage is the stage", () => {
  const stage = parseStage("# Reference tests\n\nWriting them now.\n");
  assert.match(stage.label, /^reference tests$/i);
  assert.equal(stage.index, 5);
});

test("AC-3: a Stage: value that names no protocol stage keeps its label with index -1", () => {
  const stage = parseStage("Stage: paused (session limit)\n");
  assert.equal(stage.label, "paused (session limit)");
  assert.equal(stage.index, -1);
});

test("AC-3: text with no Stage: line and no stage H1 has no stage", () => {
  assert.equal(parseStage("# Notes\n\nNothing here.\n"), null);
  assert.equal(parseStage(""), null);
});

test("AC-3: readFactoryStage reads <cwd>/.factory-work/<job>/status.md", async () => {
  const cwd = await mkdtemp(join(tmpdir(), "tf-stage-"));
  try {
    await mkdir(join(cwd, ".factory-work", "t9"), { recursive: true });
    await writeFile(join(cwd, ".factory-work", "t9", "status.md"), "# t9 status\n\nStage: integration test\n");
    const stage = await readFactoryStage(cwd);
    assert.equal(stage.available, true);
    assert.equal(stage.label, "integration test");
    assert.equal(stage.index, 8);
    assert.equal(stage.job, "t9");
  } finally {
    await rm(cwd, { recursive: true, force: true });
  }
});

test("AC-3: a missing status.md or a null cwd gives Stage unavailable", async () => {
  const cwd = await mkdtemp(join(tmpdir(), "tf-stage-"));
  try {
    assert.deepEqual(await readFactoryStage(cwd), { available: false, label: "Stage unavailable" });
  } finally {
    await rm(cwd, { recursive: true, force: true });
  }
  assert.deepEqual(await readFactoryStage(null), { available: false, label: "Stage unavailable" });
});
