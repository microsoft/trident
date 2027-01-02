// Reference tests for the session-state provider (job t3, AC-2..AC-5).
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";

import { assertProvider } from "./contract.mjs";
import { createSessionStateProvider } from "./session-state.mjs";

const ROOT = fileURLToPath(new URL("../test/fixtures/session-state/", import.meta.url));
const NOW = Date.parse("2026-12-30T12:00:00.000Z");
// Pids of the fixture lock files whose process the fake reports alive.
const ALIVE = new Set([1001, 1002, 1003, 1007, 1008, 1009]);

/**
 * Creates the provider over the fixture root with an injected clock and process probe.
 * @returns {object} the session-state provider
 */
function makeProvider() {
  return createSessionStateProvider({
    root: ROOT,
    now: () => NOW,
    isProcessAlive: (pid) => ALIVE.has(Number(pid)),
  });
}

/**
 * Converts a timestamp in any of the usual forms (ISO string, Date, epoch ms) to epoch ms.
 * @param {string|number|Date} value the timestamp
 * @returns {number} epoch milliseconds
 */
function ms(value) {
  return new Date(value).getTime();
}

test("the session-state provider satisfies the provider contract", () => {
  const provider = makeProvider();
  assert.equal(assertProvider(provider), provider);
  assert.equal(provider.id, "session-state");
});

// AC-2: state from the fixtures.
for (const [sessionId, expected] of [
  ["fx-working", "working"],
  ["fx-needs-input", "needs-input"],
  ["fx-open", "open"],
  ["fx-closed-by-marker", "closed"],
  ["fx-idle-31-min", "closed"],
  ["fx-unknown", "unknown"],
]) {
  test(`AC-2: ${sessionId} has state ${expected}`, async () => {
    const session = await makeProvider().getSession(sessionId);
    assert.ok(session, `getSession(${sessionId}) returned no record`);
    assert.equal(session.sessionId, sessionId);
    assert.equal(session.state, expected);
  });
}

test("AC-2: a shutdown marker gives closedAt at the marker; an open session has no closedAt", async () => {
  const provider = makeProvider();
  const closed = await provider.getSession("fx-closed-by-marker");
  assert.equal(ms(closed.closedAt), Date.parse("2026-12-30T11:56:00.000Z"));
  const open = await provider.getSession("fx-open");
  assert.equal(open.closedAt, null);
});

test("AC-2: closed after 30 min idle has closedAt at the last activity", async () => {
  const session = await makeProvider().getSession("fx-idle-31-min");
  assert.equal(ms(session.closedAt), Date.parse("2026-12-30T11:29:00.000Z"));
});

// AC-3: agent metadata.
test("AC-3: a top-level supervisor selection is the current agent and a factory root", async () => {
  const session = await makeProvider().getSession("fx-factory-root");
  assert.ok(session.agent, "agent metadata missing");
  // The later nested selection (tf-coder, inside a subagent) must not replace it.
  assert.equal(session.agent.current, "tf-supervisor");
  assert.equal(session.agent.isFactoryRoot, true);
});

test("AC-3: members are keyed by toolCallId with their state", async () => {
  const session = await makeProvider().getSession("fx-factory-root");
  const byCall = new Map(session.agent.members.map((m) => [m.toolCallId, m]));
  assert.equal(session.agent.members.length, 4);
  assert.equal(byCall.get("call-arch").agentName, "tf-architect");
  assert.equal(byCall.get("call-arch").displayName, "Architect");
  assert.equal(byCall.get("call-arch").state, "completed");
  assert.equal(byCall.get("call-cod").agentName, "tf-coder");
  assert.equal(byCall.get("call-cod").state, "failed");
  assert.equal(byCall.get("call-cod2").agentName, "tf-coder");
  assert.equal(byCall.get("call-cod2").state, "completed");
  assert.equal(byCall.get("call-qa").state, "running");
});

test("AC-3: a nested supervisor selection is not the current agent nor a factory root", async () => {
  const session = await makeProvider().getSession("fx-nested-supervisor");
  assert.ok(session.agent, "agent metadata missing");
  assert.equal(session.agent.current, null);
  assert.equal(session.agent.isFactoryRoot, false);
  assert.equal(session.agent.members.length, 1);
  assert.equal(session.agent.members[0].toolCallId, "call-gp");
});

// AC-4: malformed files are counted, not thrown.
test("AC-4: malformed workspace.yaml and events.jsonl are counted as unreadable", async () => {
  const result = await makeProvider().listSessions();
  assert.equal(result.complete, true);
  assert.equal(result.condition.unreadable, 2);
  const ids = result.sessions.map((s) => s.sessionId);
  assert.ok(!ids.includes("fx-malformed-workspace"), "session without a readable workspace.yaml was listed");
  assert.ok(ids.includes("fx-malformed-events"), "session with a bad events line was not listed");
  assert.ok(ids.includes("fx-cli-created"), "block-scalar name made a session unreadable");
  assert.ok(ids.includes("fx-another-repo"), "quoted name made a session unreadable");
});

test("AC-4: getSession of a malformed session returns null", async () => {
  assert.equal(await makeProvider().getSession("fx-malformed-workspace"), null);
});

test("AC-4: listSessions({repo}) keeps only that repository's sessions", async () => {
  const result = await makeProvider().listSessions({ repo: "Microsoft/Trident" });
  const ids = result.sessions.map((s) => s.sessionId);
  assert.ok(ids.includes("fx-working"));
  assert.ok(!ids.includes("fx-another-repo"));
});

// AC-5: transcript reading.
test("AC-5: readEvents returns nothing unless the transcript is shown", async () => {
  const provider = makeProvider();
  const hidden = await provider.readEvents("fx-open", { after: 2 });
  assert.deepEqual(hidden.entries, []);
  assert.equal(hidden.next, 2);
});

test("AC-5: readEvents returns the entries after an offset when shown", async () => {
  const provider = makeProvider();
  provider.setTranscriptShown("fx-open", true);
  const result = await provider.readEvents("fx-open", { after: 2 });
  assert.deepEqual(result.entries.map((e) => e.seq), [2, 3, 4, 5]);
  assert.deepEqual(result.entries.map((e) => e.type), [
    "assistant.turn_start",
    "tool.execution_start",
    "tool.execution_complete",
    "assistant.turn_end",
  ]);
  assert.equal(result.next, 6);

  provider.setTranscriptShown("fx-open", false);
  const hiddenAgain = await provider.readEvents("fx-open", { after: 0 });
  assert.deepEqual(hiddenAgain.entries, []);
});
