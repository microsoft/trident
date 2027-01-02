// Reference tests for job t5b (attempt 2): the two registry hooks. A provider's `nextPollAt`
// schedules that source's next poll with a timeout (AC-5), and `getSessionDetail` delegates to a
// get-capable source of a cloud row only (AC-6, AC-7).
import assert from "node:assert/strict";
import { test } from "node:test";

import { PROVIDER_CONTRACT } from "../providers/contract.mjs";
import { createRegistry } from "./registry.mjs";

const SLUG = "example/tracker";
const NOW = Date.parse("2026-12-31T12:00:00.000Z");
const INTERVAL = 60_000;
const LIMITED = "rate limited by GitHub (limit shared across your account)";

/**
 * A fake provider. `listSessions` answers `results[i]` on its i-th call (the last one repeats);
 * `getSession` is present exactly when `get` is true, and records its calls.
 * @param {{id: string, get?: boolean, results: object[], detail?: object}} options
 * @returns {object} the provider, with `lists` and `details` call records
 */
function fakeProvider({ id, get = false, results, detail }) {
    const provider = {
        id, label: id, contract: PROVIDER_CONTRACT, start() {}, stop() {},
        capabilities: {
            list: true, get, agentMetadata: false, liveness: false, scopeAuthority: true,
            readEvents: false, createSession: false,
        },
        lists: 0,
        details: [],
        async listSessions() {
            const result = results[Math.min(provider.lists, results.length - 1)];
            provider.lists += 1;
            return result;
        },
    };
    if (get) {
        provider.getSession = async (ref) => {
            provider.details.push(ref);
            return detail;
        };
    }
    return provider;
}

const cloudRecord = {
    sessionId: null, repository: { slug: SLUG }, origin: "copilot-cloud", title: "Task A", state: "open",
    createdAt: "2026-12-31T10:00:00Z", lastActivityAt: "2026-12-31T11:00:00Z",
    cloud: { taskId: "task-a", state: "in_progress", htmlUrl: "https://github.com/example/tracker/tasks/task-a" },
};
const localRecord = { sessionId: "local-1", repository: { slug: SLUG }, origin: "copilot-cli", state: "open" };
const ok = (sessions, extra = {}) => ({ complete: true, sessions, condition: { status: "ok" }, ...extra });

/** Let the registry's promise chains settle after a mocked timer fired. */
async function settle() {
    for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve));
}

test("AC-5: a provider nextPollAt schedules the next poll with a timeout", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
    const timed = fakeProvider({ id: "timed", results: [ok([cloudRecord], { nextPollAt: NOW + 5_000 })] });
    const fixed = fakeProvider({ id: "fixed", results: [ok([localRecord])] });
    const registry = createRegistry({
        repo: { slug: SLUG }, now: () => NOW,
        providers: [{ provider: timed, intervalMs: INTERVAL }, { provider: fixed, intervalMs: INTERVAL }],
    });
    await registry.start();
    assert.equal(timed.lists, 1);
    assert.equal(fixed.lists, 1);

    t.mock.timers.tick(4_999);
    await settle();
    assert.equal(timed.lists, 1, "polled before nextPollAt");
    t.mock.timers.tick(1);
    await settle();
    assert.equal(timed.lists, 2, "nextPollAt did not schedule the next poll");
    assert.equal(fixed.lists, 1, "a source without nextPollAt polled before its interval");

    t.mock.timers.tick(INTERVAL - 5_000);
    await settle();
    assert.equal(fixed.lists, 2, "a source without nextPollAt lost its interval");

    await registry.stop();
    const counts = [timed.lists, fixed.lists];
    t.mock.timers.tick(10 * INTERVAL);
    await settle();
    assert.deepEqual([timed.lists, fixed.lists], counts, "stop() left a timer running");
});

test("AC-6: getSessionDetail delegates only to a get-capable source of a cloud row", async (t) => {
    const detail = {
        condition: { status: "ok" },
        sessions: [
            { sessionId: "s-1", repository: { slug: SLUG }, title: "SECRET-TITLE", branch: "copilot/first",
                state: "closed", createdAt: "2026-12-31T10:00:00Z", lastActivityAt: "2026-12-31T10:30:00Z",
                prompt: "SENTINEL-PROMPT" },
            { sessionId: "s-foreign", repository: { slug: "someone/else" }, branch: "copilot/foreign",
                state: "open", createdAt: "2026-12-31T10:00:00Z", lastActivityAt: "2026-12-31T10:30:00Z" },
        ],
    };
    const cloud = fakeProvider({ id: "cloud", get: true, results: [ok([cloudRecord])], detail });
    const local = fakeProvider({ id: "local", get: true, results: [ok([localRecord])], detail });
    const registry = createRegistry({ repo: { slug: SLUG }, now: () => NOW, providers: [{ provider: cloud }, { provider: local }] });
    t.after(() => registry.stop());
    await registry.start();

    const row = await registry.getSessionDetail("cloud-task:task-a");
    assert.deepEqual(cloud.details, ["task-a"]);
    assert.equal(row.key, "cloud-task:task-a");
    assert.deepEqual(row.detail, {
        attempts: [{ sessionId: "s-1", branch: "copilot/first", state: "closed",
            createdAt: "2026-12-31T10:00:00Z", lastActivityAt: "2026-12-31T10:30:00Z" }],
        condition: { status: "ok" },
    });

    const localRow = await registry.getSessionDetail("local-1");
    assert.equal(localRow.key, "local-1");
    assert.equal(localRow.detail, undefined);
    assert.deepEqual(local.details, [], "a local row without cloud.taskId was sent to getSession");
    assert.deepEqual(cloud.details, ["task-a"]);
    assert.equal(await registry.getSessionDetail("missing"), null);
});

test("AC-6: getSessionDetail makes no detail call when the row's source does not declare get", async (t) => {
    const cloud = fakeProvider({ id: "cloud", results: [ok([cloudRecord])] });
    const registry = createRegistry({ repo: { slug: SLUG }, now: () => NOW, providers: [{ provider: cloud }] });
    t.after(() => registry.stop());
    await registry.start();
    const row = await registry.getSessionDetail("cloud-task:task-a");
    assert.equal(row.key, "cloud-task:task-a");
    assert.equal(row.detail, undefined);
});

test("AC-7: a stale cloud source still serves detail with its rate-limit condition", async (t) => {
    const limited = { status: LIMITED, hint: "try again after 12:00:21" };
    const cloud = fakeProvider({
        id: "cloud", get: true,
        results: [ok([cloudRecord]), { complete: false, sessions: [], condition: { status: `${LIMITED}, next try 12:00:31` } }],
        detail: { sessions: [], condition: limited },
    });
    const registry = createRegistry({ repo: { slug: SLUG }, now: () => NOW, providers: [{ provider: cloud }] });
    t.after(() => registry.stop());
    await registry.start();
    await registry.refresh();
    assert.equal(registry.snapshot().sources[0].stale, true);

    const row = await registry.getSessionDetail("cloud-task:task-a");
    assert.deepEqual(cloud.details, ["task-a"]);
    assert.deepEqual(row.detail, { attempts: [], condition: limited });
});
