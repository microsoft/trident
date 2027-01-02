// The production wiring: the snapshot source built exactly as standalone.mjs and extension.mjs
// build it (createTrackerRegistry + createSnapshotSource, no capability map) carries each
// source's capabilities and offers transcripts once Allow transcripts is on.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { createSettings } from "../../server/settings.mjs";
import { createSnapshotSource } from "../../server/snapshot.mjs";
import { createTrackerRegistry } from "../../service/tracker.mjs";

const ROOT = fileURLToPath(new URL("../fixtures/session-state/", import.meta.url));
const REPO = "microsoft/trident";

/** A signed-out `gh`, so the cloud source never reaches the network. */
const runGh = async () => ({ exitCode: 1, stdout: "", stderr: "not logged in" });
/** An empty Agency inventory, so the test never runs the real CLI. */
const runAgency = async () => JSON.stringify({ sessions: [] });

test("production snapshot sources carry capabilities and transcripts follow Allow transcripts", async (t) => {
    const registry = createTrackerRegistry(REPO, { sessionStateRoot: ROOT, runGh, runAgency });
    const settings = createSettings();
    const source = createSnapshotSource({ registry, settings });
    t.after(() => source.stop());
    await source.start();

    const before = await source.snapshot();
    const sessionState = before.sources.find(({ id }) => id === "session-state");
    assert.ok(sessionState, `sources: ${before.sources.map(({ id }) => id).join(", ")}`);
    assert.equal(sessionState.capabilities?.readEvents, "content");
    for (const { id, capabilities } of before.sources) assert.equal(typeof capabilities, "object", id);

    const row = before.sessions.find(({ key }) => key === "fx-working");
    assert.ok(row, "the fixture session is listed");
    assert.equal(row.capabilities.transcript, "unavailable", "transcripts are off by default");

    settings.update({ allowTranscripts: true });
    const after = (await source.snapshot()).sessions.find(({ key }) => key === "fx-working");
    assert.equal(after.capabilities.transcript, "hidden");
});
