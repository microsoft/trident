// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Reference tests for job t8 (AC-1): the Sources view and the Agents source strip's condition.
import assert from "node:assert/strict";
import { test } from "node:test";

import { SourcesView } from "../../ui/js/views/sources.js";

const now = Date.parse("2026-01-01T12:00:00Z");
const ACCOUNT = "octocat-account-SENTINEL";

/**
 * Concatenates the text children of a vnode tree.
 * @param {object|string|null} node vnode
 * @returns {string} the rendered text
 */
const text = node => node == null ? "" : typeof node === "string" ? node
  : typeof node === "object" ? (node.children ?? []).map(text).join("") : String(node);

/**
 * Builds one snapshot source in the registry's shape, with optional overrides.
 * @param {object} [fields] overrides
 * @returns {object} a snapshot source
 */
const source = (fields = {}) => ({
  id: "synthetic", label: "Synthetic Provider", complete: true, unreadable: 0, stale: false,
  condition: null, fetchedAt: new Date(now - 60_000).toISOString(), intervalMs: 45_000,
  capabilities: { list: true, get: false, agentMetadata: true, liveness: false, scopeAuthority: true,
    readEvents: "content", createSession: false },
  ...fields,
});

/**
 * Renders the Sources view for the given sources.
 * @param {object[]} sources snapshot sources
 * @returns {object} vnode
 */
const render = sources => SourcesView({ state: { now, snapshot: { sessions: [], sources }, filters: {} }, actions: {} });

test("AC-1: Sources shows label, condition status, fix hint and poll interval", () => {
  const view = render([source({ condition: { status: "Needs sign-in", hint: "Run gh auth login to fix this" } })]);
  const shown = text(view);
  assert.match(shown, /Synthetic Provider/);
  assert.match(shown, /Needs sign-in/);
  assert.match(shown, /Run gh auth login to fix this/);
  assert.match(shown, /45\s*(s\b|sec|second)/i, "the poll interval from intervalMs (45000 ms)");
});

test("AC-1: Sources derives a status when the source has no condition, and says when it was never read", () => {
  const shown = text(render([source({ id: "a", label: "Lagging Source", stale: true, condition: null }),
    source({ id: "c", label: "Broken Feed", unreadable: 1, condition: null }),
    source({ id: "b", label: "Never Read", fetchedAt: null, condition: null })]));
  assert.match(shown, /stale/i);
  assert.match(shown, /unreadable/i);
  assert.match(shown, /not read yet/i);
});

test("AC-1: Sources renders the declared capabilities", () => {
  const none = { list: false, get: false, agentMetadata: false, liveness: false, scopeAuthority: false,
    readEvents: false, createSession: false };
  const all = { list: true, get: true, agentMetadata: true, liveness: true, scopeAuthority: true,
    readEvents: "content", createSession: true };
  assert.notEqual(text(render([source({ capabilities: all })])), text(render([source({ capabilities: none })])),
    "different declared capabilities must render differently");
});

test("AC-1: Sources renders no account name, even when a source object carries one", () => {
  const view = render([source({ account: ACCOUNT, login: ACCOUNT, user: ACCOUNT,
    condition: { status: "OK", hint: "" } })]);
  assert.ok(text(view).length > 0, "the view renders the source");
  assert.ok(!JSON.stringify(view).includes(ACCOUNT), "no text or attribute may carry the account");
});
