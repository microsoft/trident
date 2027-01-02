// Reference tests for job t8 (AC-2, AC-3): the server-held Allow transcripts setting, the
// `api/settings` route and the reduced-token `api/open-full` route.
import assert from "node:assert/strict";
import { request } from "node:http";
import { test } from "node:test";

import { PROVIDER_CONTRACT } from "../providers/contract.mjs";
import { createRegistry } from "../service/registry.mjs";
import { startServer } from "./http.mjs";
import { createSnapshotSource } from "./snapshot.mjs";

const REPO = "example/tracker";
const TIME = "2026-01-01T00:00:00.000Z";
const CSRF_META = /<meta name="tracker-csrf" content="([A-Za-z0-9_-]{22})">/;

/**
 * Sends one HTTP request to a loopback URL and reads the whole response.
 * @param {string|URL} url target URL
 * @param {{method?: string, headers?: object, body?: string}} [options] request options
 * @returns {Promise<{status: number, body: string}>} the response
 */
async function send(url, { method = "GET", headers = {}, body } = {}) {
    const response = await new Promise((resolve, reject) => {
        const req = request(url, { method, agent: false, headers, signal: AbortSignal.timeout(3000) }, resolve);
        req.once("error", reject);
        req.end(body);
    });
    response.setEncoding("utf8");
    let text = "";
    for await (const chunk of response) text += chunk;
    return { status: response.statusCode, body: text };
}

/** A transcript-capable synthetic provider with one readable session. */
function contentProvider() {
    return {
        id: "synthetic-content", label: "synthetic-content", contract: PROVIDER_CONTRACT, start() {}, stop() {},
        listSessions: async () => ({ complete: true, condition: { unreadable: 0 }, sessions: [
            { sessionId: "readable", repository: { slug: REPO }, state: "open", origin: "copilot", title: "Synthetic" },
        ] }),
        capabilities: {
            list: true, get: false, agentMetadata: true, liveness: false, scopeAuthority: true,
            readEvents: "content", createSession: false,
        },
        getWorkspaceIdentity: async (sessionId) => ({ sessionId, repository: { slug: REPO } }),
        setTranscriptShown: async () => {},
        readEvents: async (_ref, { after }) => ({ entries: [], next: after }),
    };
}

/**
 * Starts a server over a real snapshot source created WITHOUT `transcriptsAllowed`, so the
 * server-held setting decides, and with a recording fake `openBrowser`.
 * @param {import("node:test").TestContext} t test context used to stop everything
 * @returns {Promise<object>} the server, its CSRF value and the opener's call log
 */
async function fixture(t) {
    const provider = contentProvider();
    const registry = createRegistry({
        repo: { slug: REPO }, now: () => Date.parse(TIME), providers: [{ provider }],
    });
    t.after(() => registry.stop());
    const source = createSnapshotSource({
        registry, providerCapabilities: new Map([[provider.id, provider.capabilities]]),
    });
    await source.start();
    const opened = [];
    const server = await startServer({
        ...source,
        openBrowser: async (url) => {
            opened.push(url);
            return { opened: true };
        },
    });
    t.after(() => server.close());
    const match = CSRF_META.exec((await send(server.url)).body);
    assert.ok(match, "the full-token index.html must carry the tracker-csrf meta");
    return { server, csrf: match[1], opened };
}

const json = { "Content-Type": "application/json" };
const getJson = async (base, route) => {
    const reply = await send(new URL(route, base));
    assert.equal(reply.status, 200, `GET ${route}`);
    return JSON.parse(reply.body);
};
const setAllow = (f, value) => send(new URL("api/settings", f.server.url), {
    method: "POST", headers: { ...json, "X-Tracker-CSRF": f.csrf }, body: JSON.stringify({ allowTranscripts: value }),
});
const transcriptOf = async (base) => (await getJson(base, "api/snapshot")).sessions
    .find((row) => row.key === "readable").capabilities.transcript;
const tokenOf = (url) => new URL(url).pathname.split("/")[2];

test("AC-2: GET api/settings answers {allowTranscripts, version} on both tokens, off by default", async (t) => {
    const { server } = await fixture(t);
    for (const base of [server.url, server.reducedUrl]) {
        const settings = await getJson(base, "api/settings");
        assert.deepEqual(Object.keys(settings).sort(), ["allowTranscripts", "version"], base);
        assert.equal(settings.allowTranscripts, false);
        assert.equal(typeof settings.version, "string");
        assert.match(settings.version, /^\d+\.\d+\.\d+/);
    }
});

test("AC-2: with the setting off (default) rows are unavailable and transcript reads are 403", async (t) => {
    const { server } = await fixture(t);
    assert.equal(await transcriptOf(server.url), "unavailable");
    assert.equal((await getJson(server.url, "api/sessions/readable")).capabilities.transcript, "unavailable");
    const read = await send(new URL("api/sessions/readable/transcript?after=0", server.url));
    assert.equal(read.status, 403);
});

test("AC-2: POST api/settings (full token, CSRF) turns transcripts on and off", async (t) => {
    const f = await fixture(t);
    const on = await setAllow(f, true);
    assert.equal(on.status, 200);
    for (const base of [f.server.url, f.server.reducedUrl]) {
        assert.equal((await getJson(base, "api/settings")).allowTranscripts, true, base);
    }
    assert.notEqual(await transcriptOf(f.server.url), "unavailable");
    const shown = await send(new URL("api/sessions/readable/transcript", f.server.url), {
        method: "POST", headers: { ...json, "X-Tracker-CSRF": f.csrf }, body: JSON.stringify({ show: true }),
    });
    assert.equal(shown.status, 200, "Show while allowed");
    assert.equal(await transcriptOf(f.server.url), "shown");
    assert.equal((await send(new URL("api/sessions/readable/transcript?after=0", f.server.url))).status, 200);

    const off = await setAllow(f, false);
    assert.equal(off.status, 200);
    assert.equal((await getJson(f.server.url, "api/settings")).allowTranscripts, false);
    assert.equal(await transcriptOf(f.server.url), "unavailable");
    assert.equal((await send(new URL("api/sessions/readable/transcript?after=0", f.server.url))).status, 403);
});

test("AC-2: turning transcripts off clears the shown set", async (t) => {
    const f = await fixture(t);
    assert.equal((await setAllow(f, true)).status, 200);
    const shown = await send(new URL("api/sessions/readable/transcript", f.server.url), {
        method: "POST", headers: { ...json, "X-Tracker-CSRF": f.csrf }, body: JSON.stringify({ show: true }),
    });
    assert.equal(shown.status, 200);
    assert.equal(await transcriptOf(f.server.url), "shown");
    assert.equal((await setAllow(f, false)).status, 200);
    assert.equal((await setAllow(f, true)).status, 200);
    assert.equal(await transcriptOf(f.server.url), "hidden", "a session shown before Off must not stay shown");
});

test("AC-3: the reduced token cannot change settings", async (t) => {
    const f = await fixture(t);
    const reply = await send(new URL("api/settings", f.server.reducedUrl), {
        method: "POST", headers: { ...json, "X-Tracker-CSRF": f.csrf, "X-Tracker-Open": "1" },
        body: JSON.stringify({ allowTranscripts: true }),
    });
    assert.equal(reply.status, 403);
    assert.equal((await getJson(f.server.url, "api/settings")).allowTranscripts, false);
    // The route exists: the full token may change it.
    assert.equal((await setAllow(f, true)).status, 200);
});

test("AC-3: reduced POST api/open-full opens the full URL without returning it", async (t) => {
    const { server, opened } = await fixture(t);
    const reply = await send(new URL("api/open-full", server.reducedUrl), {
        method: "POST", headers: { ...json, "X-Tracker-Open": "1" }, body: "{}",
    });
    assert.equal(reply.status, 200);
    assert.deepEqual(opened, [server.url], "openBrowser receives the server's full URL exactly once");
    assert.equal(JSON.parse(reply.body).opened, true);
    assert.ok(!reply.body.includes(tokenOf(server.url)), "the response must not carry the full token");
    assert.ok(!reply.body.includes(server.url), "the response must not carry the full URL");
});

test("AC-3: api/open-full needs the X-Tracker-Open header and a JSON content type", async (t) => {
    const { server, opened } = await fixture(t);
    const target = new URL("api/open-full", server.reducedUrl);
    const refused = [
        ["no X-Tracker-Open header", json],
        ["a wrong X-Tracker-Open value", { ...json, "X-Tracker-Open": "0" }],
        ["a text/plain content type", { "Content-Type": "text/plain", "X-Tracker-Open": "1" }],
    ];
    for (const [label, headers] of refused) {
        const reply = await send(target, { method: "POST", headers, body: "{}" });
        assert.equal(reply.status, 403, label);
    }
    assert.deepEqual(opened, [], "no refused request may open the browser");
    const ok = await send(target, { method: "POST", headers: { ...json, "X-Tracker-Open": "1" }, body: "{}" });
    assert.equal(ok.status, 200, "the same route with the header is accepted");
    assert.equal(opened.length, 1);
});

test("AC-3: the X-Tracker-Open header does not unlock other reduced POSTs", async (t) => {
    const f = await fixture(t);
    // Positive control: open-full exists and accepts the header.
    const ok = await send(new URL("api/open-full", f.server.reducedUrl), {
        method: "POST", headers: { ...json, "X-Tracker-Open": "1" }, body: "{}",
    });
    assert.equal(ok.status, 200);
    for (const route of ["api/sessions/readable/transcript", "api/session-requests", "api/session-requests/r1/stop",
        "api/session-requests/r1/remove-worktree", "api/settings"]) {
        const reply = await send(new URL(route, f.server.reducedUrl), {
            method: "POST", headers: { ...json, "X-Tracker-Open": "1", "X-Tracker-CSRF": f.csrf }, body: "{}",
        });
        assert.equal(reply.status, 403, `reduced POST ${route}`);
    }
});
