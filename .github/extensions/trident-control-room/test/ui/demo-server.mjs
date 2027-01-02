// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

/**
 * Development aid, not a test: serves the tracker UI over a fixture snapshot and a fake
 * transcript reader, so the page can be looked at in a browser without the Copilot host.
 *
 *     node .github/extensions/trident-control-room/test/ui/demo-server.mjs
 *
 * Prints the full and reduced capability URLs and runs until interrupted. Transcripts are
 * allowed so Show transcript works; Show and Hide are tracked in memory and reflected in each
 * row's `capabilities.transcript`, as the real snapshot source does.
 */

import { startServer } from "../../server/http.mjs";
import { createSettings } from "../../server/settings.mjs";
import { buildFactories } from "../../service/factories.mjs";

/** The demo starts with transcripts allowed so Show transcript works; Settings can turn it off. */
const settings = createSettings({ allowTranscripts: true });
settings.onChange(({ allowTranscripts }) => { if (!allowTranscripts) shown.clear(); });

const now = Date.now();
const ago = minutes => new Date(now - minutes * 60_000).toISOString();
const repository = { slug: "microsoft/trident" };
const fresh = id => [{ id, fetchedAt: ago(0), stale: false }];

/** Fixture rows; `transcript` is the base capability before Show. */
const rows = [
    { key: "local-1", sessionId: "local-1", state: "working", stale: false, title: "Port the Magrathea panel",
      repository, branch: "user/demo/panel", startedAt: ago(42), lastActivityAt: ago(1), sources: fresh("local"),
      agent: { current: "tf-coder" }, model: "claude-sonnet",
      transcript: "hidden", openInCloud: false },
    { key: "local-2", sessionId: "local-2", state: "needs-input", stale: false, title: "Decide the rollback order",
      repository, branch: "user/demo/rollback", startedAt: ago(90), lastActivityAt: ago(6), sources: fresh("local"),
      transcript: "hidden", openInCloud: false },
    { key: "local-3", sessionId: "local-3", state: "working", stale: true, title: "Old investigation",
      repository, branch: "user/demo/old", startedAt: ago(600), lastActivityAt: ago(240),
      sources: [{ id: "local", fetchedAt: ago(240), stale: true }], transcript: "unavailable", openInCloud: false },
    { key: "cloud-1", sessionId: "cloud-1", state: "open", stale: false, title: "Fix flaky storage test",
      repository, branch: "copilot/fix-storage", startedAt: ago(180), lastActivityAt: ago(12),
      sources: fresh("cloud"), cloud: { htmlUrl: "https://github.com/microsoft/trident/pull/1" },
      transcript: "unavailable", openInCloud: true },
    { key: "local-f1", sessionId: "local-f1", state: "working", stale: false, title: "Build the factory views",
      repository, branch: "user/demo/agent-tracker-t7", cwd: "C:/demo/t7", createdAt: ago(75), startedAt: ago(75),
      lastActivityAt: ago(2), sources: fresh("local"), transcript: "hidden", openInCloud: false,
      agent: { current: "tf-supervisor", isFactoryRoot: true, members: [
          { toolCallId: "call-1", agentName: "tf-architect", displayName: "tf-architect", state: "completed" },
          { toolCallId: "call-2", agentName: "tf-test-author", displayName: "tf-test-author", state: "completed" },
          { toolCallId: "call-3", agentName: "tf-coder", displayName: "tf-coder", state: "working" },
      ] } },
    { key: "local-f2", sessionId: "local-f2", state: "closed", stale: false, title: "Add the Agents page",
      repository, branch: "user/demo/agent-tracker-t5", cwd: "C:/demo/t5", createdAt: ago(400), startedAt: ago(400),
      lastActivityAt: ago(300), closedAt: ago(300), sources: fresh("local"), transcript: "hidden", openInCloud: false,
      agent: { current: "factory-supervisor", isFactoryRoot: true, members: [
          { toolCallId: "call-9", agentName: "factory-coder", displayName: "factory-coder", state: "completed" },
      ] } },
];

/** Factories built by the real service code; only the t7 factory has a readable stage. */
const factories = await buildFactories(rows, {
    readStage: cwd => (cwd === "C:/demo/t7" ? { available: true, label: "task loop", index: 7, job: "t7" }
        : { available: false, label: "Stage unavailable" }),
});

/** Keys whose transcript the user has shown. */
const shown = new Set();

/** A row as the snapshot source returns it, with its current capabilities. */
function present({ transcript, openInCloud, ...row }) {
    const base = settings.get().allowTranscripts ? transcript : "unavailable";
    const state = base === "hidden" && shown.has(row.key) ? "shown" : base;
    return { ...row, capabilities: { transcript: state, openInCloud } };
}

/** Registry-style capabilities, as a provider declares them. */
const caps = (overrides) => ({ list: true, get: true, agentMetadata: false, liveness: true, scopeAuthority: true,
    readEvents: false, createSession: false, ...overrides });

const sources = [
    { id: "local", label: "Local sessions", complete: true, unreadable: 0, fetchedAt: ago(0), stale: false,
      intervalMs: 3000, capabilities: caps({ agentMetadata: true, readEvents: "content" }) },
    { id: "cloud", label: "Cloud tasks", complete: false, unreadable: 0, fetchedAt: ago(14), stale: true,
      intervalMs: 60000, capabilities: caps({ createSession: true }),
      condition: { status: "not signed in", hint: "Run gh auth login, then refresh." } },
    { id: "enrich", label: "Enrichment", complete: true, unreadable: 0, fetchedAt: ago(1), stale: false,
      intervalMs: 0, capabilities: caps({ list: false, liveness: false, scopeAuthority: false }) },
];

/** A short synthetic conversation; entries after the cursor are returned. */
const entries = [
    ["user.message", "Port the Magrathea panel into the tracker."],
    ["assistant.message", "Copying the shell, rail and top bar, then adapting the Agents view."],
    ["user.message", "Keep it as close to Magrathea as possible."],
    ["assistant.message", "Understood: vendored CSS and components, tracker-specific logic only in the views."],
].map(([type, content], index) => ({ seq: index + 1, type, timestamp: ago(10 - index), data: { content } }));

const row = key => rows.find(candidate => candidate.key === key);

const server = await startServer({
    snapshot: () => ({ generatedAt: new Date().toISOString(), factories, requests: [],
        sessions: rows.map(present), sources }),
    getSession: key => (row(key) ? present(row(key)) : null),
    transcripts: {
        allowed: () => settings.get().allowTranscripts,
        read: (key, { after }) => {
            if (!row(key)) return null;
            const next = entries.filter(entry => entry.seq > after);
            return { entries: next, next: next.at(-1)?.seq ?? after };
        },
    },
    handlers: {
        showTranscript: (key, body) => {
            if (!row(key)) return null;
            if (body?.show === true && settings.get().allowTranscripts) shown.add(key);
            else shown.delete(key);
            return { shown: shown.has(key) };
        },
    },
    settings,
    // The demo never opens a browser: it only reports that the reduced page asked for it.
    openBrowser: () => { console.log("Open full view requested."); return { opened: false }; },
});

console.log(`Control Room demo (full):    ${server.url}`);
console.log(`Control Room demo (reduced): ${server.reducedUrl}`);
console.log("Press Ctrl+C to stop.");
