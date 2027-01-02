// Transport retries and the first read of the Copilot cloud provider (job t5, task 2): a gh call
// that prints no HTTP status line is retried, and a failed first read has nothing to clear.
import assert from "node:assert/strict";
import { test } from "node:test";

import { createCopilotCloudProvider } from "./copilot-cloud.mjs";

const SLUG = "example/tracker";
const NOW = Date.parse("2026-12-31T12:00:00.000Z");
const AUTH = JSON.stringify({ hosts: { "github.com": [{ state: "success", active: true, login: "someone" }] } });
const LIST = `/agents/repos/${SLUG}/tasks?per_page=100`;
const DETAIL = `/agents/repos/${SLUG}/tasks/task-a`;

/** Format a `gh api -i` response. */
const http = (status, body) => ({
    exitCode: status < 400 ? 0 : 1,
    stdout: `HTTP/2.0 ${status} X\r\nContent-Type: application/json\r\n\r\n${JSON.stringify(body)}`,
});

const TASK = {
    id: "task-a", name: "Task A", state: "in_progress", html_url: "https://github.com/x",
    created_at: "2026-12-31T11:00:00Z", updated_at: "2026-12-31T11:50:00Z", repository: { id: 42 },
};

/**
 * A fake gh runner; `overrides[path]` is a list of results returned (and consumed) before the default.
 * @returns {{run: Function, calls: string[]}}
 */
function fakeGh(overrides = {}) {
    const calls = [];
    const run = async (file, args) => {
        const path = args[0] === "auth" ? "auth" : args[2];
        calls.push(path);
        if (overrides[path]?.length) return overrides[path].shift();
        if (path === "auth") return { exitCode: 0, stdout: AUTH };
        if (path === `/repos/${SLUG}`) return http(200, { id: 42 });
        if (path === LIST) return http(200, { tasks: [TASK] });
        if (path === DETAIL) return http(200, { ...TASK, sessions: [{ id: "s-1", name: "S", state: "in_progress",
            created_at: TASK.created_at, updated_at: TASK.updated_at }] });
        return http(404, {});
    };
    return { run, calls };
}

test("a detail call that fails once with exit 1 and empty stdout is retried and getSession returns the attempts", async (t) => {
    const gh = fakeGh({ [DETAIL]: [{ exitCode: 1, stdout: "" }] });
    const provider = createCopilotCloudProvider({ repo: SLUG, run: gh.run, now: () => NOW });
    t.after(() => provider.stop());
    const listing = await provider.listSessions();
    assert.equal(listing.complete, true);
    assert.equal(gh.calls.filter((path) => path === DETAIL).length, 0, "polling read a task detail");
    const detail = await provider.getSession("task-a");
    assert.deepEqual(detail.sessions.map(({ sessionId }) => sessionId), ["s-1"]);
    assert.equal(gh.calls.filter((path) => path === DETAIL).length, 2);
});

test("a call that keeps failing without a status line is tried three times, then the read is stale", async (t) => {
    const empty = { exitCode: 1, stdout: "" };
    const gh = fakeGh({ [LIST]: [empty, empty, empty] });
    const provider = createCopilotCloudProvider({ repo: SLUG, run: gh.run, now: () => NOW });
    t.after(() => provider.stop());
    const listing = await provider.listSessions();
    assert.equal(listing.complete, false);
    assert.equal(gh.calls.filter((path) => path === LIST).length, 3);
});

test("an HTTP error response is not retried", async (t) => {
    const gh = fakeGh({ [LIST]: [http(503, { message: "Service Unavailable" })] });
    const provider = createCopilotCloudProvider({ repo: SLUG, run: gh.run, now: () => NOW });
    t.after(() => provider.stop());
    await provider.listSessions();
    assert.equal(gh.calls.filter((path) => path === LIST).length, 1);
});

test("getSession on a 404 returns no attempts and an unavailable condition", async (t) => {
    // task-gone's detail path is not served by the fake, so it answers 404.
    const gh = fakeGh();
    const provider = createCopilotCloudProvider({ repo: SLUG, run: gh.run, now: () => NOW });
    t.after(() => provider.stop());
    await provider.listSessions();
    const detail = await provider.getSession("task-gone");
    assert.ok(gh.calls.includes(`/agents/repos/${SLUG}/tasks/task-gone`), "the gone task's detail was read");
    assert.deepEqual(detail.sessions, []);
    assert.match(detail.condition.status, /^unavailable/);
});

test("a first read that fails with 503 returns complete: false", async (t) => {
    const gh = fakeGh({ [LIST]: [http(503, { message: "Service Unavailable" })] });
    const provider = createCopilotCloudProvider({ repo: SLUG, run: gh.run, now: () => NOW });
    t.after(() => provider.stop());
    const listing = await provider.listSessions();
    assert.equal(listing.complete, false);
    assert.deepEqual(listing.sessions, []);
});
