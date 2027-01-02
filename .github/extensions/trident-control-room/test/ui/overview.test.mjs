// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import assert from "node:assert/strict";
import { test } from "node:test";

import { OverviewView } from "../../ui/js/views/overview.js";

const now = Date.parse("2026-01-01T12:00:00Z");
const at = "2026-01-01T11:50:00Z";

// Fresh: 2 working (one a factory root), 1 needs input, 1 open, 1 cloud task. Every state also
// has a stale row, which must never be counted.
const sessions = [
  { key: "local:w1", sessionId: "w1", state: "working", title: "Factory job", branch: "main", lastActivityAt: at,
    agent: { current: "tf-supervisor", isFactoryRoot: true, members: [] } },
  { key: "local:w2", sessionId: "w2", state: "working", title: "Plain work", lastActivityAt: at },
  { key: "local:w3", sessionId: "w3", state: "working", stale: true, lastActivityAt: at },
  { key: "local:n1", sessionId: "n1", state: "needs-input", title: "Needs me", lastActivityAt: at },
  { key: "local:n2", sessionId: "n2", state: "needs-input", stale: true, lastActivityAt: at },
  { key: "local:o1", sessionId: "o1", state: "open", title: "Idle one", lastActivityAt: at },
  { key: "local:o2", sessionId: "o2", state: "open", stale: true, lastActivityAt: at },
  { key: "cloud-task:c1", state: "queued", cloud: { taskId: "c1" }, lastActivityAt: at },
  { key: "cloud-task:c2", state: "queued", cloud: { taskId: "c2" }, stale: true, lastActivityAt: at },
];

const unavailable = { available: false, label: "Stage unavailable" };
const factories = [
  { key: "session:local:w1", sessionKey: "local:w1", state: "working", stale: false, stage: unavailable,
    title: "Factory job", members: [], lastActivityAt: at },
  { key: "session:local:x1", sessionKey: "local:x1", state: "closed", stale: false, stage: unavailable,
    title: "Done job", members: [], lastActivityAt: at },
  { key: "session:local:w3", sessionKey: "local:w3", state: "working", stale: true, stage: unavailable,
    title: "Stale job", members: [], lastActivityAt: at },
];

const sources = [
  { id: "session-state", label: "Session state", complete: true, stale: false, fetchedAt: at },
  { id: "copilot-cloud", label: "Copilot cloud", complete: true, stale: true, fetchedAt: at },
  { id: "agency", label: "Agency", complete: false, stale: false, fetchedAt: at },
];

function render() {
  const state = { now, failed: false, snapshot: { sessions, factories, sources },
    location: { route: { id: "overview" }, params: {} } };
  return OverviewView({ state, actions: {} });
}

function elements(node, matches) {
  if (!node || typeof node !== "object") return [];
  return [...(matches(node) ? [node] : []), ...(node.children ?? []).flatMap(child => elements(child, matches))];
}

const text = node => typeof node === "string" || typeof node === "number" ? String(node)
  : (node?.children ?? []).map(text).join("");
const hasClass = (node, name) => node.props?.class?.split(/\s+/).includes(name);
const part = (node, name) => elements(node, child => child.props?.["data-part"] === name)[0];
const tiles = view => elements(view, node => hasClass(node, "c-kpi-tile"));

test("AC-1: Overview shows six KPI tiles in order", () => {
  assert.deepEqual(tiles(render()).map(tile => text(part(tile, "label")).trim()),
    ["Working", "Needs input", "Open", "Factories active", "Cloud tasks", "Sources"]);
});

test("AC-1: Overview KPI values count fresh rows only", () => {
  const values = tiles(render()).map(tile => text(part(tile, "value")).replace(/\s+/g, " ").trim());
  assert.deepEqual(values.slice(0, 5), ["2", "1", "1", "1", "1"]);
  assert.match(values[5], /^1 of 3$/);
});

test("AC-5: every Overview KPI tile has a status icon", () => {
  const all = tiles(render());
  assert.equal(all.length, 6);
  for (const tile of all) assert.ok(part(tile, "icon"), `Expected an icon in ${text(part(tile, "label"))}`);
});
