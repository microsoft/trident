// Server capability decoration: snapshot and session rows carry `capabilities`, sources carry the
// provider's declared capabilities, and the reduced view marks every transcript unavailable.
import assert from "node:assert/strict";
import { test } from "node:test";

import { PROVIDER_CONTRACT } from "../../providers/contract.mjs";
import { startServer } from "../../server/http.mjs";
import { createSnapshotSource } from "../../server/snapshot.mjs";
import { createRegistry } from "../../service/registry.mjs";

const REPO = "example/tracker";
const TIME = "2026-01-01T00:00:00.000Z";
const CLOUD_URL = "https://github.com/example/tracker/tasks/7";

const record = (sessionId, fields = {}) => ({
    sessionId, repository: { slug: REPO }, state: "open", origin: "copilot", title: `Synthetic ${sessionId}`, ...fields,
});

/** A synthetic provider; `content` makes it a transcript-capable (readEvents: "content") source. */
function provider(id, list, content) {
    return {
        id, label: id, contract: PROVIDER_CONTRACT, start() {}, stop() {}, listSessions: list,
        capabilities: {
            list: true, get: false, agentMetadata: true, liveness: false, scopeAuthority: true,
            readEvents: content ? "content" : false, createSession: false,
        },
        ...(content && {
            getWorkspaceIdentity: async (sessionId) => ({ sessionId, repository: { slug: REPO } }),
            setTranscriptShown: async () => {},
            readEvents: async (_ref, { after }) => ({ entries: [], next: after }),
        }),
    };
}

/**
 * The design leaves the container of `providerCapabilities` open ("the map built from its
 * providers"); this value answers both `map.get(id)` and `map[id]`.
 */
function capabilityMap(providers) {
    const entries = providers.map(({ id, capabilities }) => [id, capabilities]);
    return Object.assign(new Map(entries), Object.fromEntries(entries));
}

async function fixture(t) {
    let contentComplete = true;
    const content = provider("synthetic-content", async () => contentComplete
        ? { complete: true, condition: { unreadable: 0 }, sessions: [
            record("readable"),
            record("cloudy", { cloud: { taskId: "7", attempt: 1, state: "queued", htmlUrl: CLOUD_URL } }),
        ] }
        : { complete: false, condition: { unreadable: 0 }, sessions: [] }, true);
    const meta = provider("synthetic-meta", async () => ({
        complete: true, condition: { unreadable: 0 }, sessions: [record("metadata-only")],
    }), false);
    const providers = [content, meta];
    const registry = createRegistry({
        repo: { slug: REPO }, now: () => Date.parse(TIME), providers: providers.map((p) => ({ provider: p })),
    });
    t.after(() => registry.stop());
    const source = createSnapshotSource({
        registry, transcriptsAllowed: () => true, providerCapabilities: capabilityMap(providers),
    });
    await source.start();
    return { source, providers, registry, makeContentStale: () => { contentComplete = false; } };
}

const byKey = (snapshot) => Object.fromEntries(snapshot.sessions.map((row) => [row.key, row]));

test("snapshot and session rows carry transcript and openInCloud capabilities", async (t) => {
    const { source } = await fixture(t);
    const rows = byKey(await source.snapshot());
    assert.deepEqual(rows.readable.capabilities, { transcript: "hidden", openInCloud: false });
    assert.deepEqual(rows.cloudy.capabilities, { transcript: "hidden", openInCloud: true });
    assert.deepEqual(rows["metadata-only"].capabilities, { transcript: "unavailable", openInCloud: false });
    for (const key of ["readable", "cloudy", "metadata-only"]) {
        assert.deepEqual((await source.getSession(key)).capabilities, rows[key].capabilities, key);
    }
});

test("Show and Hide switch the row's transcript capability between shown and hidden", async (t) => {
    const { source } = await fixture(t);
    assert.deepEqual(await source.handlers.showTranscript("readable", { show: true }), { shown: true });
    assert.equal(byKey(await source.snapshot()).readable.capabilities.transcript, "shown");
    assert.equal((await source.getSession("readable")).capabilities.transcript, "shown");
    assert.equal(byKey(await source.snapshot()).cloudy.capabilities.transcript, "hidden");
    assert.deepEqual(await source.handlers.showTranscript("readable", { show: false }), { shown: false });
    assert.equal(byKey(await source.snapshot()).readable.capabilities.transcript, "hidden");
});

test("a row whose only content source is stale has no transcript", async (t) => {
    const { source, registry, makeContentStale } = await fixture(t);
    makeContentStale();
    await registry.refresh();
    const row = byKey(await source.snapshot()).readable;
    assert.equal(row.stale, true, "the fixture makes the row stale");
    assert.equal(row.capabilities.transcript, "unavailable");
});

test("snapshot sources carry their provider's declared capabilities", async (t) => {
    const { source, providers } = await fixture(t);
    const sources = Object.fromEntries((await source.snapshot()).sources.map((s) => [s.id, s]));
    for (const { id, capabilities } of providers) assert.deepEqual(sources[id].capabilities, capabilities, id);
});

test("HTTP full view keeps capabilities; the reduced view marks every transcript unavailable", async (t) => {
    const { source } = await fixture(t);
    const server = await startServer(source);
    t.after(() => server.close());
    const get = async (base, route) => (await fetch(new URL(route, base))).json();

    const full = byKey(await get(server.url, "api/snapshot"));
    assert.equal(full.readable.capabilities.transcript, "hidden");
    assert.equal(full.cloudy.capabilities.openInCloud, true);

    const reduced = await get(server.reducedUrl, "api/snapshot");
    assert.equal(reduced.sessions.length, 3);
    for (const row of reduced.sessions) {
        assert.equal(row.title, "");
        assert.equal(row.capabilities?.transcript, "unavailable", row.key);
    }
    const detail = await get(server.reducedUrl, "api/sessions/readable");
    assert.equal(detail.capabilities?.transcript, "unavailable");
});
