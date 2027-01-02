// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Guards around the server-held Allow transcripts setting: only `api/open-full` may use the
// X-Tracker-Open header in place of the CSRF value, and Show transcript is refused while the
// setting is off.
import assert from "node:assert/strict";
import { request } from "node:http";
import { test } from "node:test";

import { PROVIDER_CONTRACT } from "../providers/contract.mjs";
import { createRegistry } from "../service/registry.mjs";
import { startServer } from "./http.mjs";
import { createSnapshotSource } from "./snapshot.mjs";

const REPO = "example/tracker";
const CSRF_META = /<meta name="tracker-csrf" content="([A-Za-z0-9_-]{22})">/;
const json = { "Content-Type": "application/json" };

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

/**
 * Starts a server over a snapshot source in settings mode (no explicit `transcriptsAllowed`),
 * with one transcript-capable session `readable` and an opener that never opens a browser.
 * @param {import("node:test").TestContext} t test context used to stop everything
 * @returns {Promise<{server: object, csrf: string}>} the server and its CSRF value
 */
async function fixture(t) {
    const provider = {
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
    const registry = createRegistry({ repo: { slug: REPO }, now: () => Date.now(), providers: [{ provider }] });
    t.after(() => registry.stop());
    const source = createSnapshotSource({
        registry, providerCapabilities: new Map([[provider.id, provider.capabilities]]),
    });
    await source.start();
    const server = await startServer({ ...source, openBrowser: async () => ({ opened: false }) });
    t.after(() => server.close());
    const match = CSRF_META.exec((await send(server.url)).body);
    assert.ok(match, "the full-token index.html must carry the tracker-csrf meta");
    return { server, csrf: match[1] };
}

/** The `readable` row's transcript capability in the full-token snapshot. */
async function transcriptOf(server) {
    const reply = await send(new URL("api/snapshot", server.url));
    assert.equal(reply.status, 200);
    return JSON.parse(reply.body).sessions.find((row) => row.key === "readable").capabilities.transcript;
}

/** Sets Allow transcripts through the full token with the CSRF value, and expects success. */
async function setAllow({ server, csrf }, allowTranscripts) {
    const reply = await send(new URL("api/settings", server.url), {
        method: "POST", headers: { ...json, "X-Tracker-CSRF": csrf }, body: JSON.stringify({ allowTranscripts }),
    });
    assert.equal(reply.status, 200);
}

test("full-token mutations with X-Tracker-Open but no CSRF value are refused", async (t) => {
    const f = await fixture(t);
    const header = { ...json, "X-Tracker-Open": "1" };
    const settings = await send(new URL("api/settings", f.server.url), {
        method: "POST", headers: header, body: JSON.stringify({ allowTranscripts: true }),
    });
    assert.equal(settings.status, 403, "POST api/settings");
    const settingsNow = JSON.parse((await send(new URL("api/settings", f.server.url))).body);
    assert.equal(settingsNow.allowTranscripts, false, "the refused POST must not change the setting");

    await setAllow(f, true);
    const show = await send(new URL("api/sessions/readable/transcript", f.server.url), {
        method: "POST", headers: header, body: JSON.stringify({ show: true }),
    });
    assert.equal(show.status, 403, "POST api/sessions/:key/transcript");
    assert.equal(await transcriptOf(f.server), "hidden", "the refused Show must not show the transcript");

    // Positive control: the same full-token POST with the CSRF value is accepted.
    const ok = await send(new URL("api/sessions/readable/transcript", f.server.url), {
        method: "POST", headers: { ...json, "X-Tracker-CSRF": f.csrf }, body: JSON.stringify({ show: true }),
    });
    assert.equal(ok.status, 200);
    assert.equal(await transcriptOf(f.server), "shown");
});

test("Show transcript is refused while Allow transcripts is off", async (t) => {
    const f = await fixture(t);
    const reply = await send(new URL("api/sessions/readable/transcript", f.server.url), {
        method: "POST", headers: { ...json, "X-Tracker-CSRF": f.csrf }, body: JSON.stringify({ show: true }),
    });
    assert.notEqual(JSON.parse(reply.body || "{}").shown, true, "Show while off must not report shown");
    // Turning the setting on later must not reveal a Show that was asked for while it was off.
    await setAllow(f, true);
    assert.equal(await transcriptOf(f.server), "hidden");
});
