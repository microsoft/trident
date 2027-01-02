// Reference tests for the snapshot source over the T3 session-state provider (job t2, goal G9).
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { createSessionStateProvider } from "../providers/session-state.mjs";
import { createSnapshotSource, parseRepoSlug } from "./snapshot.mjs";

const ROOT = fileURLToPath(new URL("../test/fixtures/session-state/", import.meta.url));
const NOW = Date.parse("2026-12-30T12:00:00.000Z");
const REPO = "microsoft/trident";

/**
 * Creates the T3 provider over the fixture root with a fixed clock, wrapped to count listSessions calls.
 * @returns {{provider: object, counts: {list: number}, inner: object}} the wrapped provider, its call counter and the unwrapped provider
 */
function makeProvider() {
    const inner = createSessionStateProvider({ root: ROOT, now: () => NOW, isProcessAlive: () => true });
    const counts = { list: 0 };
    const provider = {
        id: inner.id,
        label: inner.label,
        listSessions: (args) => {
            counts.list += 1;
            return inner.listSessions(args);
        },
        getSession: (key) => inner.getSession(key),
    };
    return { provider, counts, inner };
}

test("G9: parseRepoSlug reads https and ssh GitHub remotes", () => {
    assert.equal(parseRepoSlug("https://github.com/microsoft/trident.git"), "microsoft/trident");
    assert.equal(parseRepoSlug("https://github.com/microsoft/trident"), "microsoft/trident");
    assert.equal(parseRepoSlug("git@github.com:microsoft/trident.git"), "microsoft/trident");
    assert.equal(parseRepoSlug("git@github.com:microsoft/trident"), "microsoft/trident");
});

test("G9: parseRepoSlug returns null for a remote it cannot read", () => {
    assert.equal(parseRepoSlug(""), null);
    assert.equal(parseRepoSlug("not a url"), null);
});

test("G9: the snapshot lists the repository's sessions keyed by sessionId", async () => {
    const { provider, inner } = makeProvider();
    const source = createSnapshotSource({ provider, repo: REPO, now: () => NOW });
    const snapshot = await source.snapshot();
    const expected = (await inner.listSessions({ repo: REPO })).sessions.map((record) => record.sessionId).sort();

    assert.ok(expected.length > 0);
    assert.deepEqual(snapshot.sessions.map((row) => row.key).sort(), expected);
    for (const row of snapshot.sessions) {
        assert.equal(row.key, row.sessionId);
        assert.equal(row.repository.slug.toLowerCase(), REPO);
    }
    assert.ok(!snapshot.sessions.some((row) => row.key === "fx-another-repo"));
    assert.deepEqual(snapshot.factories, []);
    assert.deepEqual(snapshot.requests, []);
    assert.equal(snapshot.generatedAt, new Date(NOW).toISOString());
    assert.equal(snapshot.sources.length, 1);
    assert.equal(snapshot.sources[0].id, "session-state");
    assert.equal(snapshot.sources[0].complete, true);
});

test("G9: session detail is scoped to the repository", async () => {
    const { provider } = makeProvider();
    const source = createSnapshotSource({ provider, repo: REPO, now: () => NOW });
    const row = await source.getSession("fx-working");
    assert.ok(row);
    assert.equal(row.key, "fx-working");
    assert.equal(row.sessionId, "fx-working");
    assert.equal(await source.getSession("fx-another-repo"), null);
    assert.equal(await source.getSession("fx-does-not-exist"), null);
});

test("G9: with no repository slug the snapshot has no sessions and detail is null", async () => {
    const { provider, counts } = makeProvider();
    const source = createSnapshotSource({ provider, repo: null, now: () => NOW });
    const snapshot = await source.snapshot();
    assert.deepEqual(snapshot.sessions, []);
    assert.equal(counts.list, 0, "no provider listing without a repository");
    assert.equal(await source.getSession("fx-working"), null);
});
