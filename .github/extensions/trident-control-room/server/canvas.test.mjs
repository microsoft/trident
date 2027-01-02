// Reference tests for the canvas actions and canvas URL choice (job t2, AC-5, AC-8).
import assert from "node:assert/strict";
import { test } from "node:test";

import { CANVAS_EXPOSURE, createCanvasActions, selectCanvasUrl } from "./canvas.mjs";

const SENTINEL = "SENTINEL-PROMPT";
const ALLOWLIST = ["closedAt", "createdAt", "key", "lastActivityAt", "origin", "state"];

/**
 * Builds a session row that carries the sentinel in every field outside the allowlist.
 * @param {string} key the session key
 * @param {object} [overrides] fields to replace
 * @returns {object} a snapshot row
 */
function sentinelRow(key, overrides = {}) {
    return {
        key,
        sessionId: key,
        state: "open",
        origin: "cli",
        createdAt: "2026-12-30T11:00:00.000Z",
        lastActivityAt: "2026-12-30T11:55:00.000Z",
        closedAt: null,
        title: SENTINEL,
        branch: `user/${SENTINEL}`,
        cwd: `/work/${SENTINEL}`,
        prompt: SENTINEL,
        repository: { slug: "microsoft/trident", note: SENTINEL },
        agent: { name: SENTINEL },
        extra: SENTINEL,
        ...overrides,
    };
}

/**
 * Creates the actions over stub snapshot and getSession sources.
 * @returns {{actions: Map<string, object>, order: string[]}} actions by name and their order
 */
function makeActions() {
    const rows = [sentinelRow("s1"), sentinelRow("s2", { state: "closed", closedAt: "2026-12-30T11:59:00.000Z" })];
    const list = createCanvasActions({
        snapshot: async () => ({ sessions: rows.map((row) => ({ ...row })), factories: [], sources: [], requests: [], generatedAt: "2026-12-30T12:00:00.000Z" }),
        getSession: async (key) => {
            const row = rows.find((candidate) => candidate.key === key);
            return row ? { ...row } : null;
        },
    });
    assert.ok(Array.isArray(list));
    return { actions: new Map(list.map((action) => [action.name, action])), order: list.map((action) => action.name) };
}

/**
 * Asserts that a row holds exactly the allowlisted fields.
 * @param {object} row an action result row
 */
function assertAllowlisted(row) {
    assert.deepEqual(Object.keys(row).sort(), ALLOWLIST);
}

test("AC-5: the canvas offers get_sessions, get_session and refresh", () => {
    const { order, actions } = makeActions();
    assert.deepEqual(order, ["get_sessions", "get_session", "refresh"]);
    for (const action of actions.values()) {
        assert.equal(typeof action.handler, "function");
        assert.equal(typeof action.description, "string");
    }
});

for (const name of ["get_sessions", "refresh"]) {
    test(`AC-5: ${name} returns only allowlisted fields`, async () => {
        const { actions } = makeActions();
        const result = await actions.get(name).handler({ input: {} });
        assert.doesNotMatch(JSON.stringify(result), new RegExp(SENTINEL));
        assert.equal(result.sessions.length, 2);
        result.sessions.forEach(assertAllowlisted);
        assert.deepEqual(result.sessions.map((row) => row.key), ["s1", "s2"]);
        assert.equal(result.sessions[1].state, "closed");
        assert.equal(result.sessions[1].closedAt, "2026-12-30T11:59:00.000Z");
    });
}

test("AC-5: get_session returns only allowlisted fields, and null for an unknown key", async () => {
    const { actions } = makeActions();
    const getSession = actions.get("get_session");
    const found = await getSession.handler({ input: { key: "s1" } });
    assert.doesNotMatch(JSON.stringify(found), new RegExp(SENTINEL));
    assertAllowlisted(found.session);
    assert.equal(found.session.key, "s1");
    assert.equal(found.session.state, "open");

    const missing = await getSession.handler({ input: { key: "nope" } });
    assert.deepEqual(missing, { session: null });
});

test("AC-5: a row missing allowlisted fields still has exactly the allowlisted keys", async () => {
    const list = createCanvasActions({
        snapshot: async () => ({ sessions: [{ key: "s3", title: SENTINEL, state: "unknown" }], generatedAt: "2026-12-30T12:00:00.000Z" }),
        getSession: async () => null,
    });
    const result = await list.find((action) => action.name === "get_sessions").handler({ input: {} });
    assertAllowlisted(result.sessions[0]);
    assert.doesNotMatch(JSON.stringify(result), new RegExp(SENTINEL));
});

test("AC-8: the canvas URL is the full one only when the setting is not-exposed", () => {
    const urls = { url: "http://127.0.0.1:1/t/FULLFULLFULLFULLFULLFU/", reducedUrl: "http://127.0.0.1:1/t/REDUCEDREDUCEDREDUCED/" };
    assert.equal(selectCanvasUrl(urls, "not-exposed"), urls.url);
    assert.equal(selectCanvasUrl(urls, "could-be-exposed"), urls.reducedUrl);
});

test("AC-8: the shipped exposure setting is the T1 result could-be-exposed", () => {
    assert.equal(CANVAS_EXPOSURE, "could-be-exposed");
});
