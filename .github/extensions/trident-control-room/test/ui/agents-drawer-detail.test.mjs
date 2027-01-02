// Reference tests for job t5b (attempt 2), AC-7: the session drawer of a cloud row shows the
// on-demand detail the store fetched (`state.detail = {key, body}`), including a rate-limit condition.
import assert from "node:assert/strict";
import { test } from "node:test";

import { AgentsView } from "../../ui/js/views/agents.js";

const now = Date.parse("2026-12-31T12:00:00Z");
const KEY = "cloud-task:task-a";
const row = { key: KEY, sessionId: null, state: "open", title: "Task A", cloud: { taskId: "task-a" }, sources: [] };

/**
 * Render the agents view with the cloud row's drawer open.
 * @param {object} detail the store's `detail` value
 * @returns {object} the view's vnode tree
 */
function render(detail) {
  const state = { now, snapshot: { sessions: [row], sources: [] }, filters: {}, selected: KEY, detail };
  return AgentsView({ state, actions: { select() {}, filter() {} } });
}

/** Concatenated text of a vnode tree. */
const text = node => typeof node === "string" || typeof node === "number" ? String(node)
  : Array.isArray(node) ? node.map(text).join("") : node?.children ? node.children.map(text).join("") : "";

/** Text of the open drawer only, so card text cannot satisfy an assertion. */
function drawerText(view) {
  const find = node => {
    if (!node || typeof node !== "object") return null;
    if (node.props?.role === "dialog" || /drawer/.test(node.props?.class ?? "")) return node;
    for (const child of node.children ?? []) {
      const found = find(child);
      if (found) return found;
    }
    return null;
  };
  const drawer = find(view);
  assert.ok(drawer, "no drawer in the view");
  return text(drawer);
}

test("AC-7: the drawer shows a rate-limited detail condition", () => {
  const status = "rate limited by GitHub (limit shared across your account)";
  const shown = drawerText(render({ key: KEY, body: { attempts: [], condition: { status, hint: "try again after 12:00:21" } } }));
  assert.ok(shown.includes(status), `drawer text: ${shown}`);
  assert.ok(shown.includes("try again after 12:00:21"), `drawer text: ${shown}`);
});

test("a failed detail fetch shows \"Couldn't load details\" instead of loading", () => {
  const shown = drawerText(render({ key: KEY, body: null, failed: true }));
  assert.ok(shown.includes("Couldn't load details"), `drawer text: ${shown}`);
  assert.ok(!shown.includes("Loading details"), `drawer text: ${shown}`);
});

test("AC-7: the drawer shows attempts and the latest branch", () => {
  const attempts = [
    { sessionId: "s-1", branch: "copilot/first", state: "closed" },
    { sessionId: "s-2", branch: "copilot/second-attempt", state: "open" },
  ];
  const shown = drawerText(render({ key: KEY, body: { attempts, condition: { status: "ok" } } }));
  assert.match(shown, /Attempts\s*2/);
  assert.match(shown, /Latest branch\s*copilot\/second-attempt/);
});
