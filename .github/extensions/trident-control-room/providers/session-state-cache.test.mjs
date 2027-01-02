import assert from "node:assert/strict";
import { appendFile, mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { createSessionStateProvider } from "./session-state.mjs";

const REPO = "example/tracker";
const TIME = "2026-01-01T00:00:00.000Z";

async function workspace(t, { id = "local", workspaceId = id, repo = REPO, marker } = {}) {
    const root = await mkdtemp(join(tmpdir(), "tracker-cache-"));
    t.after(() => rm(root, { recursive: true, force: true }));
    const dir = join(root, id);
    await mkdir(dir);
    await writeFile(join(dir, "workspace.yaml"), `id: ${workspaceId}\nrepository: ${repo}\n`);
    await writeFile(join(dir, "inuse.123.lock"), "");
    const log = join(dir, "events.jsonl");
    await writeFile(log, JSON.stringify({
        type: "user.message", timestamp: TIME, data: { content: marker },
    }) + "\n");
    return { root, log };
}

test("unchanged event logs are not reparsed but liveness and the clock stay current", async (t) => {
    const marker = "FIXTURE-CACHED-EVENT";
    const { root, log } = await workspace(t, { marker });
    let now = Date.parse(TIME);
    let live = true;
    const provider = createSessionStateProvider({ root, now: () => now, isProcessAlive: () => live });
    const parse = t.mock.method(JSON, "parse");
    const parses = () => parse.mock.calls.filter(({ arguments: [text] }) => String(text).includes(marker)).length;
    const list = () => provider.listSessions({ repo: REPO });

    const first = await list();
    assert.equal(first.sessions[0].state, "open");
    assert.ok(!JSON.stringify(first).includes(marker));
    const initial = parses();
    assert.ok(initial > 0, "the spy observes the initial event parse");

    live = false;
    assert.equal((await list()).sessions[0].state, "unknown");
    now += 31 * 60 * 1000;
    assert.equal((await list()).sessions[0].state, "closed");
    assert.equal(parses() - initial, 0, "unchanged log was parsed again");

    const later = new Date(now).toISOString();
    await appendFile(log, JSON.stringify({ type: "user.message", timestamp: later }) + "\n");
    const changed = (await list()).sessions[0];
    assert.equal(changed.lastActivityAt, later);
    assert.equal(changed.state, "unknown");
    assert.ok(parses() > initial, "changed log must be parsed");
});

test("scoped listing does not parse foreign events or inspect their liveness", async (t) => {
    const marker = "FIXTURE-FOREIGN-EVENT";
    const { root } = await workspace(t, { repo: "foreign/tracker", marker });
    const isProcessAlive = t.mock.fn(() => false);
    const provider = createSessionStateProvider({ root, isProcessAlive });
    const parse = t.mock.method(JSON, "parse");
    const parses = () => parse.mock.calls.filter(({ arguments: [text] }) => String(text).includes(marker)).length;
    const listing = await provider.listSessions({ repo: REPO });
    assert.deepEqual({
        sessions: listing.sessions, parses: parses(), livenessChecks: isProcessAlive.mock.callCount(),
    }, { sessions: [], parses: 0, livenessChecks: 0 });

    assert.equal((await provider.listSessions()).sessions[0].sessionId, "local");
    assert.ok(parses() > 0, "the spy observes the event parse on an unscoped list");
});

test("workspace IDs must match the directory used as the session ref", async (t) => {
    const { root } = await workspace(t, { workspaceId: "other-id" });
    const provider = createSessionStateProvider({ root, isProcessAlive: () => false });
    const listing = await provider.listSessions({ repo: REPO });
    assert.deepEqual(listing.sessions.map(({ sessionId }) => sessionId), []);
    assert.equal(await provider.getSession("local"), null);
    assert.equal(await provider.getWorkspaceIdentity("local"), null);
});
