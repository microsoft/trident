// Reference test for job t5b (attempt 2), AC-6: `GET api/sessions/<key>` goes through the snapshot
// source's `getSession`, which returns the registry's on-demand detail for a cloud row.
import assert from "node:assert/strict";
import { test } from "node:test";

import { PROVIDER_CONTRACT } from "../providers/contract.mjs";
import { createRegistry } from "../service/registry.mjs";
import { createSnapshotSource } from "./snapshot.mjs";

const SLUG = "example/tracker";
const NOW = Date.parse("2026-12-31T12:00:00.000Z");

test("AC-6: getSession returns the registry detail for a cloud row", async (t) => {
    const calls = [];
    const provider = {
        id: "cloud", label: "Cloud", contract: PROVIDER_CONTRACT, start() {}, stop() {},
        capabilities: {
            list: true, get: true, agentMetadata: false, liveness: false, scopeAuthority: true,
            readEvents: false, createSession: false,
        },
        listSessions: async () => ({
            complete: true, condition: { status: "ok" },
            sessions: [{ sessionId: null, repository: { slug: SLUG }, origin: "copilot-cloud", state: "open",
                cloud: { taskId: "task-a", htmlUrl: "https://github.com/example/tracker/tasks/task-a" } }],
        }),
        getSession: async (taskId) => {
            calls.push(taskId);
            return {
                condition: { status: "ok" },
                sessions: [{ sessionId: "s-1", repository: { slug: SLUG }, branch: "copilot/first", state: "open",
                    createdAt: "2026-12-31T11:00:00Z", lastActivityAt: "2026-12-31T11:30:00Z" }],
            };
        },
    };
    const registry = createRegistry({ repo: { slug: SLUG }, now: () => NOW, providers: [{ provider }] });
    t.after(() => registry.stop());
    const source = createSnapshotSource({ registry, transcriptsAllowed: () => false });
    await registry.start();

    const row = await source.getSession("cloud-task:task-a");
    assert.deepEqual(calls, ["task-a"]);
    assert.equal(row.key, "cloud-task:task-a");
    assert.deepEqual(row.detail?.attempts, [{ sessionId: "s-1", branch: "copilot/first", state: "open",
        createdAt: "2026-12-31T11:00:00Z", lastActivityAt: "2026-12-31T11:30:00Z" }]);
    assert.equal(row.capabilities?.openInCloud, true, "the row is still decorated");
});
