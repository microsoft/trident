// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Reference test for job t8 (AC-1): the Agents source strip shows a source's condition status.
import assert from "node:assert/strict";
import { test } from "node:test";

import { AgentsView } from "../../ui/js/views/agents.js";

const now = Date.parse("2026-01-01T12:00:00Z");

/**
 * Concatenates the text children of a vnode tree.
 * @param {object|string|null} node vnode
 * @returns {string} the rendered text
 */
const text = node => node == null ? "" : typeof node === "string" ? node
  : typeof node === "object" ? (node.children ?? []).map(text).join("") : String(node);

test("AC-1: the Agents source strip shows the source's condition status", () => {
  const sources = [{
    id: "synthetic", label: "Synthetic Provider", complete: true, unreadable: 0, stale: false,
    condition: { status: "Needs sign-in", hint: "Run gh auth login" },
    fetchedAt: new Date(now - 60_000).toISOString(), intervalMs: 45_000,
    capabilities: { scopeAuthority: true },
  }];
  const state = { now, filters: {}, snapshot: { sessions: [], sources } };
  const shown = text(AgentsView({ state, actions: { filter() {}, select() {} } }));
  assert.match(shown, /Synthetic Provider/);
  assert.match(shown, /Needs sign-in/);
});
