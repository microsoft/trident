// Reference tests for job t10 (session creation core): the create service's exported API,
// createCreateService({checkoutDir, repo, provider, runGit, requestsPath, now, newSessionId, sleep, removeDir}).
// Fakes only: git, the provider and the folder delete are recorded in memory; no process runs.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, sep } from "node:path";
import { test } from "node:test";

import { createCreateService } from "./create.mjs";

const START = Date.parse("2026-12-31T12:00:00.000Z");
const BASE = join(tmpdir(), "tracker-t10-fake-root");
const MAIN = join(BASE, "src", "trident");
const APP_FOLDER = join(BASE, "copilot-worktrees", "trident");
const DECOY_FOLDER = join(BASE, "karhu", "data", "tmp");
const SESSION_IDS = [
    "11111111-aaaa-4bbb-8ccc-000000000001",
    "22222222-aaaa-4bbb-8ccc-000000000002",
    "33333333-aaaa-4bbb-8ccc-000000000003",
];

/** Porcelain paths use forward slashes, as git prints them on Windows too. */
const porcelainPath = (path) => path.split(sep).join("/");

/**
 * A fake `git` runner keeping a worktree registry in memory.
 * @param {object} [options]
 * @param {string[]} [options.linked] linked worktree paths listed after the main one
 * @param {{code: number, stderr: string}} [options.addResult] result of `worktree add`
 * @param {{code: number, stderr: string, deregister: boolean}} [options.removeResult] result of `worktree remove`
 * @returns {{runGit: Function, calls: string[][], log: string[], linked: Set<string>, setAdd: Function}}
 */
function fakeGit({ linked = [], addResult = { code: 0, stderr: "" }, removeResult } = {}) {
    const calls = [];
    const log = [];
    const registered = new Set(linked);
    let add = addResult;
    const runGit = async (args) => {
        calls.push(args);
        const [, , command, sub] = args;
        if (command === "worktree" && sub === "list") {
            const blocks = [MAIN, ...registered].map((path, index) =>
                `worktree ${porcelainPath(path)}\nHEAD ${String(index).padStart(40, "0")}\nbranch refs/heads/b${index}\n`);
            return { code: 0, stdout: blocks.join("\n") + "\n", stderr: "" };
        }
        if (command === "worktree" && sub === "add") {
            log.push("git worktree add");
            if (add.code === 0) registered.add(args[6]);
            return { code: add.code, stdout: "", stderr: add.stderr };
        }
        if (command === "worktree" && sub === "remove") {
            const result = removeResult ?? { code: 0, stderr: "", deregister: true };
            if (result.deregister) registered.delete(args.at(-1));
            return { code: result.code, stdout: "", stderr: result.stderr };
        }
        return { code: 1, stdout: "", stderr: `unexpected git call: ${args.join(" ")}` };
    };
    return { runGit, calls, log, linked: registered, setAdd: (value) => { add = value; } };
}

/**
 * A fake cli provider: records launches and keeps the ids it treats as running.
 * @param {string[]} log shared order log
 * @param {{fail?: boolean}} [options] fail: createSession rejects
 */
function fakeProvider(log, { fail = false } = {}) {
    const running = new Set();
    const launches = [];
    const stops = [];
    return {
        launches, stops, running,
        async createSession(args) {
            log.push("launch");
            launches.push(args);
            if (fail) throw new Error("spawn agency.exe ENOENT");
            running.add(args.sessionId);
            return { expectedSessionId: args.sessionId };
        },
        isRunning: (sessionId) => running.has(sessionId),
        stopSession(sessionId) {
            stops.push(sessionId);
            return running.delete(sessionId);
        },
    };
}

async function setup(t, { linked = [join(APP_FOLDER, "wt-a")], git: gitOptions = {}, provider: providerOptions, removeDir } = {}) {
    const dir = await fs.mkdtemp(join(tmpdir(), "tracker-create-"));
    t.after(() => fs.rm(dir, { recursive: true, force: true }));
    const git = fakeGit({ linked, ...gitOptions });
    const provider = fakeProvider(git.log, providerOptions);
    const clock = { now: START, sleeps: [] };
    let next = 0;
    const removeCalls = [];
    const service = createCreateService({
        checkoutDir: MAIN,
        repo: "microsoft/trident",
        provider,
        runGit: git.runGit,
        requestsPath: join(dir, "state", "requests.json"),
        now: () => clock.now,
        newSessionId: () => SESSION_IDS[next++],
        sleep: async (ms) => { clock.sleeps.push(ms); clock.now += ms; },
        removeDir: async (path) => {
            removeCalls.push(path);
            return removeDir ? removeDir(path, removeCalls.length) : undefined;
        },
    });
    await service.start();
    return { service, git, provider, clock, removeCalls, requestsPath: join(dir, "state", "requests.json") };
}

const body = (fields = {}) => ({
    requestId: "req-0000000001", prompt: "Say hello", baseBranch: "main", name: "demo", confirmed: true, ...fields,
});
const adds = (git) => git.calls.filter(([, , command, sub]) => command === "worktree" && sub === "add");

test("AC-1: the same requestId twice returns the same request with one worktree add and one launch", async (t) => {
    const { service, git, provider } = await setup(t);
    const first = await service.create(body());
    const second = await service.create(body());
    assert.ok(first.request, `expected a request, got ${JSON.stringify(first)}`);
    assert.deepEqual(second, first);
    assert.equal(adds(git).length, 1);
    assert.equal(provider.launches.length, 1);

    const [a, b] = await Promise.all([
        service.create(body({ requestId: "req-0000000002" })),
        service.create(body({ requestId: "req-0000000002" })),
    ]);
    assert.ok(a.request);
    assert.deepEqual(b, a);
    assert.notEqual(a.request.id, first.request.id);
    assert.equal(adds(git).length, 2);
    assert.equal(provider.launches.length, 2);
});

test("AC-1: a body without confirmed: true is invalid and runs nothing", async (t) => {
    const { service, git, provider } = await setup(t);
    for (const confirmed of [undefined, false, "true"]) {
        const outcome = await service.create(body({ confirmed }));
        assert.equal(outcome.error, "invalid", `confirmed=${confirmed}`);
    }
    assert.equal(adds(git).length, 0);
    assert.equal(provider.launches.length, 0);
});

test("AC-1 (amendment A2): a failed worktree add is not cached; the same requestId retried re-attempts", async (t) => {
    const { service, git, provider } = await setup(t, {
        git: { addResult: { code: 128, stderr: "fatal: invalid reference: nope\n" } },
    });
    const failed = await service.create(body({ baseBranch: "nope" }));
    assert.equal(failed.error, "failed");
    assert.equal(failed.message, "fatal: invalid reference: nope");
    assert.equal(provider.launches.length, 0);

    git.setAdd({ code: 0, stderr: "" });
    const retried = await service.create(body({ baseBranch: "nope" }));
    assert.ok(retried.request, `expected a request on retry, got ${JSON.stringify(retried)}`);
    assert.equal(adds(git).length, 2);
    assert.equal(provider.launches.length, 1);
});

test("AC-2 and AC-3: worktree goes in the copilot-worktrees folder, added from the base before the launch", async (t) => {
    // The decoy folder holds more worktrees, so a plain "most common parent" rule would pick it.
    const { service, git, provider } = await setup(t, {
        linked: [join(APP_FOLDER, "wt-a"), join(DECOY_FOLDER, "x1"), join(DECOY_FOLDER, "x2")],
    });
    assert.equal(service.info().sidebar, true);
    assert.equal(service.info().backend, "cli");
    assert.equal(service.info().available, true);

    const { request } = await service.create(body({ baseBranch: "release/2.0", name: "demo" }));
    const worktreePath = join(APP_FOLDER, "demo-11111111");
    assert.equal(request.worktreePath, worktreePath);
    assert.equal(request.branch, "tracker/demo-11111111");
    assert.equal(request.baseBranch, "release/2.0");
    assert.equal(request.expectedSessionId, SESSION_IDS[0]);
    assert.deepEqual(adds(git), [["-C", MAIN, "worktree", "add", "-b", "tracker/demo-11111111", worktreePath, "release/2.0"]]);
    assert.deepEqual(git.log, ["git worktree add", "launch"]);
    assert.deepEqual(provider.launches, [{ sessionId: SESSION_IDS[0], prompt: "Say hello", cwd: worktreePath }]);
});

test("AC-2: with no copilot-worktrees folder the worktree goes beside the main worktree and sidebar is false", async (t) => {
    const { service } = await setup(t, { linked: [join(DECOY_FOLDER, "x1"), join(BASE, "src", "scratch")] });
    assert.equal(service.info().sidebar, false);
    const { request } = await service.create(body({ name: "demo" }));
    assert.equal(request.worktreePath, join(BASE, "src", "trident-worktrees", "demo-11111111"));
});

test("AC-4: status is pending until 10 minutes, then unknown; confirmed by a session-state row; failed launch", async (t) => {
    const { service, clock } = await setup(t);
    const { request } = await service.create(body());
    const id = request.expectedSessionId;
    const statusOf = (rows) => service.list(rows).find((entry) => entry.id === request.id).status;

    clock.now = START + 599_999;
    assert.equal(statusOf([]), "pending");
    // A row from another source only does not confirm.
    assert.equal(statusOf([{ sessionId: id, sources: [{ id: "agency" }] }]), "pending");
    assert.equal(statusOf([{ sessionId: id, sources: [{ id: "agency" }, { id: "session-state" }] }]), "confirmed");
    clock.now = START + 600_000;
    assert.equal(statusOf([]), "unknown");
    assert.equal(statusOf([{ sessionId: id, sources: [{ id: "session-state" }] }]), "confirmed");
    assert.equal(service.list([]).find((entry) => entry.id === request.id).running, true);
});

test("AC-4: a launch that fails is reported as failed", async (t) => {
    const { service } = await setup(t, { provider: { fail: true } });
    const { request } = await service.create(body());
    assert.equal(request.launch, "failed");
    assert.equal(service.list([]).find((entry) => entry.id === request.id).status, "failed");
});

test("AC-5: Stop stops only that request's session; a second Stop is not-running; unknown id is not-found", async (t) => {
    const { service, provider } = await setup(t);
    const one = (await service.create(body({ requestId: "req-0000000001", name: "one" }))).request;
    const two = (await service.create(body({ requestId: "req-0000000002", name: "two" }))).request;

    const stopped = await service.stop(one.id);
    assert.equal(stopped.request?.id, one.id);
    assert.deepEqual(provider.stops, [one.expectedSessionId]);
    assert.equal(provider.running.has(two.expectedSessionId), true);
    assert.equal((await service.stop(one.id)).error, "not-running");
    assert.equal((await service.stop("no-such-request")).error, "not-found");
});

test("AC-5: Remove runs git worktree remove without --force and retries the leftover folder delete", async (t) => {
    const eperm = () => Object.assign(new Error("EPERM: operation not permitted"), { code: "EPERM" });
    const { service, git, removeCalls, clock } = await setup(t, {
        git: { removeResult: { code: 255, stderr: "error: failed to delete 'x': Permission denied\n", deregister: true } },
        removeDir: (_path, attempt) => { if (attempt <= 3) throw eperm(); },
    });
    const { request } = await service.create(body());
    const outcome = await service.removeWorktree(request.id);
    assert.equal(outcome.request?.worktreeRemoved, true, JSON.stringify(outcome));
    const removes = git.calls.filter(([, , command, sub]) => command === "worktree" && sub === "remove");
    assert.deepEqual(removes, [["-C", MAIN, "worktree", "remove", request.worktreePath]]);
    assert.ok(git.calls.every((args) => !args.includes("--force")));
    assert.equal(removeCalls.length, 4);
    assert.ok(removeCalls.every((path) => path === request.worktreePath));
    assert.ok(clock.now - START < 60_000);
    assert.equal(service.list([]).find((entry) => entry.id === request.id).worktreeRemoved, true);
    assert.equal((await service.removeWorktree("no-such-request")).error, "not-found");
});

test("AC-5: Remove fails with git's stderr when the worktree is still registered, without deleting", async (t) => {
    const stderr = "fatal: '/x' contains modified or untracked files, use --force to delete it";
    const { service, removeCalls } = await setup(t, {
        git: { removeResult: { code: 128, stderr: `${stderr}\n`, deregister: false } },
    });
    const { request } = await service.create(body());
    const outcome = await service.removeWorktree(request.id);
    assert.equal(outcome.error, "git");
    assert.match(outcome.message, /contains modified or untracked files/);
    assert.equal(removeCalls.length, 0);
});

test("AC-5: Remove gives up after about 60 s of a locked folder with git's stderr", async (t) => {
    const { service, removeCalls, clock } = await setup(t, {
        git: { removeResult: { code: 255, stderr: "error: failed to delete 'x': Permission denied\n", deregister: true } },
        removeDir: () => { throw Object.assign(new Error("EBUSY: resource busy"), { code: "EBUSY" }); },
    });
    const { request } = await service.create(body());
    const started = clock.now;
    const outcome = await service.removeWorktree(request.id);
    assert.equal(outcome.error, "git");
    assert.match(outcome.message, /Permission denied/);
    assert.ok(removeCalls.length >= 2, `retried ${removeCalls.length} times`);
    const waited = clock.now - started;
    assert.ok(waited >= 55_000 && waited <= 70_000, `waited ${waited} ms`);
    assert.equal(service.list([]).find((entry) => entry.id === request.id).worktreeRemoved, false);
});
