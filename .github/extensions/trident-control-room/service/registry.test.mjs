import assert from "node:assert/strict";
import { test } from "node:test";

import { PROVIDER_CONTRACT } from "../providers/contract.mjs";
import { createRegistry } from "./registry.mjs";

const REPO = { slug: "example/tracker", id: 17 };
const NOW = Date.parse("2026-01-01T00:00:00.000Z");
const record = (sessionId, fields = {}) => ({
    sessionId, repository: { slug: REPO.slug }, origin: "copilot", state: "open", ...fields,
});
const complete = (sessions) => ({ complete: true, sessions, condition: { unreadable: 0 } });

function provider(id, listSessions, options = {}) {
    return {
        id, label: id, contract: PROVIDER_CONTRACT, start() {}, stop() {}, listSessions,
        capabilities: {
            list: true, get: false, agentMetadata: false, readEvents: false, createSession: false,
            scopeAuthority: options.authority ?? true, liveness: options.liveness ?? false,
        },
    };
}

function registryFor(t, providers, options = {}) {
    const registry = createRegistry({ repo: REPO, now: () => NOW, providers, ...options });
    t.after(() => registry.stop());
    return registry;
}

test("one task transitions from a provisional row to two ordered attempts with a merged session", async (t) => {
    const cloud = { taskId: "task-a", state: "in_progress" };
    let taskRows = [record(null, { cloud, state: "never-started" })];
    const registry = registryFor(t, [
        { provider: provider("remote", async () => complete(taskRows)) },
        { provider: provider("local", async () => complete([record("first")])) },
    ]);
    await registry.start();
    assert.ok(registry.getSession("cloud-task:task-a"));

    taskRows = [
        record("second", { cloud, createdAt: "2026-01-01T02:00:00.000Z" }),
        record("first", { cloud, createdAt: "2026-01-01T01:00:00.000Z" }),
    ];
    await registry.refresh();
    const rows = registry.snapshot().sessions;
    assert.deepEqual(rows.map(({ key }) => key).sort(), ["first", "second"]);
    assert.deepEqual([registry.getSession("first").cloud.attempt, registry.getSession("second").cloud.attempt], [1, 2]);
    assert.deepEqual(registry.getSession("first").sources.map(({ id }) => id).sort(), ["local", "remote"]);
    assert.equal(registry.getSession("cloud-task:task-a"), null);
});

test("repository proof admits an exact slug or ID without admitting missing or conflicting identity", async (t) => {
    const list = t.mock.fn(async () => complete([
        record("exact", { repository: { slug: "EXAMPLE/TRACKER" } }),
        record("id-only", { repository: { id: 17 } }),
        record("foreign", { repository: { slug: "elsewhere/other" } }),
        record("fork", { repository: { slug: "fork/tracker" } }),
        record("missing", { repository: null }),
        record("bad-slug", { repository: { slug: "fork/tracker", id: 17 } }),
        record("bad-id", { repository: { slug: REPO.slug, id: 29 } }),
    ]));
    const providers = [
        { provider: provider("scope", list) },
        { provider: provider("no-proof", async () => complete([record("exact", { repository: null })])) },
    ];
    const registry = registryFor(t, providers);
    await registry.start();
    assert.deepEqual(registry.snapshot().sessions.map(({ key }) => key).sort(), ["exact", "id-only"]);
    assert.deepEqual(registry.getSession("exact").sources.map(({ id }) => id), ["scope"]);
    assert.deepEqual(list.mock.calls[0].arguments, [{ repo: "example/tracker" }]);

    const unscopedList = t.mock.fn(list);
    const noRepo = registryFor(t, [{ provider: provider("no-checkout", unscopedList) }], { repo: null });
    await noRepo.start();
    assert.deepEqual(noRepo.snapshot().sessions, []);
    assert.equal(unscopedList.mock.callCount(), 0);
});

test("enrichment refines origin but cannot create rows, replace state, or make stale authority fresh", async (t) => {
    let fail = false;
    const registry = registryFor(t, [
        { provider: provider("authoritative", async () => {
            if (fail) throw new Error("synthetic read error");
            return complete([record("match", { state: "working" }), record("wrong-repo-hint")]);
        }) },
        { provider: provider("hints", async () => complete([
            record("hint-only", { origin: "copilot-app" }),
            record("match", { origin: "copilot-cli", title: "synthetic hint title", state: "closed" }),
            record("wrong-repo-hint", { origin: "copilot-app", repository: { slug: "fork/tracker" } }),
        ]), { authority: false }) },
    ]);
    await registry.start();
    assert.deepEqual(registry.snapshot().sessions.map(({ key }) => key).sort(), ["match", "wrong-repo-hint"]);
    assert.equal(registry.getSession("hint-only"), null);
    const { origin, state, stale, title } = registry.getSession("match");
    assert.deepEqual({ origin, state, stale }, { origin: "copilot-cli", state: "working", stale: false });
    assert.notEqual(title, "synthetic hint title");
    assert.equal(registry.getSession("wrong-repo-hint").origin, "copilot");
    fail = true;
    await registry.refresh();
    assert.equal(registry.getSession("match").stale, true);
});

test("state prefers live local, then fresh cloud, then newest eligible authority", async (t) => {
    let now = NOW;
    let newerLocal = false;
    let failLocal = false;
    // The delayed listing completes after the other provider publishes its fetch time.
    const finishLater = async () => {
        await new Promise((resolve) => setImmediate(resolve));
        now += 1000;
    };
    const registry = registryFor(t, [
        { provider: provider("desktop", async () => {
            if (failLocal) throw new Error("synthetic read error");
            if (newerLocal) await finishLater();
            return complete([
                record("live", { local: { liveness: "process-open" }, state: "needs-input" }),
                record("closed", { local: { liveness: "no-process" }, state: "closed" }),
                record("latest", { state: "open" }),
            ]);
        }, { liveness: true }) },
        { provider: provider("remote", async () => {
            if (!newerLocal) await finishLater();
            return complete([
                record("live", { cloud: { taskId: "task-live", state: "in_progress" } }),
                record("closed", { cloud: { taskId: "task-closed", state: "in_progress" } }),
                record("latest", { state: "needs-input" }),
            ]);
        }) },
    ], { now: () => now });
    await registry.start();
    const live = registry.getSession("live");
    assert.equal(live.state, "needs-input");
    assert.equal(live.cloud.taskId, "task-live");
    assert.equal(registry.getSession("closed").state, "working");
    assert.equal(registry.getSession("latest").state, "needs-input");

    newerLocal = true;
    await registry.refresh();
    const closed = registry.getSession("closed");
    const desktop = closed.sources.find(({ id }) => id === "desktop");
    const remote = closed.sources.find(({ id }) => id === "remote");
    assert.equal(desktop.stale, false);
    assert.equal(remote.stale, false);
    assert.ok(Date.parse(desktop.fetchedAt) > Date.parse(remote.fetchedAt), "fresh cloud was fetched first");
    assert.equal(closed.state, "working", "fresh cloud beats newer non-live local state");

    failLocal = true;
    await registry.refresh();
    assert.equal(registry.getSession("live").state, "working");
});

test("last complete rows survive throw and incomplete refreshes, then recover or clear", async (t) => {
    let now = NOW;
    let phase = "good";
    const registry = registryFor(t, [
        { provider: provider("flaky", async () => {
            if (phase === "throw") throw new Error("SYNTHETIC-PROVIDER-ERROR");
            if (phase === "incomplete") {
                return { complete: false, sessions: [record("partial")], condition: { unreadable: 2 } };
            }
            return complete(phase === "empty" ? [] : [record("solo"), record("mixed")]);
        }) },
        { provider: provider("steady", async () => complete([record("mixed")])) },
    ], { now: () => now });
    await registry.start();
    const status = () => registry.snapshot().sources.find(({ id }) => id === "flaky");
    const fetchedAt = status().fetchedAt;
    for (const failure of ["throw", "incomplete"]) {
        phase = failure;
        now += 1000;
        await registry.refresh();
        const snapshot = registry.snapshot();
        assert.equal(registry.getSession("solo").stale, true);
        assert.equal(snapshot.sessions.find(({ key }) => key === "solo")?.stale, true, failure);
        assert.deepEqual(snapshot.sessions.filter((row) => !row.stale).map(({ key }) => key), ["mixed"]);
        assert.equal(registry.getSession("partial"), null);
        const { complete: ok, stale, fetchedAt: retained } = status();
        assert.deepEqual({ ok, stale, retained }, { ok: false, stale: true, retained: fetchedAt });
        assert.ok(!JSON.stringify(snapshot).includes("SYNTHETIC-PROVIDER-ERROR"));
    }
    phase = "good";
    await registry.refresh();
    assert.equal(registry.getSession("solo").stale, false);
    assert.equal(status().stale, false);
    assert.notEqual(status().fetchedAt, fetchedAt);
    phase = "empty";
    await registry.refresh();
    assert.equal(registry.getSession("solo"), null);
    assert.deepEqual(registry.getSession("mixed").sources.map(({ id }) => id), ["steady"]);
});

test("interval polls coalesce, publish independently, and stop without publishing late results", async (t) => {
    t.mock.timers.enable({ apis: ["setInterval"] });
    const late = Promise.withResolvers();
    t.after(() => late.resolve(complete([])));
    const slowStarted = Promise.withResolvers();
    let polls = 0;
    const slow = provider("slow", async () => {
        if (++polls === 1) return complete([record("initial")]);
        slowStarted.resolve();
        return late.promise;
    });
    const start = t.mock.method(slow, "start");
    const stop = t.mock.method(slow, "stop");
    let fast = [record("fast-initial")];
    const registry = registryFor(t, [
        { provider: slow, intervalMs: 15 },
        { provider: provider("fast", async () => complete(fast)) },
    ]);
    assert.deepEqual(registry.snapshot().sessions, []);
    await registry.start();
    await registry.start();
    assert.equal(start.mock.callCount(), 1);
    assert.equal(polls, 1);
    t.mock.timers.tick(15);
    await slowStarted.promise;
    fast = [record("fast-new")];
    const refresh = registry.refresh();
    t.mock.timers.tick(15);
    // Yield a turn so the fast read can publish while the slow read is still blocked.
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(polls, 2);
    assert.ok(registry.getSession("fast-new"));
    assert.ok(registry.getSession("initial"));

    const stopping = registry.stop();
    late.resolve(complete([record("late")]));
    await Promise.all([stopping, refresh]);
    await registry.stop();
    t.mock.timers.tick(30);
    await registry.refresh();
    assert.equal(stop.mock.callCount(), 1);
    assert.equal(polls, 2);
    assert.equal(registry.getSession("late"), null);
});
