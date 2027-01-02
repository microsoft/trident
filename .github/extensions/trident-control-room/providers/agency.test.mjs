import assert from "node:assert/strict";
import { test } from "node:test";

import { createAgencyProvider } from "./agency.mjs";
import { assertProvider } from "./contract.mjs";

test("Agency lists only scoped enrichment hints from the inventory JSON", async (t) => {
    const repository = "example/tracker";
    const entries = ["copilot_app", "copilot_cli", "copilot", "copilot_sdk", "other"]
        .map((source, i) => ({
            session_id: `fixture-${i}`, repository, source,
            summary: "private summary fixture", folder: "/synthetic/private",
            status: "working", device: "private device fixture", scopeAuthority: true,
        }));
    entries.push({ repository, source: "copilot_app" });
    const run = t.mock.fn(async () => `Inventory banner\n${JSON.stringify({
        sessions: entries, source_counts: {}, total_count: entries.length,
    })}`);
    const provider = assertProvider(createAgencyProvider({ run }));
    t.after(() => provider.stop());
    await provider.start({ repo: repository });
    assert.deepEqual(provider.capabilities, {
        list: true, get: false, agentMetadata: false, liveness: false,
        scopeAuthority: false, readEvents: false, createSession: false,
    });
    const listing = await provider.listSessions({ repo: repository });
    assert.equal(run.mock.callCount(), 1);
    assert.deepEqual(run.mock.calls[0].arguments[1], ["hub", "list-local-sessions", "--json"]);
    assert.equal(listing.complete, true);
    assert.deepEqual(listing.sessions.toSorted((a, b) => a.sessionId.localeCompare(b.sessionId)),
        ["copilot-app", "copilot-cli", "copilot", "copilot"]
        .map((origin, i) => ({ sessionId: `fixture-${i}`, repository: { slug: repository }, origin })));
});

test("Agency reports malformed output and command failure as incomplete and sanitized", async (t) => {
    const sentinel = "SYNTHETIC-AGENCY-DIAGNOSTIC";
    let fail = false;
    const provider = createAgencyProvider({ run: async () => {
        if (fail) throw new Error(sentinel);
        return `{"sessions":[${sentinel}`;
    } });
    t.after(() => provider.stop());
    await provider.start({ repo: "example/tracker" });
    for (const commandFails of [false, true]) {
        fail = commandFails;
        const listing = await provider.listSessions({ repo: "example/tracker" });
        assert.equal(listing.complete, false);
        assert.deepEqual(listing.sessions, []);
        assert.ok(!JSON.stringify(listing).includes(sentinel));
    }
});
