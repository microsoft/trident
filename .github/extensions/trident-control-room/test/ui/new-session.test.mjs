// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Reference tests for job t10: the New session view, createNewSessionView({api, onChange, newId}).
// The view is rendered to vnodes and driven through its handlers; the API is a fake.

import assert from "node:assert/strict";
import { test } from "node:test";

import { createNewSessionView } from "../../ui/js/views/tracker-new-session.js";

const now = Date.parse("2026-12-31T12:00:00Z");
const FOLDER = "C:\\synthetic\\copilot-worktrees\\trident";

/**
 * Every vnode under `node` (inclusive) that `matches`, each with its ancestors (nearest first).
 * @param {object|string} node
 * @param {(node: object) => boolean} matches
 * @param {object[]} [ancestors]
 * @returns {{node: object, ancestors: object[]}[]}
 */
function find(node, matches, ancestors = []) {
  if (!node || typeof node !== "object") return [];
  const here = matches(node) ? [{ node, ancestors }] : [];
  return [...here, ...(node.children ?? []).flatMap(child => find(child, matches, [node, ...ancestors]))];
}

const text = node => typeof node === "string" ? node : (node?.children ?? []).map(text).join("");
const norm = value => value.replace(/\u2019/g, "'").replace(/\s+/g, " ").trim();
const fakeEvent = value => ({
  preventDefault() {}, stopPropagation() {}, target: { value }, currentTarget: { value },
});

/** The button under `root` whose text is exactly one of `labels` (after trimming). */
function button(root, ...labels) {
  return find(root, node => node.type === "button" && labels.some(label =>
    label instanceof RegExp ? label.test(norm(text(node))) : norm(text(node)) === label))[0];
}

/** Click a button: its onClick, and for a submit button also the enclosing form's onSubmit. */
function click(found) {
  assert.ok(found, "button exists");
  const { node, ancestors } = found;
  node.props.onClick?.(fakeEvent());
  if ((node.props.type ?? "button") === "submit") ancestors.find(parent => parent.type === "form")?.props.onSubmit?.(fakeEvent());
}

/** Type `value` into the input or textarea of the field labelled `label`. */
function type(root, label, value) {
  const [labelled] = find(root, node => node.type === "label" && norm(text(node)).startsWith(label));
  assert.ok(labelled, `field ${label}`);
  const field = labelled.ancestors[0];
  const [control] = find(field, node => node.type === "input" || node.type === "textarea");
  assert.ok(control, `control for ${label}`);
  (control.node.props.onInput ?? control.node.props.onChange)(fakeEvent(value));
}

const settle = async () => { for (let i = 0; i < 5; i += 1) await new Promise(resolve => setImmediate(resolve)); };

function stateWith({ requests = [], sidebar = true } = {}) {
  return {
    now, failed: false, location: { route: { id: "new-session" }, params: {} },
    snapshot: {
      sessions: [], sources: [], requests,
      creation: { backend: "cli", available: true, reason: null, worktreeFolder: FOLDER, sidebar },
    },
  };
}

function fixture({ replies = {}, state = stateWith() } = {}) {
  const posts = [];
  const api = {
    reduced: false,
    get: async () => ({ status: 200, body: {} }),
    post: async (path, json) => {
      posts.push({ path, json });
      return replies[path] ?? { status: 200, body: { id: "req-x", status: "pending" } };
    },
  };
  let ids = 0;
  const view = createNewSessionView({ api, onChange: () => {}, newId: () => `request-id-${++ids}` });
  return { posts, view, render: () => view.render(state) };
}

const request = (fields) => ({
  id: "req-1", backend: "cli", expectedSessionId: "11111111-aaaa-4bbb-8ccc-000000000001", name: "demo",
  branch: "tracker/demo-11111111", baseBranch: "main", worktreePath: `${FOLDER}\\demo-11111111`,
  createdAt: "2026-12-31T11:59:00.000Z", launch: "started", worktreeRemoved: false, status: "pending",
  running: false, ...fields,
});

test("AC-1: submit opens the confirmation dialog and posts nothing; Cancel posts nothing", async () => {
  const { posts, view, render } = fixture();
  try {
    let page = render();
    assert.equal(find(page, node => node.props?.role === "dialog").length, 0);
    type(page, "Prompt", "Say hello");
    type(render(), "Name", "demo");
    click(button(render(), /^Create session(\u2026|\.\.\.)$/));
    await settle();
    page = render();
    const [dialog] = find(page, node => node.props?.role === "dialog");
    assert.ok(dialog, "the dialog is open");
    assert.match(norm(text(dialog.node)), /Uses AI credits/);
    assert.match(norm(text(dialog.node)), /Runs without interaction, about 3 minutes/);
    assert.deepEqual(posts, []);

    click(button(dialog.node, "Cancel"));
    await settle();
    assert.equal(find(render(), node => node.props?.role === "dialog").length, 0);
    assert.deepEqual(posts, []);
  } finally {
    view.stop();
  }
});

test("AC-1: the dialog's confirm posts once with confirmed: true and a fresh request id", async () => {
  const { posts, view, render } = fixture();
  try {
    type(render(), "Prompt", "Say hello");
    type(render(), "Base branch", "release/2.0");
    type(render(), "Name", "demo");
    click(button(render(), /^Create session(\u2026|\.\.\.)$/));
    await settle();
    const [dialog] = find(render(), node => node.props?.role === "dialog");
    click(button(dialog.node, "Create session"));
    await settle();
    assert.deepEqual(posts, [{ path: "api/session-requests", json: {
      requestId: "request-id-1", prompt: "Say hello", baseBranch: "release/2.0", name: "demo", confirmed: true,
    } }]);
  } finally {
    view.stop();
  }
});

test("AC-2: the form says the session won't appear in the sidebar only when there is no app folder", () => {
  const message = "won't appear in the app sidebar";
  const hidden = fixture({ state: stateWith({ sidebar: false }) });
  const shown = fixture({ state: stateWith({ sidebar: true }) });
  try {
    assert.ok(norm(text(hidden.render())).includes(message));
    assert.ok(!norm(text(shown.render())).includes(message));
  } finally {
    hidden.view.stop();
    shown.view.stop();
  }
});

test("AC-4/AC-5: request cards show their status labels, and Stop only while running", () => {
  const requests = [
    request({ id: "req-confirmed", name: "one", status: "confirmed", running: true }),
    request({ id: "req-unknown", name: "two", status: "unknown" }),
    request({ id: "req-pending", name: "three", status: "pending" }),
    request({ id: "req-failed", name: "four", status: "failed", launch: "failed" }),
  ];
  const { view, render } = fixture({ state: stateWith({ requests }) });
  try {
    const cards = find(render(), node => node.type === "article").map(({ node }) => node);
    const card = name => cards.find(node => norm(text(node)).includes(name));
    const expected = {
      one: "confirmed", two: "unknown, check the session list", three: "waiting for the session", four: "launch failed",
    };
    for (const [name, label] of Object.entries(expected)) {
      assert.ok(card(name), `card ${name}`);
      assert.ok(norm(text(card(name))).includes(label), `${name} reads ${label}`);
      assert.equal(Boolean(button(card(name), "Stop")), name === "one", `Stop on ${name}`);
      assert.ok(button(card(name), "Remove worktree"), `Remove worktree on ${name}`);
    }
  } finally {
    view.stop();
  }
});

test("AC-5: Stop and Remove post to the request's routes, and a failed Remove shows git's error on the card", async () => {
  const message = "fatal: 'demo-11111111' contains modified or untracked files";
  const { posts, view, render } = fixture({
    state: stateWith({ requests: [request({ status: "confirmed", running: true })] }),
    replies: { "api/session-requests/req-1/remove-worktree": { status: 409, body: { error: "git", message } } },
  });
  try {
    click(button(render(), "Stop"));
    await settle();
    click(button(render(), "Remove worktree"));
    await settle();
    assert.deepEqual(posts, [
      { path: "api/session-requests/req-1/stop", json: {} },
      { path: "api/session-requests/req-1/remove-worktree", json: {} },
    ]);
    const [card] = find(render(), node => node.type === "article");
    assert.ok(norm(text(card.node)).includes(message));
  } finally {
    view.stop();
  }
});
