// AC-5: UI controls render only from `row.capabilities`; no UI code branches on a provider id.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { join, relative, sep } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const UI = fileURLToPath(new URL("../../ui/", import.meta.url));
/** Provider ids the tracker ships; UI code must never name them. */
const PROVIDER_IDS = ["session-state", "copilot-cloud", "agency"];

/** List regular files under `dir` recursively; a missing directory yields no files. */
async function walk(dir) {
    let entries;
    try {
        entries = await fs.readdir(dir, { withFileTypes: true });
    } catch (error) {
        if (error.code === "ENOENT") return [];
        throw error;
    }
    const files = [];
    for (const entry of entries) {
        const path = join(dir, entry.name);
        if (entry.isDirectory()) files.push(...await walk(path));
        else if (entry.isFile()) files.push(path);
    }
    return files;
}

test("lint: UI code names no provider id and reads no provider id field", async () => {
    const files = (await walk(join(UI, "js"))).filter((path) => /\.m?js$/.test(path));
    assert.ok(files.some((path) => path.endsWith(join("js", "main.js"))), "ui/js holds the UI modules");
    const literal = new RegExp(`(["'\`])(?:${PROVIDER_IDS.join("|")})\\1`);
    const field = /\bprovider\.id\b|\bproviderId\b/;
    const offenders = [];
    for (const path of files) {
        const lines = (await fs.readFile(path, "utf8")).split(/\r?\n/);
        lines.forEach((line, index) => {
            if (literal.test(line) || field.test(line)) {
                offenders.push(`${relative(UI, path).split(sep).join("/")}:${index + 1}: ${line.trim()}`);
            }
        });
    }
    assert.deepEqual(offenders, []);
});

const loadModel = () => import("../../ui/js/lib/tracker-model.js");
const base = {
    key: "s1", sessionId: "s1", state: "working", stale: false, title: "Synthetic", origin: "copilot-app",
    lastActivityAt: "2026-01-01T00:00:00.000Z",
};
const withSources = (row, ids) => ({
    ...row, sources: ids.map((id) => ({ id, fetchedAt: "2026-01-01T00:00:00.000Z", stale: false })),
});

test("rowControls follows row.capabilities only", async () => {
    const { rowControls } = await loadModel();
    const controls = (capabilities, extra = {}) => [...rowControls({ ...base, ...extra, capabilities })].sort();
    assert.deepEqual(controls({ transcript: "hidden", openInCloud: false }), ["show-transcript"]);
    assert.deepEqual(controls({ transcript: "shown", openInCloud: false }), ["hide-transcript"]);
    assert.deepEqual(controls({ transcript: "unavailable", openInCloud: true }), ["open-in-cloud"]);
    assert.deepEqual(controls({ transcript: "hidden", openInCloud: true }), ["open-in-cloud", "show-transcript"]);
    // A cloud URL on the row does not create the control; only the capability does.
    assert.deepEqual(controls({ transcript: "unavailable", openInCloud: false },
        { cloud: { taskId: "7", attempt: 1, htmlUrl: "https://github.com/example/tracker/tasks/7" } }), []);
});

test("rowControls and sessionTabs ignore which provider supplied the row", async () => {
    const { rowControls, sessionTabs } = await loadModel();
    for (const capabilities of [
        { transcript: "hidden", openInCloud: false },
        { transcript: "shown", openInCloud: true },
        { transcript: "unavailable", openInCloud: false },
    ]) {
        const rows = [["session-state"], ["copilot-cloud"], ["agency"], ["synthetic-a", "synthetic-b"]]
            .map((ids) => withSources({ ...base, capabilities }, ids));
        for (const shown of [false, true]) {
            const results = rows.map((row) => JSON.stringify([[...rowControls(row)].sort(), sessionTabs(row, shown)]));
            assert.equal(new Set(results).size, 1, `same controls for ${JSON.stringify(capabilities)} shown=${shown}`);
        }
    }
});

test("sessionTabs adds the Transcript tab first only after Show and only when available", async () => {
    const { sessionTabs } = await loadModel();
    const row = (transcript) => ({ ...base, capabilities: { transcript, openInCloud: false } });
    assert.deepEqual(sessionTabs(row("hidden"), false), ["details", "sources"]);
    assert.deepEqual(sessionTabs(row("hidden"), true), ["transcript", "details", "sources"]);
    assert.deepEqual(sessionTabs(row("shown"), true), ["transcript", "details", "sources"]);
    assert.deepEqual(sessionTabs(row("unavailable"), true), ["details", "sources"]);
});
