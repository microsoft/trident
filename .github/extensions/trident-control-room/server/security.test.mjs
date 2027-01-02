// Reference tests for the tracker server's loopback security (job t2, AC-1..AC-4, AC-6, AC-7).
import assert from "node:assert/strict";
import { request } from "node:http";
import { test } from "node:test";

import { startServer } from "./http.mjs";

const SENTINEL = "SENTINEL-PROMPT";
const CSRF_META = /<meta name="tracker-csrf" content="([A-Za-z0-9_-]{22})">/;
const POST_ROUTES = [
    "api/sessions/s1/transcript",
    "api/session-requests",
    "api/session-requests/r1/stop",
    "api/session-requests/r1/remove-worktree",
];

/**
 * Sends one HTTP request to a loopback URL and reads the whole response.
 * @param {string|URL} url target URL
 * @param {{method?: string, headers?: object, body?: string}} [options] request options
 * @returns {Promise<{status: number, headers: object, body: string}>} the response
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
    return { status: response.statusCode, headers: response.headers, body: text };
}

/**
 * Starts a server with recording stub handlers, a stub snapshot and a switchable transcript stub.
 * @param {import("node:test").TestContext} t test context used to close the server
 * @returns {Promise<object>} the server, its call log and its transcript switch
 */
async function startStubbed(t) {
    const calls = [];
    const state = { transcriptsOn: true };
    const row = { key: "s1", sessionId: "s1", title: SENTINEL, state: "open", origin: "cli" };
    const record = (name) => (...args) => {
        calls.push({ name, args });
        return { ok: true };
    };
    const server = await startServer({
        snapshot: () => ({ sessions: [{ ...row }], factories: [], sources: [], requests: [], generatedAt: new Date().toISOString() }),
        getSession: (key) => (key === "s1" ? { ...row } : null),
        transcripts: {
            allowed: () => state.transcriptsOn,
            read: (key, { after }) => {
                calls.push({ name: "read", args: [key, after] });
                return { entries: [], next: after };
            },
        },
        handlers: {
            showTranscript: record("showTranscript"),
            createRequest: record("createRequest"),
            stopRequest: record("stopRequest"),
            removeWorktree: record("removeWorktree"),
        },
    });
    t.after(() => server.close());
    return { ...server, calls, state };
}

/**
 * Reads the CSRF value from the full-token index.html.
 * @param {{url: string}} server a started server
 * @returns {Promise<string>} the CSRF value
 */
async function fetchCsrf(server) {
    const index = await send(server.url);
    assert.equal(index.status, 200);
    const match = CSRF_META.exec(index.body);
    assert.ok(match, "the full-token index.html must carry the tracker-csrf meta");
    return match[1];
}

/**
 * Builds the headers of a valid POST: the CSRF header and a JSON content type.
 * @param {string} csrf the server's CSRF value
 * @returns {object} request headers
 */
function validPost(csrf) {
    return { "X-Tracker-CSRF": csrf, "Content-Type": "application/json" };
}

/**
 * Returns the exact CSP the server must send for the origin of the given URL.
 * @param {string} url a server URL
 * @returns {string} the expected Content-Security-Policy value
 */
function expectedCsp(url) {
    return `default-src 'self'; frame-ancestors http://${new URL(url).host}`;
}

// AC-1
for (const address of ["0.0.0.0", "192.168.1.10", "::", "::1", "localhost"]) {
    test(`AC-1: startServer refuses the non-loopback address ${address}`, async () => {
        let started;
        let error;
        try {
            started = await startServer({ address });
        } catch (caught) {
            error = caught;
        }
        if (started) await started.close();
        assert.ok(error instanceof Error, `startServer({address: "${address}"}) must reject`);
    });
}

test("AC-1: startServer binds 127.0.0.1 by default and when asked", async () => {
    for (const options of [{}, { address: "127.0.0.1" }]) {
        const server = await startServer(options);
        try {
            for (const url of [server.url, server.reducedUrl]) {
                const parsed = new URL(url);
                assert.equal(parsed.hostname, "127.0.0.1");
                assert.match(parsed.pathname, /^\/t\/[A-Za-z0-9_-]{22}\/$/);
            }
            assert.notEqual(server.url, server.reducedUrl);
        } finally {
            await server.close();
        }
    }
});

// AC-2
test("AC-2: a wrong Host gets 403 and an unknown token gets 404, on the full and reduced URLs", async (t) => {
    const server = await startStubbed(t);
    for (const base of [server.url, server.reducedUrl]) {
        const target = new URL("api/snapshot", base);
        const wrongName = await send(target, { headers: { Host: "invalid.example" } });
        assert.equal(wrongName.status, 403);
        const wrongPort = target.port === "1" ? "2" : "1";
        const wrongPortReply = await send(target, { headers: { Host: `127.0.0.1:${wrongPort}` } });
        assert.equal(wrongPortReply.status, 403);
        assert.doesNotMatch(wrongName.body + wrongPortReply.body, new RegExp(SENTINEL));
    }
    const tokens = [server.url, server.reducedUrl].map((url) => new URL(url).pathname.split("/")[2]);
    const unknown = ["AAAAAAAAAAAAAAAAAAAAAA", "BBBBBBBBBBBBBBBBBBBBBA", "CCCCCCCCCCCCCCCCCCCCCC"]
        .find((token) => !tokens.includes(token));
    const unknownReply = await send(new URL(`/t/${unknown}/api/snapshot`, server.url));
    assert.equal(unknownReply.status, 404);
    assert.doesNotMatch(unknownReply.body, new RegExp(SENTINEL));
});

// AC-3
for (const route of POST_ROUTES) {
    test(`AC-3: POST ${route} needs the CSRF header and a JSON content type`, async (t) => {
        const server = await startStubbed(t);
        const csrf = await fetchCsrf(server);
        const target = new URL(route, server.url);
        const body = "{}";
        const bad = [
            ["no CSRF header", { "Content-Type": "application/json" }],
            ["a wrong CSRF header", { "X-Tracker-CSRF": "x".repeat(22), "Content-Type": "application/json" }],
            ["a text/plain content type", { "X-Tracker-CSRF": csrf, "Content-Type": "text/plain" }],
            ["no content type", { "X-Tracker-CSRF": csrf }],
        ];
        for (const [label, headers] of bad) {
            const reply = await send(target, { method: "POST", headers, body });
            assert.equal(reply.status, 403, `POST ${route} with ${label}`);
        }
        assert.deepEqual(server.calls, [], "no handler may run for a refused POST");

        const ok = await send(target, { method: "POST", headers: validPost(csrf), body });
        assert.equal(ok.status, 200, `valid POST ${route}`);
        assert.deepEqual(JSON.parse(ok.body), { ok: true });
        assert.equal(server.calls.length, 1, "the stub handler runs once for a valid POST");
    });
}

test("AC-3: valid POSTs reach the matching stub handler with the route's key or id", async (t) => {
    const server = await startStubbed(t);
    const csrf = await fetchCsrf(server);
    for (const route of POST_ROUTES) {
        const reply = await send(new URL(route, server.url), { method: "POST", headers: validPost(csrf), body: "{}" });
        assert.equal(reply.status, 200, route);
    }
    assert.deepEqual(server.calls.map((call) => call.name),
        ["showTranscript", "createRequest", "stopRequest", "removeWorktree"]);
    assert.equal(server.calls[0].args[0], "s1");
    assert.equal(server.calls[2].args[0], "r1");
    assert.equal(server.calls[3].args[0], "r1");
});

test("AC-3: methods other than GET and POST get 405; a route's wrong method gets 405", async (t) => {
    const server = await startStubbed(t);
    const snapshot = new URL("api/snapshot", server.url);
    for (const method of ["PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]) {
        const reply = await send(snapshot, { method, headers: { "Content-Type": "application/json" }, body: method === "HEAD" ? undefined : "{}" });
        assert.equal(reply.status, 405, `${method} api/snapshot`);
    }
    const getPostOnly = await send(new URL("api/session-requests", server.url));
    assert.equal(getPostOnly.status, 405, "GET api/session-requests");
    const csrf = await fetchCsrf(server);
    const postGetOnly = await send(snapshot, { method: "POST", headers: validPost(csrf), body: "{}" });
    assert.equal(postGetOnly.status, 405, "POST api/snapshot");
    assert.deepEqual(server.calls, []);
});

// AC-4
test("AC-4: every response carries the exact CSP and nosniff", async (t) => {
    const server = await startStubbed(t);
    const csp = expectedCsp(server.url);
    const unknownToken = new URL(server.url).pathname.includes("AAAAAAAAAAAAAAAAAAAAAA")
        ? "BBBBBBBBBBBBBBBBBBBBBA" : "AAAAAAAAAAAAAAAAAAAAAA";
    const cases = [
        ["index", 200, server.url, {}],
        ["app.mjs", 200, new URL("app.mjs", server.url), {}],
        ["styles.css", 200, new URL("styles.css", server.url), {}],
        ["api/snapshot", 200, new URL("api/snapshot", server.url), {}],
        ["wrong Host", 403, new URL("api/snapshot", server.url), { headers: { Host: "invalid.example" } }],
        ["unknown token", 404, new URL(`/t/${unknownToken}/api/snapshot`, server.url), {}],
        ["PUT", 405, new URL("api/snapshot", server.url), { method: "PUT", body: "{}" }],
        ["POST without CSRF", 403, new URL("api/session-requests", server.url),
            { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }],
    ];
    for (const [label, status, url, options] of cases) {
        const reply = await send(url, options);
        assert.equal(reply.status, status, label);
        assert.equal(reply.headers["content-security-policy"], csp, `CSP on ${label}`);
        assert.equal(reply.headers["x-content-type-options"], "nosniff", `nosniff on ${label}`);
    }
});

// AC-6
test("AC-6: the reduced token blanks titles in the snapshot and session detail", async (t) => {
    const server = await startStubbed(t);
    const full = JSON.parse((await send(new URL("api/snapshot", server.url))).body);
    assert.equal(full.sessions[0].title, SENTINEL);
    const reducedReply = await send(new URL("api/snapshot", server.reducedUrl));
    assert.equal(reducedReply.status, 200);
    const reduced = JSON.parse(reducedReply.body);
    assert.equal(reduced.sessions.length, 1);
    assert.equal(reduced.sessions[0].title, "");
    assert.equal(reduced.sessions[0].key, "s1");

    const fullDetail = await send(new URL("api/sessions/s1", server.url));
    assert.equal(fullDetail.status, 200);
    assert.equal(JSON.parse(fullDetail.body).title, SENTINEL);
    const reducedDetail = await send(new URL("api/sessions/s1", server.reducedUrl));
    assert.equal(reducedDetail.status, 200);
    assert.equal(JSON.parse(reducedDetail.body).title, "");
    assert.doesNotMatch(reducedReply.body + reducedDetail.body, new RegExp(SENTINEL));
});

test("AC-6: the reduced token gets 403 on transcript reads and every mutation route", async (t) => {
    const server = await startStubbed(t);
    const csrf = await fetchCsrf(server);
    server.state.transcriptsOn = true;
    const read = await send(new URL("api/sessions/s1/transcript?after=0", server.reducedUrl));
    assert.equal(read.status, 403, "reduced transcript GET");
    for (const route of POST_ROUTES) {
        const reply = await send(new URL(route, server.reducedUrl), { method: "POST", headers: validPost(csrf), body: "{}" });
        assert.equal(reply.status, 403, `reduced POST ${route}`);
    }
    assert.deepEqual(server.calls, [], "no stub may run for the reduced token");
});

test("AC-6: the reduced index carries no CSRF value", async (t) => {
    const server = await startStubbed(t);
    const csrf = await fetchCsrf(server);
    const reducedIndex = await send(server.reducedUrl);
    assert.equal(reducedIndex.status, 200);
    assert.doesNotMatch(reducedIndex.body, /tracker-csrf/);
    assert.ok(!reducedIndex.body.includes(csrf));
});

// AC-7
test("AC-7: with the transcript switch off, every transcript read is 403, even after Show", async (t) => {
    const server = await startStubbed(t);
    const csrf = await fetchCsrf(server);
    const transcript = new URL("api/sessions/s1/transcript", server.url);
    server.state.transcriptsOn = true;
    const shown = await send(transcript, { method: "POST", headers: validPost(csrf), body: "{}" });
    assert.equal(shown.status, 200, "Show while allowed");
    const allowed = await send(new URL("api/sessions/s1/transcript?after=0", server.url));
    assert.equal(allowed.status, 200, "GET while allowed");
    const readsBefore = server.calls.filter((call) => call.name === "read").length;
    assert.equal(readsBefore, 1);

    server.state.transcriptsOn = false;
    for (const path of ["api/sessions/s1/transcript?after=0", "api/sessions/s1/transcript"]) {
        const denied = await send(new URL(path, server.url));
        assert.equal(denied.status, 403, `GET ${path} while switched off`);
    }
    assert.equal(server.calls.filter((call) => call.name === "read").length, readsBefore,
        "read must not run while transcripts are switched off");
});
