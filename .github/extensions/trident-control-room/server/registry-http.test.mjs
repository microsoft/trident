import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { syncBuiltinESMExports } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { PROVIDER_CONTRACT } from "../providers/contract.mjs";
import { createSessionStateProvider } from "../providers/session-state.mjs";
import { createRegistry } from "../service/registry.mjs";
import { createCanvasActions } from "./canvas.mjs";
import { startServer } from "./http.mjs";
import { createSnapshotSource } from "./snapshot.mjs";

const REPO = "example/tracker";
const TIME = "2026-01-01T00:00:00.000Z";
const TRANSCRIPT = "SYNTHETIC-TRANSCRIPT-CONTENT";

function provider(id, listSessions, content = {}) {
    const canRead = Boolean(content.readEvents);
    return {
        id, label: id, contract: PROVIDER_CONTRACT, start() {}, stop() {}, listSessions, ...content,
        capabilities: {
            list: true, get: canRead, agentMetadata: true, liveness: false, scopeAuthority: true,
            readEvents: canRead ? "content" : false, createSession: false,
        },
    };
}

const listing = (sessions) => ({ complete: true, sessions, condition: { unreadable: 0 } });
const record = (sessionId, fields = {}) => ({
    sessionId, repository: { slug: REPO }, state: "open", origin: "copilot", ...fields,
});
const detailPath = (key) => `api/sessions/${key}`;
const transcriptPath = (key) => `${detailPath(key)}/transcript`;

async function fixture(t, providers, transcriptsAllowed) {
    const registry = createRegistry({
        repo: { slug: REPO }, now: () => Date.parse(TIME), providers: providers.map((provider) => ({ provider })),
    });
    t.after(() => registry.stop());
    const source = createSnapshotSource({ registry, transcriptsAllowed });
    await source.start();
    const server = await startServer(source);
    t.after(() => server.close());
    const index = await (await fetch(server.url)).text();
    const csrf = /<meta name="tracker-csrf" content="([^"]+)">/.exec(index)?.[1];
    assert.ok(csrf, "the full index grants valid CSRF");
    const request = async (route, { reduced = false, show, validCsrf = true } = {}) => {
        const post = show === undefined ? {} : {
            method: "POST",
            headers: { "Content-Type": "application/json", ...(validCsrf ? { "X-Tracker-CSRF": csrf } : {}) },
            body: JSON.stringify({ show }),
        };
        const response = await fetch(new URL(route, reduced ? server.reducedUrl : server.url), post);
        const text = await response.text();
        return { status: response.status, body: text ? JSON.parse(text) : undefined };
    };
    const actions = Object.fromEntries(createCanvasActions(source).map(({ name, handler }) => [name, handler]));
    return { registry, request, actions };
}

test("HTTP snapshot and detail use a populated merged cache even while a refresh is blocked", { timeout: 5000 }, async (t) => {
    const blocked = Promise.withResolvers();
    t.after(() => blocked.resolve());
    const beganRefresh = Promise.withResolvers();
    const root = record("root", {
        title: "Synthetic root", agent: { current: "tf-supervisor", isFactoryRoot: true }, discardedContent: TRANSCRIPT,
    });
    const child = record("child", { agent: { isFactoryRoot: false }, discardedContent: TRANSCRIPT });
    let pause = false;
    let rows = [root, child];
    const list = t.mock.fn(async () => {
        if (pause) {
            beganRefresh.resolve();
            await blocked.promise;
        }
        return listing(rows);
    });
    const getSession = t.mock.fn(async () => root);
    const authority = provider("authority", list);
    authority.capabilities.get = true;
    authority.getSession = getSession;
    const { request, registry, actions } = await fixture(t, [
        authority,
        provider("overlap", async () => listing([record("root", { title: "Synthetic root" })])),
    ]);
    const first = await request("api/snapshot");
    assert.equal(first.status, 200);
    assert.deepEqual(Object.keys(first.body).sort(), ["factories", "generatedAt", "requests", "sessions", "sources"]);
    assert.deepEqual(first.body.sessions.map(({ key }) => key).sort(), ["child", "root"]);
    assert.deepEqual(first.body.factories.map(({ key, sessionKey, state, stale, stage }) => ({ key, sessionKey, state, stale, stage })),
        [{ key: "session:root", sessionKey: "root", state: "open", stale: false,
            stage: { available: false, label: "Stage unavailable" } }]);
    assert.deepEqual(first.body.requests, []);
    assert.equal(first.body.generatedAt, TIME);
    assert.deepEqual(first.body.sources.toSorted((a, b) => a.id.localeCompare(b.id))
        .map(({ id, label, complete, unreadable, fetchedAt, stale }) => ({
            id, label, complete, unreadable, fetchedAt, stale,
        })), ["authority", "overlap"].map((id) => ({
        id, label: id, complete: true, unreadable: 0, fetchedAt: TIME, stale: false,
    })));
    assert.ok(!JSON.stringify(first.body).includes(TRANSCRIPT));
    assert.deepEqual(await request("api/snapshot"), first);
    assert.equal(list.mock.callCount(), 1);

    pause = true;
    const refreshing = registry.refresh();
    try {
        await beganRefresh.promise;
        assert.deepEqual(await request("api/snapshot"), first);
        const full = await request(detailPath("root"));
        const reduced = await request(detailPath("root"), { reduced: true });
        const reducedSnapshot = await request("api/snapshot", { reduced: true });
        assert.equal(full.status, 200);
        assert.equal(full.body.key, "root");
        assert.equal(full.body.title, "Synthetic root");
        assert.deepEqual(reduced, { status: 200, body: { ...full.body, title: "" } });
        assert.ok(reducedSnapshot.body.sessions.every(({ title }) => title === ""));
        assert.ok(!JSON.stringify([full, reducedSnapshot]).includes(TRANSCRIPT));
        assert.equal(list.mock.callCount(), 2);
        assert.equal(getSession.mock.callCount(), 0);
    } finally {
        pause = false;
        blocked.resolve();
        await refreshing;
    }
    rows = [root, record("after-refresh")];
    const result = await actions.refresh({});
    assert.deepEqual(result, await actions.get_sessions({}));
    assert.deepEqual(result.sessions.map(({ key }) => key).sort(), ["after-refresh", "root"]);
    assert.equal(list.mock.callCount(), 3);
});

test("HTTP and canvas scope keys, and only permitted transcript requests reach the provider", async (t) => {
    let allowed = true;
    let shown = false;
    const getSession = t.mock.fn(async (key) => record(key));
    const getWorkspaceIdentity = t.mock.fn(async (sessionId) => ({ sessionId, repository: { slug: REPO } }));
    const setTranscriptShown = t.mock.fn((_key, value) => { shown = value; });
    const readEvents = t.mock.fn(async (_key, { after }) => shown
        ? { entries: [{ seq: after, data: { content: TRANSCRIPT } }], next: after + 1 }
        : { entries: [], next: after });
    const { request, actions } = await fixture(t, [provider("content", async () => listing([
        record("inside", { title: "Synthetic display", discardedContent: TRANSCRIPT }),
        record("foreign", { repository: { slug: "other/tracker" } }),
    ]), { getSession, getWorkspaceIdentity, setTranscriptShown, readEvents })], () => allowed);

    for (const key of ["foreign", "unknown"]) {
        for (const reduced of [false, true]) {
            assert.equal((await request(detailPath(key), { reduced })).status, 404);
        }
        for (const options of [{}, { show: true }, { show: false }]) {
            assert.equal((await request(transcriptPath(key), options)).status, 404);
        }
    }
    assert.deepEqual(await actions.get_session({ input: { key: "foreign" } }), { session: null });
    const path = transcriptPath("inside");
    for (const options of [{ reduced: true }, { reduced: true, show: true }, { reduced: true, show: false },
        { show: true, validCsrf: false }]) {
        assert.equal((await request(path, options)).status, 403);
    }
    for (const method of [getSession, getWorkspaceIdentity, setTranscriptShown, readEvents]) {
        assert.equal(method.mock.callCount(), 0);
    }

    const after = `${path}?after=2`;
    assert.deepEqual(await request(after), { status: 200, body: { entries: [], next: 2 } });
    assert.deepEqual(await request(path, { show: true }), { status: 200, body: { shown: true } });
    assert.deepEqual(await request(after), {
        status: 200, body: { entries: [{ seq: 2, data: { content: TRANSCRIPT } }], next: 3 },
    });
    const canvasResult = await actions.get_session({ input: { key: "inside" } });
    assert.equal(canvasResult.session.key, "inside");
    assert.ok(!JSON.stringify(canvasResult).includes(TRANSCRIPT));
    allowed = false;
    assert.equal((await request(after)).status, 403);
    assert.equal(readEvents.mock.callCount(), 2);
    assert.equal(getWorkspaceIdentity.mock.callCount(), 3);
    assert.deepEqual(await request(path, { show: false }), { status: 200, body: { shown: false } });
    allowed = true;
    assert.deepEqual(await request(after), { status: 200, body: { entries: [], next: 2 } });
    assert.deepEqual(getWorkspaceIdentity.mock.calls.map(({ arguments: args }) => args), Array.from({ length: 5 }, () => ["inside"]));
    assert.equal(getSession.mock.callCount(), 0);
});

test("real provider refuses reassigned transcripts before refresh without reading, parsing or toggling", async (t) => {
    const root = await fs.mkdtemp(join(tmpdir(), "tracker-reassign-"));
    t.after(() => fs.rm(root, { recursive: true, force: true }));
    const dir = join(root, "reassigned");
    await fs.mkdir(dir);
    const workspace = join(dir, "workspace.yaml");
    const log = join(dir, "events.jsonl");
    const writeRepo = (repo) => fs.writeFile(workspace, `id: reassigned\nrepository: ${repo}\n`);
    const event = (content) => JSON.stringify({ type: "user.message", timestamp: TIME, data: { content } }) + "\n";
    await writeRepo(REPO);
    await fs.writeFile(log, event("SYNTHETIC-INITIAL"));
    const provider = createSessionStateProvider({ root, isProcessAlive: () => false });
    let allowed = false;
    const { request, registry } = await fixture(t, [provider], () => allowed);
    const read = t.mock.method(fs, "readFile");
    // The provider imports readFile by name; synchronize the test-only spy and restore it.
    syncBuiltinESMExports();
    t.after(() => { read.mock.restore(); syncBuiltinESMExports(); });
    const parse = t.mock.method(JSON, "parse");
    const toggle = t.mock.method(provider, "setTranscriptShown");
    const eventReads = () => read.mock.calls.filter(({ arguments: [path] }) => path === log).length;
    const parses = (line) => parse.mock.calls.filter(({ arguments: [text] }) => text === line.trim()).length;
    const path = transcriptPath("reassigned");

    // A size change defeats a metadata cache that might otherwise hide an unauthorized lookup.
    const visible = event(TRANSCRIPT);
    await fs.writeFile(log, visible);
    assert.deepEqual(await request(path, { show: true }), { status: 200, body: { shown: true } });
    assert.equal(toggle.mock.callCount(), 1);
    assert.equal(eventReads(), 0);
    assert.equal(parses(visible), 0);
    allowed = true;
    const authorized = await request(path);
    assert.equal(authorized.status, 200);
    assert.equal(authorized.body.entries[0].data.content, TRANSCRIPT);
    assert.ok(eventReads() > 0, "the spy observes a real authorized event-file read");
    assert.ok(parses(visible) > 0, "the spy observes a real authorized event parse");

    await writeRepo("foreign/tracker");
    const foreign = event("SYNTHETIC-NOW-FOREIGN-REPLACEMENT");
    await fs.writeFile(log, foreign);
    assert.equal(registry.getSession("reassigned").repository.slug, REPO);
    read.mock.resetCalls();
    parse.mock.resetCalls();
    toggle.mock.resetCalls();
    for (const [operation, options] of [["GET", {}], ["Show", { show: true }], ["Hide", { show: false }]]) {
        const { status } = await request(path, options);
        assert.deepEqual({
            status, eventReads: eventReads(), eventParses: parses(foreign), toggles: toggle.mock.callCount(),
        }, { status: 404, eventReads: 0, eventParses: 0, toggles: 0 }, operation);
    }
});
