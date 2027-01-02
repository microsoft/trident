// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import assert from "node:assert/strict";
import { test } from "node:test";

import { buildFactories, isFactory } from "./factories.mjs";

const member = (toolCallId, agentName, state) =>
  ({ toolCallId, agentName, displayName: agentName, state, description: "not projected" });

const rows = {
  tfRoot: { key: "local:tf-root", sessionId: "tf-root", state: "working", title: "Tracker job", branch: "main",
    cwd: "C:/work/a", createdAt: "2026-01-01T10:00:00Z", lastActivityAt: "2026-01-01T11:00:00Z",
    agent: { current: "tf-supervisor", isFactoryRoot: true,
      members: [member("call-1", "tf-architect", "completed"), member("call-2", "tf-coder", "working")] } },
  factoryRoot: { key: "local:fs-root", sessionId: "fs-root", state: "open", title: "Other job", branch: "dev",
    cwd: "C:/work/b", createdAt: "2026-01-01T09:00:00Z", lastActivityAt: "2026-01-01T11:30:00Z",
    agent: { current: "factory-supervisor", isFactoryRoot: true, members: [] } },
  nested: { key: "local:nested", sessionId: "nested", state: "working", cwd: "C:/work/c",
    agent: { current: "tf-supervisor", isFactoryRoot: false, members: [] } },
  cloud: { key: "cloud-task:42", sessionId: "cloud-42", state: "queued", cloud: { taskId: "42" },
    agent: { current: "tf-supervisor", isFactoryRoot: true, members: [] } },
  noSessionId: { key: "local:no-id", state: "working",
    agent: { current: "tf-supervisor", isFactoryRoot: true, members: [] } },
  otherAgent: { key: "local:coder", sessionId: "coder", state: "working",
    agent: { current: "tf-coder", isFactoryRoot: true, members: [] } },
};

test("AC-2: tf-supervisor and factory-supervisor root sessions are factories", () => {
  assert.equal(isFactory(rows.tfRoot), true);
  assert.equal(isFactory(rows.factoryRoot), true);
});

test("AC-2: nested supervisors, cloud tasks, rows without a session id and other agents are not factories", () => {
  assert.equal(isFactory(rows.nested), false);
  assert.equal(isFactory(rows.cloud), false);
  assert.equal(isFactory(rows.noSessionId), false);
  assert.equal(isFactory(rows.otherAgent), false);
});

test("AC-2: buildFactories returns only factories, keyed session:<row key>, with projected members and stage",
  async () => {
    const stage = { available: true, label: "task loop", index: 7, job: "t1" };
    const factories = await buildFactories(Object.values(rows), { readStage: async () => stage });
    assert.deepEqual(factories.map(factory => factory.key).sort(), ["session:local:fs-root", "session:local:tf-root"]);
    const tf = factories.find(factory => factory.key === "session:local:tf-root");
    assert.equal(tf.sessionKey, "local:tf-root");
    assert.equal(tf.supervisor, "tf-supervisor");
    assert.deepEqual(tf.members, [
      { toolCallId: "call-1", agentName: "tf-architect", displayName: "tf-architect", state: "completed" },
      { toolCallId: "call-2", agentName: "tf-coder", displayName: "tf-coder", state: "working" },
    ]);
    assert.deepEqual(tf.stage, stage);
  });

test("AC-3: a rejected stage read gives the unavailable stage", async () => {
  const factories = await buildFactories([rows.tfRoot], { readStage: async () => { throw new Error("boom"); } });
  assert.equal(factories.length, 1);
  assert.deepEqual(factories[0].stage, { available: false, label: "Stage unavailable" });
});
