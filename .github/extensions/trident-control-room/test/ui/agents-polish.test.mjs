// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import assert from "node:assert/strict";
import { test } from "node:test";

import { AgentsView } from "../../ui/js/views/agents.js";

const now = Date.parse("2026-01-01T12:00:00Z");
// Cloud is first in snapshot order, but Working must be first in State order.
const sessions = [
  { key: "cloud-1", state: "queued", branch: "release", cloud: { taskId: "synthetic" } },
  { key: "local-1", state: "working", branch: "release",
    agent: { current: "tf-coder" }, model: "claude-sonnet" },
  { key: "local-hidden", state: "working", branch: "other" },
  { key: "local-2", state: "working", branch: "release",
    agent: { current: "tf-architect" }, model: "gpt-5.3-codex" },
];

function fixture() {
  const state = { now, snapshot: { sessions, sources: [] }, filters: { branch: "release" } };
  const actions = { filter: (key, value) => { state.filters = { ...state.filters, [key]: value }; } };
  return () => AgentsView({ state, actions });
}

function elements(node, matches) {
  if (!node || typeof node === "string") return [];
  return [...(matches(node) ? [node] : []), ...node.children.flatMap(child => elements(child, matches))];
}

const text = node => typeof node === "string" ? node : node?.children.map(text).join("");
const hasClass = (node, name) => node.props.class?.split(/\s+/).includes(name);
const part = (node, name) => elements(node, child => child.props["data-part"] === name)[0];

function identityOf(view, key, name) {
  const [card] = elements(view, node => node.type === "article" && node.props.key === `agent:${key}`);
  assert.ok(card, `Expected card for ${key}`);
  const [badge] = elements(card, node => hasClass(node, "c-status-badge"));
  const [identity] = elements(card, node => hasClass(node, "tracker-agent-identity"));
  const [avatar] = elements(identity, node => hasClass(node, "c-role-avatar"));
  return {
    badge: text(badge),
    avatar: Boolean(part(avatar, "avatar")),
    name: elements(identity, node => node.children.includes(name)).length > 0 ? name : null,
    model: text(part(identity, "model")) ?? null,
    origin: text(part(identity, "origin")) ?? null,
  };
}

test("AC-2: Local cards show distinct current agents and models with the same secondary origin", () => {
  const view = fixture()();
  assert.deepEqual([identityOf(view, "local-1", "tf-coder"), identityOf(view, "local-2", "tf-architect")], [
    { badge: "Working", avatar: true, name: "tf-coder", model: "claude-sonnet", origin: "Local" },
    { badge: "Working", avatar: true, name: "tf-architect", model: "gpt-5.3-codex", origin: "Local" },
  ]);
});

test("AC-2: Cloud card without metadata shows Copilot with secondary origin and no model", () => {
  assert.deepEqual(identityOf(fixture()(), "cloud-1", "Copilot"),
    { badge: "Queued", avatar: true, name: "Copilot", model: null, origin: "Cloud" });
});

const groupBy = view => elements(view, node => node.type === "select" && node.props.id === "agents-group-by")[0];

function sessionList(view) {
  return elements(view, node => node.type === "h2" || node.type === "article")
    .map(node => node.type === "h2" ? text(node) : node.props.key);
}

const grouped = [
  "Working · 2 sessions", "agent:local-1", "agent:local-2", "Queued · 1 session", "agent:cloud-1",
];

test("AC-3: labelled Group by offers None and State and defaults to State", () => {
  const view = fixture()();
  assert.deepEqual(sessionList(view), grouped);
  const labels = elements(view, node => node.type === "label" && node.props.for === "agents-group-by");
  assert.deepEqual(labels.map(text), ["Group by"]);
  const select = groupBy(view);
  assert.ok(select, "Expected a Group by select");
  assert.equal(select.props.value, "state");
  assert.deepEqual(elements(select, node => node.type === "option").map(node => [text(node), node.props.value]),
    [["None", "none"], ["State", "state"]]);
});

test("AC-3: switching State to None and back keeps the branch filter and total", () => {
  const render = fixture();
  const switchTo = (view, value) => {
    const onChange = groupBy(view)?.props.onChange;
    assert.equal(typeof onChange, "function", "Group by must have a change handler");
    onChange({ currentTarget: { value } });
    const changed = render();
    assert.equal(groupBy(changed)?.props.value, value);
    assert.equal(elements(changed, node => node.type === "select" && node.props.id === "agents-branch")[0]?.props.value,
      "release");
    assert.deepEqual(elements(changed, node => node.type === "p").map(text)
      .filter(value => /^\d+ sessions?$/.test(value)), ["3 sessions"]);
    return changed;
  };
  const flat = switchTo(render(), "none");
  assert.deepEqual(sessionList(flat), ["agent:cloud-1", "agent:local-1", "agent:local-2"]);
  assert.deepEqual(sessionList(switchTo(flat, "state")), grouped);
});
