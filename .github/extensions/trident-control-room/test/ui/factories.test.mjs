// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import assert from "node:assert/strict";
import { test } from "node:test";

import { AgentsView } from "../../ui/js/views/agents.js";
import { FactoriesView } from "../../ui/js/views/factories.js";
import { FactoryView } from "../../ui/js/views/factory.js";

const now = Date.parse("2026-01-01T12:00:00Z");
const member = (toolCallId, agentName, state) => ({ toolCallId, agentName, displayName: agentName, state });

const sessions = [
  { key: "local:f1", sessionId: "f1", state: "working", title: "Build the tracker", branch: "user/a/t7",
    createdAt: "2026-01-01T09:00:00Z", lastActivityAt: "2026-01-01T11:55:00Z",
    agent: { current: "tf-supervisor", isFactoryRoot: true,
      members: [member("call-1", "tf-architect", "completed"), member("call-2", "tf-test-author", "working")] } },
  { key: "local:f2", sessionId: "f2", state: "closed", title: "Old factory job", branch: "user/a/t6",
    createdAt: "2026-01-01T06:00:00Z", lastActivityAt: "2026-01-01T08:00:00Z", closedAt: "2026-01-01T08:00:00Z",
    agent: { current: "factory-supervisor", isFactoryRoot: true, members: [member("call-9", "tf-coder", "completed")] } },
];

const factories = [
  { key: "session:local:f1", sessionKey: "local:f1", title: "Build the tracker", branch: "user/a/t7",
    state: "working", stale: false, supervisor: "tf-supervisor", members: sessions[0].agent.members,
    createdAt: sessions[0].createdAt, lastActivityAt: sessions[0].lastActivityAt,
    stage: { available: true, label: "task loop", index: 7, job: "t7" } },
  { key: "session:local:f2", sessionKey: "local:f2", title: "Old factory job", branch: "user/a/t6",
    state: "closed", stale: false, supervisor: "factory-supervisor", members: sessions[1].agent.members,
    createdAt: sessions[1].createdAt, lastActivityAt: sessions[1].lastActivityAt,
    stage: { available: false, label: "Stage unavailable" } },
];

const snapshot = { sessions, factories, sources: [] };

function stateFor(route, params = {}) {
  return { now, failed: false, snapshot, filters: {}, location: { route: { id: route }, params } };
}

const factoryView = (key, tab) => FactoryView({ state: stateFor("factory", { key, tab }), actions: {} });

function elements(node, matches) {
  if (!node || typeof node !== "object") return [];
  return [...(matches(node) ? [node] : []), ...(node.children ?? []).flatMap(child => elements(child, matches))];
}

const text = node => typeof node === "string" || typeof node === "number" ? String(node)
  : (node?.children ?? []).map(text).join(" ");
const hasClass = (node, name) => node.props?.class?.split(/\s+/).includes(name);
const part = (node, name) => elements(node, child => child.props?.["data-part"] === name)[0];
const forbidden = /delivered|merged|succeeded/i;

test("AC-4: Factories lists every factory", () => {
  const view = FactoriesView({ state: stateFor("factories"), actions: {} });
  const all = text(view);
  assert.ok(all.includes("Build the tracker"), "Expected the working factory");
  assert.ok(all.includes("Old factory job"), "Expected the closed factory");
  assert.doesNotMatch(all, forbidden);
});

test("AC-4: factory detail has the tabs Overview, Members and Timeline", () => {
  const tabs = elements(factoryView("session:local:f1", "overview"), node => node.props?.role === "tab");
  assert.deepEqual(tabs.map(tab => text(tab).replace(/\d+/g, "").trim()), ["Overview", "Members", "Timeline"]);
});

test("AC-4: Overview tab shows the stage, or Stage unavailable without one", () => {
  assert.ok(text(factoryView("session:local:f1", "overview")).includes("task loop"));
  assert.ok(text(factoryView("session:local:f2", "overview")).includes("Stage unavailable"));
});

test("AC-4: Members tab lists each member agent", () => {
  const all = text(factoryView("session:local:f1", "members"));
  assert.ok(all.includes("tf-architect"), "Expected tf-architect");
  assert.ok(all.includes("tf-test-author"), "Expected tf-test-author");
});

test("AC-4: Timeline tab lists an entry per member", () => {
  const all = text(factoryView("session:local:f1", "timeline"));
  assert.ok(all.includes("tf-architect"), "Expected a tf-architect entry");
  assert.ok(all.includes("tf-test-author"), "Expected a tf-test-author entry");
});

test("AC-4: no factory state reads Delivered, Merged or Succeeded", () => {
  for (const key of ["session:local:f1", "session:local:f2"]) {
    for (const tab of ["overview", "members", "timeline"]) {
      assert.doesNotMatch(text(factoryView(key, tab)), forbidden, `${key} ${tab}`);
    }
  }
});

test("AC-5: Agents KPI tiles have status icons", () => {
  const view = AgentsView({ state: { now, snapshot, filters: {} }, actions: { filter() {} } });
  const tiles = elements(view, node => hasClass(node, "c-kpi-tile"));
  assert.ok(tiles.length >= 4, "Expected the Agents KPI tiles");
  for (const tile of tiles) assert.ok(part(tile, "icon"), `Expected an icon in ${text(part(tile, "label"))}`);
});
