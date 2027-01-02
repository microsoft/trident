// AC-4: a stale row shows "last seen …"; the Agents KPIs count fresh rows only.
import assert from "node:assert/strict";
import { test } from "node:test";

import { kpis, rowStatus } from "../../ui/js/lib/tracker-model.js";

const NOW = Date.parse("2026-01-01T12:00:00.000Z");
const minutesAgo = (minutes) => new Date(NOW - minutes * 60_000).toISOString();
const unavailable = { transcript: "unavailable", openInCloud: false };
const row = (key, state, fields = {}) => ({
    key, sessionId: key, state, stale: false, origin: "copilot-cli", title: key,
    lastActivityAt: minutesAgo(5), capabilities: unavailable,
    sources: [{ id: "synthetic", fetchedAt: minutesAgo(1), stale: false }], ...fields,
});

test("a fresh row shows its state label", () => {
    assert.equal(rowStatus(row("a", "working"), NOW), "Working");
    assert.equal(rowStatus(row("b", "needs-input"), NOW), "Needs input");
    assert.doesNotMatch(rowStatus(row("c", "open"), NOW), /last seen/);
});

test("a stale row shows last seen with its lowercased state and a relative time", () => {
    assert.match(rowStatus(row("a", "working", { stale: true }), NOW), /^last seen working · \S/);
    assert.match(rowStatus(row("b", "needs-input", { stale: true }), NOW), /^last seen needs input · \S/);
});

test("a stale row without lastActivityAt falls back to its sources' fetch time", () => {
    const stale = row("a", "open", { stale: true, lastActivityAt: undefined });
    assert.match(rowStatus(stale, NOW), /^last seen open · \S/);
});

test("KPIs count fresh rows only", () => {
    const cloud = { taskId: "7", attempt: 1, state: "queued", htmlUrl: "https://github.com/example/tracker/tasks/7" };
    const rows = [
        row("w1", "working"),
        row("w2", "working", { stale: true }),
        row("n1", "needs-input"),
        row("n2", "needs-input", { stale: true }),
        row("o1", "open"),
        row("o2", "open", { stale: true }),
        row("c1", "queued", { origin: "copilot-cloud", cloud }),
        row("c2", "queued", { origin: "copilot-cloud", cloud: { ...cloud, taskId: "8" }, stale: true }),
    ];
    assert.deepEqual(kpis(rows), { working: 1, needsInput: 1, open: 1, cloud: 1 });
    assert.deepEqual(kpis(rows.map((r) => ({ ...r, stale: true }))), { working: 0, needsInput: 0, open: 0, cloud: 0 });
});
