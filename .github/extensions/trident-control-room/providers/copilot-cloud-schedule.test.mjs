// Reference tests for job t5b (attempt 2): list-only Copilot cloud polling, reset-timed reads and
// on-demand task detail (AC-2, AC-3, AC-4, AC-6, AC-7, AC-8). A fake `gh` runner answers in
// `gh api -i` format, so no test reaches the network.
import assert from "node:assert/strict";
import { test } from "node:test";

import { createCopilotCloudProvider } from "./copilot-cloud.mjs";
import { createRegistry } from "../service/registry.mjs";

const SLUG = "example/tracker";
const REPO_ID = 42;
const NOW = Date.parse("2026-12-31T12:00:00.000Z");
const SECOND = 1_000;
const LIST = `/agents/repos/${SLUG}/tasks?per_page=100`;
const page = (n) => `${LIST}&page=${n}`;
const detailPath = (id) => `/agents/repos/${SLUG}/tasks/${id}`;
const AUTH = JSON.stringify({ hosts: { "github.com": [{ state: "success", active: true, login: "SENTINEL-LOGIN-5b" }] } });
const LIMITED = "rate limited by GitHub (limit shared across your account)";
/** Wording the rate-limit messages must never contain (AC-8). */
const FORBIDDEN = ["Copilot CLI", "copilot-cli", "this tracker", "Control Room", "other client", "UTC"];
const SENTINELS = ["SENTINEL-PROMPT-5b", "SENTINEL-USER-5b", "SENTINEL-LOGIN-5b"];

/** Local wall-clock `HH:MM:SS` of an epoch-millisecond time. */
const clock = (ms) => {
    const date = new Date(ms);
    return [date.getHours(), date.getMinutes(), date.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
};

/** `X-RateLimit-Reset` value (epoch seconds) for an epoch-millisecond time. */
const reset = (ms) => ({ "X-Ratelimit-Reset": String(Math.floor(ms / SECOND)) });

/**
 * Format a response the way `gh api -i` prints it.
 * @param {number} status HTTP status
 * @param {object} body JSON body
 * @param {Record<string, string>} headers extra headers
 * @returns {{exitCode: number, stdout: string}} the runner result
 */
function http(status, body, headers = {}) {
    const all = { "Content-Type": "application/json", "X-Ratelimit-Limit": "60", "X-Ratelimit-Remaining": "59", ...headers };
    const lines = [`HTTP/2.0 ${status} X`, ...Object.entries(all).map(([name, value]) => `${name}: ${value}`)];
    return { exitCode: status < 400 ? 0 : 1, stdout: `${lines.join("\r\n")}\r\n\r\n${JSON.stringify(body)}` };
}

const next = (path) => ({ Link: `<https://api.github.com${path}>; rel="next"` });

/** A task as the list endpoint returns it (one personal field to prove it is dropped). */
const task = (id) => ({
    id, name: `Task ${id}`, state: "in_progress", html_url: `https://github.com/${SLUG}/tasks/${id}`,
    created_at: "2026-12-31T10:00:00Z", updated_at: "2026-12-31T11:50:00Z", repository: { id: REPO_ID },
    prompt: "SENTINEL-PROMPT-5b",
});

/**
 * A fake gh runner over a mutable route table. Every call's API path ("auth" for the account
 * check) is recorded in `calls`.
 * @param {Record<string, {exitCode: number, stdout: string}>} routes responses by API path
 * @returns {{run: Function, calls: string[], routes: object}} the runner, its trace and routes
 */
function fakeGh(routes = {}) {
    const calls = [];
    const table = {
        [`/repos/${SLUG}`]: http(200, { id: REPO_ID }),
        [LIST]: http(200, { tasks: [task("task-a")] }),
        ...routes,
    };
    const run = async (file, args) => {
        const path = args[0] === "auth" ? "auth" : args[2];
        calls.push(path);
        if (path === "auth") return { exitCode: 0, stdout: AUTH };
        return table[path] ?? http(404, { message: "Not Found" });
    };
    return { run, calls, routes: table };
}

/** Build a provider over `gh` with a settable clock, stopped after the test. */
function providerFor(t, gh) {
    const clockState = { now: NOW };
    const provider = createCopilotCloudProvider({ repo: SLUG, run: gh.run, now: () => clockState.now });
    t.after(() => provider.stop());
    return { provider, clockState };
}

const listCalls = (gh) => gh.calls.filter((path) => path.startsWith(`${LIST}`));

test("AC-2: at most three list pages per read", async (t) => {
    const gh = fakeGh({
        [LIST]: http(200, { tasks: [task("task-1")] }, next(page(2))),
        [page(2)]: http(200, { tasks: [task("task-2")] }, next(page(3))),
        [page(3)]: http(200, { tasks: [task("task-3")] }, next(page(4))),
        [page(4)]: http(200, { tasks: [task("task-4")] }),
    });
    const { provider } = providerFor(t, gh);
    const listing = await provider.listSessions();
    assert.deepEqual(listCalls(gh), [LIST, page(2), page(3)]);
    assert.equal(listing.complete, true);
    assert.deepEqual(listing.sessions.map(({ cloud }) => cloud.taskId).sort(), ["task-1", "task-2", "task-3"]);
});

test("AC-3: nextPollAt after success is one minute after the read when reset is sooner", async (t) => {
    const gh = fakeGh({ [LIST]: http(200, { tasks: [task("task-a")] }, reset(NOW + 10 * SECOND)) });
    const { provider } = providerFor(t, gh);
    const listing = await provider.listSessions();
    assert.equal(listing.complete, true);
    assert.equal(listing.nextPollAt, NOW + 60 * SECOND);
});

test("AC-3: nextPollAt after success is 1.5 s after a later reset", async (t) => {
    const gh = fakeGh({ [LIST]: http(200, { tasks: [task("task-a")] }, reset(NOW + 90 * SECOND)) });
    const { provider } = providerFor(t, gh);
    const listing = await provider.listSessions();
    assert.equal(listing.complete, true);
    assert.equal(listing.nextPollAt, NOW + 90 * SECOND + 1_500);
});

test("AC-3: nextPollAt without a reset header is one minute after the read", async (t) => {
    const { provider } = providerFor(t, fakeGh());
    const listing = await provider.listSessions();
    assert.equal(listing.complete, true);
    assert.equal(listing.nextPollAt, NOW + 60 * SECOND);
});

test("AC-4: 403 and 429 rate limits keep the rows, show the next-try literal and set nextPollAt = reset + 1.5 s", async (t) => {
    const resetAt = NOW + 30 * SECOND;
    const cases = {
        "403 remaining 0": http(403, { message: "rate limit exceeded" }, { "X-Ratelimit-Remaining": "0", ...reset(resetAt) }),
        429: http(429, { message: "Too Many Requests" }, { "X-Ratelimit-Remaining": "0", ...reset(resetAt) }),
    };
    for (const [name, response] of Object.entries(cases)) {
        await t.test(String(name), async (t) => {
            const gh = fakeGh();
            const { provider } = providerFor(t, gh);
            const registry = createRegistry({ repo: { slug: SLUG }, now: () => NOW, providers: [{ provider }] });
            t.after(() => registry.stop());
            await registry.start();
            const keys = () => registry.snapshot().sessions.map(({ key }) => key);
            assert.deepEqual(keys(), ["cloud-task:task-a"]);

            gh.routes[LIST] = response;
            await registry.refresh();
            const expected = `${LIMITED}, next try ${clock(resetAt + 1_500)}`;
            const source = registry.snapshot().sources.find(({ id }) => id === "copilot-cloud");
            assert.equal(source.condition?.status, expected);
            assert.equal(source.stale, true);
            assert.deepEqual(keys(), ["cloud-task:task-a"], "the rows were not kept");

            const again = await provider.listSessions();
            assert.equal(again.complete, false);
            assert.equal(again.nextPollAt, resetAt + 1_500);
            assert.equal(again.condition?.status, expected);
            for (const word of FORBIDDEN) {
                assert.ok(!JSON.stringify(again.condition).includes(word), `condition mentions ${word}`);
            }
        });
    }
});

test("AC-4: no gh call before nextPollAt after a rate limit; the read resumes after it", async (t) => {
    const resetAt = NOW + 30 * SECOND;
    const gh = fakeGh({ [LIST]: http(429, { message: "Too Many Requests" }, reset(resetAt)) });
    const { provider, clockState } = providerFor(t, gh);
    const limited = await provider.listSessions();
    assert.equal(limited.complete, false);
    assert.equal(limited.nextPollAt, resetAt + 1_500);

    gh.routes[LIST] = http(200, { tasks: [task("task-a")] });
    const before = gh.calls.length;
    clockState.now = resetAt + 1_499;
    const waiting = await provider.listSessions();
    assert.equal(gh.calls.length, before, "a gh call was made before nextPollAt");
    assert.equal(waiting.complete, false);
    assert.equal(waiting.condition?.status, `${LIMITED}, next try ${clock(resetAt + 1_500)}`);

    clockState.now = resetAt + 1_500;
    const resumed = await provider.listSessions();
    assert.ok(listCalls(gh).length >= 2, "the list was not read again at nextPollAt");
    assert.equal(resumed.complete, true);
    assert.deepEqual(resumed.sessions.map(({ cloud }) => cloud.taskId), ["task-a"]);
});

test("AC-6: getSession reads one task detail and returns attempts without personal fields", async (t) => {
    const detail = {
        ...task("task-a"),
        user: { login: "SENTINEL-USER-5b" },
        sessions: [
            { id: "s-2", name: "Second", state: "in_progress", head_ref: "copilot/second",
                created_at: "2026-12-31T11:00:00Z", updated_at: "2026-12-31T11:50:00Z", prompt: "SENTINEL-PROMPT-5b" },
            { id: "s-1", name: "First", state: "completed", head_ref: "copilot/first",
                created_at: "2026-12-31T10:00:00Z", updated_at: "2026-12-31T10:30:00Z" },
        ],
    };
    const gh = fakeGh({ [detailPath("task-a")]: http(200, detail) });
    const { provider } = providerFor(t, gh);
    assert.equal(provider.capabilities.get, true);
    const listing = await provider.listSessions();
    assert.ok(!gh.calls.includes(detailPath("task-a")), "polling read a task detail");
    assert.equal(listing.complete, true);

    const result = await provider.getSession("task-a");
    assert.equal(gh.calls.filter((path) => path === detailPath("task-a")).length, 1);
    assert.equal(result.condition?.status, "ok");
    assert.deepEqual(result.sessions.map(({ sessionId, branch }) => [sessionId, branch]).sort(),
        [["s-1", "copilot/first"], ["s-2", "copilot/second"]]);
    const text = JSON.stringify(result);
    for (const sentinel of SENTINELS) assert.ok(!text.includes(sentinel), `detail contains ${sentinel}`);
});

test("AC-7: a rate-limited detail read returns the condition and no attempts", async (t) => {
    const resetAt = NOW + 20 * SECOND;
    const gh = fakeGh({
        [detailPath("task-a")]: http(429, { message: "Too Many Requests" }, { "X-Ratelimit-Remaining": "0", ...reset(resetAt) }),
    });
    const { provider } = providerFor(t, gh);
    await provider.listSessions();
    const result = await provider.getSession("task-a");
    assert.deepEqual(result.sessions, []);
    assert.equal(result.condition?.status, LIMITED);
    assert.equal(result.condition?.hint, `try again after ${clock(resetAt + 1_500)}`);
    for (const word of FORBIDDEN) {
        assert.ok(!JSON.stringify(result.condition).includes(word), `condition mentions ${word}`);
    }

    // A detail rate limit does not pause polling.
    const before = listCalls(gh).length;
    const listing = await provider.listSessions();
    assert.equal(listCalls(gh).length, before + 1);
    assert.equal(listing.complete, true);
});
