// Reference tests for the Copilot cloud provider (job t5, AC-1..AC-6). The provider is driven by a
// fake `gh` runner that answers in `gh api -i` format, so no test reaches the network.
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { PROVIDER_CONTRACT, assertProvider } from "./contract.mjs";
import { createRegistry } from "../service/registry.mjs";

const SLUG = "example/tracker";
const REPO_ID = 42;
const NOW = Date.parse("2026-12-31T12:00:00.000Z");
const ago = (ms) => new Date(NOW - ms).toISOString();
const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const GH = process.platform === "win32" ? "gh.exe" : "gh";
const SENTINELS = {
    prompt: "SENTINEL-PROMPT-7f3a",
    usage: "SENTINEL-USAGE-7f3a",
    user: "SENTINEL-USER-7f3a",
    owner: "SENTINEL-OWNER-7f3a",
    login: "SENTINEL-LOGIN-7f3a",
};

const AUTH_ARGS = ["auth", "status", "--active", "--hostname", "github.com", "--json", "hosts"];
const REPO_ARGS = ["api", "-i", `/repos/${SLUG}`];
const LIST_ARGS = ["api", "-i", `/agents/repos/${SLUG}/tasks?per_page=100`];
const PAGE_2 = `/agents/repos/${SLUG}/tasks?per_page=100&page=2`;
const PAGE_3 = `/agents/repos/${SLUG}/tasks?per_page=100&page=3`;
const detailArgs = (id) => ["api", "-i", `/agents/repos/${SLUG}/tasks/${id}`];

/** Fields the provider must never pass on, nested at task and session level. */
const personal = () => ({
    prompt: SENTINELS.prompt,
    usage: { premium_requests: 3, note: SENTINELS.usage },
    user: { login: SENTINELS.user, id: 9001 },
    owner: { login: SENTINELS.owner, id: 9002 },
});

/** A task as the list endpoint returns it. */
const task = (id, repoId, state, updatedAt) => ({
    id, name: `Task ${id}`, state, html_url: `https://github.com/${SLUG}/tasks/${id}`,
    created_at: ago(5 * 24 * HOUR), updated_at: updatedAt, repository: { id: repoId }, ...personal(),
});

/** A session inside a task detail. */
const session = (id, createdAt) => ({
    id, name: `Session ${id}`, state: "in_progress", head_ref: `copilot/${id}`,
    created_at: createdAt, updated_at: createdAt, ...personal(),
});

// Page 1: a kept open task and a foreign task; page 2: a kept task closed 1 h ago;
// page 3: a task closed 3 days ago (outside the 24 h window).
const TASK_A = task("task-a", REPO_ID, "in_progress", ago(10 * MINUTE));
const TASK_X = task("task-x", 99, "in_progress", ago(10 * MINUTE));
const TASK_B = task("task-b", REPO_ID, "completed", ago(HOUR));
const TASK_C = task("task-c", REPO_ID, "completed", ago(3 * 24 * HOUR));
const DETAILS = {
    "task-a": { ...TASK_A, sessions: [session("s-a2", ago(20 * MINUTE)), session("s-a1", ago(2 * HOUR))] },
    "task-b": { ...TASK_B, sessions: [session("s-b1", ago(3 * HOUR))] },
    "task-c": { ...TASK_C, sessions: [session("s-c1", ago(4 * 24 * HOUR))] },
    "task-x": { ...TASK_X, sessions: [session("s-x1", ago(HOUR))] },
};
// Tasks become one provisional row each, built from list fields (t5b: no detail during polling).
const EXPECTED_KEYS = ["cloud-task:task-a", "cloud-task:task-b"];

/**
 * Format an HTTP response the way `gh api -i` prints it: status line, headers, blank line, body.
 * @param {number} status HTTP status code
 * @param {object} body JSON body
 * @param {Record<string, string>} headers extra headers (for example Link, X-Ratelimit-Remaining)
 * @returns {{exitCode: number, stdout: string}} the runner result
 */
function httpResult(status, body, headers = {}) {
    const all = {
        "Content-Type": "application/json; charset=utf-8",
        "X-Ratelimit-Limit": "60", "X-Ratelimit-Remaining": "59", "X-Ratelimit-Resource": "mission_control",
        ...headers,
    };
    const lines = [`HTTP/2.0 ${status} ${status < 400 ? "OK" : "Error"}`,
        ...Object.entries(all).map(([name, value]) => `${name}: ${value}`)];
    return { exitCode: status < 400 ? 0 : 1, stdout: `${lines.join("\r\n")}\r\n\r\n${JSON.stringify(body)}` };
}

const nextLink = (path) => ({ Link: `<https://api.github.com${path}>; rel="next"` });

/**
 * Build a fake `gh` runner that records every call and answers from a mutable scenario.
 * `scenario.login` is the active account (null = signed out); `scenario.list` overrides page 1.
 * @returns {{run: Function, calls: {file: string, args: string[], options: object}[], scenario: object}}
 */
function fakeGh() {
    const calls = [];
    const scenario = { login: SENTINELS.login, list: null, auth: null };
    const run = async (file, args, options) => {
        calls.push({ file, args: [...args], options });
        const key = JSON.stringify(args);
        if (key === JSON.stringify(AUTH_ARGS)) {
            if (scenario.auth) return scenario.auth;
            const hosts = scenario.login === null ? { "github.com": [] } : {
                "github.com": [{ state: "success", active: true, host: "github.com", login: scenario.login }],
            };
            return { exitCode: 0, stdout: JSON.stringify({ hosts }) };
        }
        if (key === JSON.stringify(REPO_ARGS)) {
            return httpResult(200, { id: REPO_ID, full_name: SLUG, owner: { login: SENTINELS.owner } });
        }
        if (key === JSON.stringify(LIST_ARGS)) {
            return scenario.list ?? httpResult(200, { tasks: [TASK_A, TASK_X] }, nextLink(PAGE_2));
        }
        if (key === JSON.stringify(["api", "-i", PAGE_2])) {
            return httpResult(200, { tasks: [TASK_B] }, nextLink(PAGE_3));
        }
        if (key === JSON.stringify(["api", "-i", PAGE_3])) {
            return httpResult(200, { tasks: [TASK_C] });
        }
        for (const [id, detail] of Object.entries(DETAILS)) {
            if (key === JSON.stringify(detailArgs(id))) return httpResult(200, detail);
        }
        return httpResult(404, { message: "Not Found" });
    };
    return { run, calls, scenario };
}

/** Load the provider module under test; a missing module fails each test separately. */
async function cloudModule() {
    return import("./copilot-cloud.mjs");
}

/** Create a started cloud provider over a fake runner, stopped after the test. */
async function cloudProvider(t, gh = fakeGh()) {
    const { createCopilotCloudProvider } = await cloudModule();
    const provider = assertProvider(createCopilotCloudProvider({ repo: SLUG, run: gh.run, now: () => NOW }));
    t.after(() => provider.stop());
    await provider.start({ repo: SLUG });
    return { provider, gh };
}

/** A local scope-authority provider with one session of the same repository. */
function localProvider() {
    return {
        id: "local-fake", label: "Local fake", contract: PROVIDER_CONTRACT, start() {}, stop() {},
        capabilities: {
            list: true, get: false, agentMetadata: false, liveness: false, scopeAuthority: true,
            readEvents: false, createSession: false,
        },
        listSessions: async () => ({
            complete: true, condition: { unreadable: 0 },
            sessions: [{ sessionId: "local-1", repository: { slug: SLUG }, origin: "copilot-cli", state: "open" }],
        }),
    };
}

/** A registry over the given cloud provider (and optional others), stopped after the test. */
function registryFor(t, providers) {
    const registry = createRegistry({ repo: { slug: SLUG }, now: () => NOW, providers });
    t.after(() => registry.stop());
    return registry;
}

const cloudSource = (registry) => registry.snapshot().sources.find(({ id }) => id === "copilot-cloud");
const cloudKeys = (registry) => registry.snapshot().sessions.map(({ key }) => key)
    .filter((key) => key !== "local-1").sort();

test("AC-1: the list follows rel=next across three pages and keeps only this repository's tasks", async (t) => {
    const { provider, gh } = await cloudProvider(t);
    assert.equal(provider.id, "copilot-cloud");
    const listing = await provider.listSessions({ repo: SLUG });
    assert.equal(listing.complete, true);
    const pages = gh.calls.map(({ args }) => args[2])
        .filter((path) => path?.startsWith(`/agents/repos/${SLUG}/tasks?`));
    assert.deepEqual(pages, [LIST_ARGS[2], PAGE_2, PAGE_3]);
    assert.deepEqual(listing.sessions.map(({ cloud }) => cloud.taskId).sort(), ["task-a", "task-b"]);
    for (const record of listing.sessions) {
        assert.equal(record.sessionId, null);
        assert.equal(record.origin, "copilot-cloud");
        assert.equal(record.repository.id, REPO_ID);
        const listed = { "task-a": TASK_A, "task-b": TASK_B }[record.cloud.taskId];
        assert.equal(record.title, listed.name);
        assert.equal(record.cloud.htmlUrl, listed.html_url);
        assert.equal(record.createdAt, listed.created_at);
        assert.equal(record.lastActivityAt, listed.updated_at);
    }
    assert.ok(!gh.calls.some(({ args }) => /\/tasks\/[^?]/.test(args[2] ?? "")), "polling read a task detail");
});

test("AC-2: prompt, usage, user, owner and the account login never reach provider or registry output", async (t) => {
    const { provider } = await cloudProvider(t);
    const listing = await provider.listSessions({ repo: SLUG });
    assert.equal(listing.sessions.length, EXPECTED_KEYS.length);
    const registry = registryFor(t, [{ provider }]);
    await registry.start();
    assert.deepEqual(cloudKeys(registry), EXPECTED_KEYS);
    for (const [label, text] of [["listing", JSON.stringify(listing)], ["snapshot", JSON.stringify(registry.snapshot())]]) {
        for (const sentinel of Object.values(SENTINELS)) {
            assert.ok(!text.includes(sentinel), `${label} contains ${sentinel}`);
        }
        for (const field of ["prompt", "usage", "user", "owner"]) {
            assert.ok(!text.includes(`"${field}"`), `${label} contains the field ${field}`);
        }
    }
});

test("AC-3: an account change clears cloud rows even when the next read fails with a 5xx", async (t) => {
    const { provider, gh } = await cloudProvider(t);
    const registry = registryFor(t, [{ provider }]);
    await registry.start();
    assert.deepEqual(cloudKeys(registry), EXPECTED_KEYS);
    gh.scenario.login = "another-account";
    gh.scenario.list = httpResult(502, { message: "Bad Gateway" });
    await registry.refresh();
    assert.deepEqual(cloudKeys(registry), [], "the old account's rows survived the account change");
    assert.equal(cloudSource(registry).stale, false);
});

test("AC-3: a signed-out account clears the rows and shows \"not signed in\" on Sources", async (t) => {
    const signedOut = {
        // No host entry at all, exit 0.
        "empty host list": (gh) => { gh.scenario.login = null; },
        // Observed real gh shape: exit 1, an active entry with an empty login.
        "exit 1, active entry with empty login": (gh) => {
            gh.scenario.auth = { exitCode: 1, stdout: JSON.stringify({ hosts: { "github.com": [{
                state: "success", active: true, host: "github.com", login: "", tokenSource: "keyring",
            }] } }) };
        },
    };
    for (const [name, signOut] of Object.entries(signedOut)) {
        await t.test(name, async (t) => {
            const { provider, gh } = await cloudProvider(t);
            const registry = registryFor(t, [{ provider }]);
            await registry.start();
            assert.deepEqual(cloudKeys(registry), EXPECTED_KEYS);
            signOut(gh);
            await registry.refresh();
            assert.deepEqual(cloudKeys(registry), []);
            const source = cloudSource(registry);
            assert.equal(source.stale, false);
            assert.equal(source.condition?.status, "not signed in");
        });
    }
});

test("AC-4: a rate-limited or 5xx read keeps the stale rows", async (t) => {
    const cases = {
        429: httpResult(429, { message: "Too Many Requests" }, { "Retry-After": "30" }),
        "403 rate limited": httpResult(403, { message: "rate limit exceeded" }, { "X-Ratelimit-Remaining": "0" }),
        503: httpResult(503, { message: "Service Unavailable" }),
    };
    for (const [name, response] of Object.entries(cases)) {
        await t.test(String(name), async (t) => {
            const { provider, gh } = await cloudProvider(t);
            const registry = registryFor(t, [{ provider }]);
            await registry.start();
            assert.deepEqual(cloudKeys(registry), EXPECTED_KEYS);
            gh.scenario.list = response;
            const listing = await provider.listSessions({ repo: SLUG });
            assert.equal(listing.complete, false);
            await registry.refresh();
            assert.equal(cloudSource(registry).stale, true);
            assert.deepEqual(cloudKeys(registry), EXPECTED_KEYS);
        });
    }
});

test("AC-4: 401, 403 and 404 clear the rows with a fix hint", async (t) => {
    for (const status of [401, 403, 404]) {
        await t.test(String(status), async (t) => {
            const { provider, gh } = await cloudProvider(t);
            const registry = registryFor(t, [{ provider }]);
            await registry.start();
            assert.deepEqual(cloudKeys(registry), EXPECTED_KEYS);
            gh.scenario.list = httpResult(status, { message: "denied" });
            await registry.refresh();
            const source = cloudSource(registry);
            assert.deepEqual(cloudKeys(registry), []);
            assert.equal(source.stale, false);
            assert.equal(typeof source.condition?.hint, "string");
            assert.ok(source.condition.hint.length > 0, "hint must not be empty");
        });
    }
});

test("AC-5: gh is called with exact argument arrays and the token never appears in arguments or logs", async (t) => {
    const token = "SENTINEL-TOKEN-ghp_7f3a";
    const saved = { GH_TOKEN: process.env.GH_TOKEN, GITHUB_TOKEN: process.env.GITHUB_TOKEN };
    process.env.GH_TOKEN = token;
    process.env.GITHUB_TOKEN = token;
    const captured = [];
    const originals = {};
    for (const method of ["log", "info", "warn", "error", "debug"]) {
        originals[method] = console[method];
        console[method] = (...args) => { captured.push(args.map(String).join(" ")); };
    }
    const stderrWrite = process.stderr.write;
    process.stderr.write = function (chunk, ...rest) {
        captured.push(String(chunk));
        return stderrWrite.call(this, chunk, ...rest);
    };
    t.after(() => {
        Object.assign(console, originals);
        process.stderr.write = stderrWrite;
        for (const [name, value] of Object.entries(saved)) {
            if (value === undefined) delete process.env[name]; else process.env[name] = value;
        }
    });

    const { provider, gh } = await cloudProvider(t);
    const outputs = [await provider.listSessions({ repo: SLUG })];
    assert.deepEqual(gh.calls[0].args, AUTH_ARGS);
    const expected = [AUTH_ARGS, REPO_ARGS, LIST_ARGS, ["api", "-i", PAGE_2], ["api", "-i", PAGE_3]];
    assert.deepEqual(gh.calls.map(({ args }) => JSON.stringify(args)).sort(),
        expected.map((args) => JSON.stringify(args)).sort());
    for (const { file, options } of gh.calls) {
        assert.equal(file, GH);
        assert.ok(options?.signal instanceof AbortSignal, "every call gets an abort signal");
    }

    gh.scenario.list = httpResult(500, { message: "Server Error" });
    outputs.push(await provider.listSessions({ repo: SLUG }));
    gh.scenario.list = httpResult(401, { message: "Bad credentials" });
    outputs.push(await provider.listSessions({ repo: SLUG }));
    for (const { args } of gh.calls) {
        assert.ok(!args.some((arg) => arg.includes(token)), `token in ${JSON.stringify(args)}`);
    }
    assert.ok(!JSON.stringify(outputs).includes(token), "token in provider output");
    assert.ok(!captured.some((line) => line.includes(token)), "token in console or stderr output");
});

test("AC-6: cloud rows appear in the registry snapshot beside local rows", async (t) => {
    const { provider } = await cloudProvider(t);
    const registry = registryFor(t, [{ provider: localProvider() }, { provider }]);
    await registry.start();
    const keys = registry.snapshot().sessions.map(({ key }) => key).sort();
    assert.deepEqual(keys, [...EXPECTED_KEYS, "local-1"].sort());
    assert.deepEqual(registry.snapshot().sources.map(({ id }) => id).sort(), ["copilot-cloud", "local-fake"]);
});

test("AC-6: createTrackerRegistry registers the copilot-cloud source", async (t) => {
    const { createTrackerRegistry } = await import("../service/tracker.mjs");
    const root = mkdtempSync(join(tmpdir(), "tracker-t5-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const gh = fakeGh();
    const registry = createTrackerRegistry(SLUG, { sessionStateRoot: root, runGh: gh.run });
    t.after(() => registry.stop());
    const ids = registry.snapshot().sources.map(({ id }) => id);
    assert.ok(ids.includes("copilot-cloud"), `sources: ${ids.join(", ")}`);
});
