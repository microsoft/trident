// Reference tests for job t10: the create routes through the real HTTP server and the snapshot
// adapter, createSnapshotSource({registry, create}). The registry is the real one with only a
// session-state provider over a temporary fixture directory (amendment A1); git and the
// provider are fakes, so no agency, gh or git process runs.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, sep } from "node:path";
import { test } from "node:test";

import { createSessionStateProvider } from "../providers/session-state.mjs";
import { createRegistry } from "../service/registry.mjs";
import { createCreateService } from "../service/create.mjs";
import { startServer } from "./http.mjs";
import { createSnapshotSource } from "./snapshot.mjs";

const REPO = "microsoft/trident";
const TIME = Date.parse("2026-12-31T12:00:00.000Z");
const SENTINEL = "SENTINEL-PROMPT";
const HERE = "aaaaaaaa-aaaa-4bbb-8ccc-000000000001";
const ELSEWHERE = "bbbbbbbb-aaaa-4bbb-8ccc-000000000002";
const ABSENT = "cccccccc-aaaa-4bbb-8ccc-000000000003";

/** Write one session-state directory as the CLI does: workspace.yaml plus events.jsonl. */
async function writeSession(root, id, repository) {
    const dir = join(root, id);
    await fs.mkdir(dir, { recursive: true });
    await fs.writeFile(join(dir, "workspace.yaml"),
        `id: ${id}\ncwd: /synthetic/work/trident\ngit_root: /synthetic/work/trident\nrepository: ${repository}\nhost_type: github\n`);
    const event = { type: "session.start", data: { sessionId: id, version: 1, producer: "copilot-agent" },
        id: `${id}-e0`, timestamp: "2026-12-31T12:00:01.000Z", parentId: null };
    await fs.writeFile(join(dir, "events.jsonl"), `${JSON.stringify(event)}\n`);
}

async function fixture(t) {
    const dir = await fs.mkdtemp(join(tmpdir(), "tracker-create-http-"));
    t.after(() => fs.rm(dir, { recursive: true, force: true }));
    const sessionRoot = join(dir, "session-state");
    await writeSession(sessionRoot, HERE, REPO);
    await writeSession(sessionRoot, ELSEWHERE, "other/repo");

    const main = join(dir, "src", "trident");
    const linked = new Set([join(dir, "copilot-worktrees", "trident", "wt-a")]);
    const gitCalls = [];
    const runGit = async (args) => {
        gitCalls.push(args);
        if (args[2] === "worktree" && args[3] === "list") {
            const text = [main, ...linked].map((path) => `worktree ${path.split(sep).join("/")}\nHEAD ${"0".repeat(40)}\n`).join("\n");
            return { code: 0, stdout: `${text}\n`, stderr: "" };
        }
        if (args[2] === "worktree" && args[3] === "add") {
            linked.add(args[6]);
            return { code: 0, stdout: "", stderr: "" };
        }
        return { code: 0, stdout: "", stderr: "" };
    };
    const launches = [];
    const provider = {
        async createSession(args) { launches.push(args); return { expectedSessionId: args.sessionId }; },
        isRunning: () => false,
        stopSession: () => false,
    };
    const ids = [HERE, ELSEWHERE, ABSENT];
    const requestsPath = join(dir, "state", "requests.json");
    const create = createCreateService({
        checkoutDir: main, repo: REPO, provider, runGit, requestsPath,
        now: () => TIME, newSessionId: () => ids.shift(), sleep: async () => {}, removeDir: async () => {},
    });
    await create.start();

    const registry = createRegistry({
        repo: { slug: REPO }, now: () => TIME,
        providers: [{ provider: createSessionStateProvider({ root: sessionRoot, now: () => TIME, isProcessAlive: () => false }) }],
    });
    t.after(() => registry.stop());
    const source = createSnapshotSource({ registry, create });
    await source.start();
    const server = await startServer(source);
    t.after(() => server.close());
    const index = await (await fetch(server.url)).text();
    const csrf = /<meta name="tracker-csrf" content="([^"]+)">/.exec(index)?.[1];
    assert.ok(csrf, "the full index grants valid CSRF");

    const post = async (route, json, { validCsrf = true } = {}) => {
        const response = await fetch(new URL(route, server.url), {
            method: "POST",
            headers: { "Content-Type": "application/json", ...(validCsrf ? { "X-Tracker-CSRF": csrf } : {}) },
            body: JSON.stringify(json),
        });
        const text = await response.text();
        return { status: response.status, text, body: text ? JSON.parse(text) : undefined };
    };
    const get = async (route, { reduced = false } = {}) => {
        const response = await fetch(new URL(route, reduced ? server.reducedUrl : server.url));
        const text = await response.text();
        return { status: response.status, text, body: text ? JSON.parse(text) : undefined };
    };
    const adds = () => gitCalls.filter((args) => args[2] === "worktree" && args[3] === "add");
    return { post, get, registry, launches, adds, requestsPath };
}

const body = (fields = {}) => ({
    requestId: "req-0000000001", prompt: "Say hello", baseBranch: "main", name: "demo", confirmed: true, ...fields,
});

test("AC-1: a create POST without the CSRF header is 403 and without confirmed is 400; neither runs git or a launch", async (t) => {
    const { post, adds, launches } = await fixture(t);
    assert.equal((await post("api/session-requests", body(), { validCsrf: false })).status, 403);
    const unconfirmed = await post("api/session-requests", body({ confirmed: undefined }));
    assert.equal(unconfirmed.status, 400);
    assert.equal(unconfirmed.body.error, "invalid");
    assert.equal(adds().length, 0);
    assert.equal(launches.length, 0);

    const created = await post("api/session-requests", body());
    assert.equal(created.status, 200);
    assert.equal(created.body.expectedSessionId, HERE);
    assert.deepEqual(await post("api/session-requests", body()), created);
    assert.equal(adds().length, 1);
    assert.equal(launches.length, 1);
    assert.equal((await post("api/session-requests/no-such-request/stop", {})).status, 404);
    assert.equal((await post(`api/session-requests/${created.body.id}/stop`, {})).status, 409);
});

test("AC-4: a request is confirmed only when session-state has its id with this repository", async (t) => {
    const { post, get, registry } = await fixture(t);
    const here = (await post("api/session-requests", body({ requestId: "req-here-0001", name: "here" }))).body;
    const elsewhere = (await post("api/session-requests", body({ requestId: "req-else-0002", name: "elsewhere" }))).body;
    const absent = (await post("api/session-requests", body({ requestId: "req-abse-0003", name: "absent" }))).body;
    assert.deepEqual([here.expectedSessionId, elsewhere.expectedSessionId, absent.expectedSessionId], [HERE, ELSEWHERE, ABSENT]);
    await registry.refresh();

    const snapshot = await get("api/snapshot");
    assert.equal(snapshot.status, 200);
    const status = Object.fromEntries(snapshot.body.requests.map((request) => [request.id, request.status]));
    assert.deepEqual(status, { [here.id]: "confirmed", [elsewhere.id]: "pending", [absent.id]: "pending" });
    assert.equal(snapshot.body.creation.backend, "cli");
    assert.equal(snapshot.body.creation.sidebar, true);
});

test("AC-6: the prompt never reaches requests.json, the snapshot or the reduced snapshot", async (t) => {
    const { post, get, registry, requestsPath } = await fixture(t);
    const created = await post("api/session-requests", body({ prompt: `Please ${SENTINEL} now` }));
    assert.equal(created.status, 200);
    assert.ok(!created.text.includes(SENTINEL), "create response");
    await registry.refresh();

    const stored = await fs.readFile(requestsPath, "utf8");
    assert.equal(JSON.parse(stored).version, 1);
    assert.ok(stored.includes(created.body.expectedSessionId), "the request was persisted");
    assert.ok(!stored.includes(SENTINEL), "requests.json");

    const full = await get("api/snapshot");
    assert.equal(full.body.requests.length, 1);
    assert.ok(!full.text.includes(SENTINEL), "snapshot");
    const reduced = await get("api/snapshot", { reduced: true });
    assert.equal(reduced.status, 200);
    assert.deepEqual(reduced.body.requests, []);
    assert.equal(reduced.body.creation, null);
    assert.ok(!reduced.text.includes(SENTINEL), "reduced snapshot");
});
