// Reference tests for the provider contract (job t3, AC-1).
import { test } from "node:test";
import assert from "node:assert/strict";

import { PROVIDER_CONTRACT, assertProvider } from "./contract.mjs";

/**
 * Builds a provider whose methods agree with its capabilities.
 * @param {object} [overrides] fields that replace the consistent defaults
 * @returns {object} a provider object
 */
function consistentProvider(overrides = {}) {
  return {
    id: "fake",
    label: "Fake provider",
    contract: "tracker/provider@1",
    capabilities: {
      list: true,
      get: true,
      readEvents: "content",
      agentMetadata: false,
      liveness: false,
      scopeAuthority: false,
      createSession: false,
    },
    start() {},
    stop() {},
    listSessions() {},
    getSession() {},
    readEvents() {},
    ...overrides,
  };
}

test("PROVIDER_CONTRACT is tracker/provider@1", () => {
  assert.equal(PROVIDER_CONTRACT, "tracker/provider@1");
});

test("assertProvider accepts a consistent provider and returns it", () => {
  const provider = consistentProvider();
  assert.equal(assertProvider(provider), provider);
});

test("assertProvider fails when a capability is declared but its method is missing", () => {
  const provider = consistentProvider();
  delete provider.listSessions;
  assert.throws(() => assertProvider(provider), Error);
});

test("assertProvider fails when a method is present but its capability is off", () => {
  const provider = consistentProvider();
  provider.capabilities = { ...provider.capabilities, get: false };
  assert.throws(() => assertProvider(provider), Error);
});

test("assertProvider fails when readEvents capability and method disagree", () => {
  const provider = consistentProvider();
  provider.capabilities = { ...provider.capabilities, readEvents: false };
  assert.throws(() => assertProvider(provider), Error);
});

test("assertProvider fails when createSession {backend} has no createSession method", () => {
  const provider = consistentProvider();
  provider.capabilities = { ...provider.capabilities, createSession: { backend: "cli" } };
  assert.throws(() => assertProvider(provider), Error);
});

test("assertProvider fails when readEvents capability is declared but the method is missing", () => {
  const provider = consistentProvider();
  delete provider.readEvents;
  assert.throws(() => assertProvider(provider), Error);
});

test("assertProvider fails when a createSession method is present but its capability is false", () => {
  const provider = consistentProvider({ createSession() {} });
  assert.throws(() => assertProvider(provider), Error);
});
