// Auth-check tolerance of the Copilot cloud provider (job t5b, attempt 2, F-1): one failed or empty
// `gh auth status` keeps the cloud rows and the last condition; a second one in a row signs out.
import assert from "node:assert/strict";
import { test } from "node:test";

import { createCopilotCloudProvider } from "./copilot-cloud.mjs";

const SLUG = "example/tracker";
const NOW = Date.parse("2026-12-31T12:00:00.000Z");
const AUTH = JSON.stringify({ hosts: { "github.com": [{ state: "success", active: true, login: "someone" }] } });
const LIST = `/agents/repos/${SLUG}/tasks?per_page=100`;
const TASK = {
    id: "task-a", name: "Task A", state: "in_progress", html_url: "https://github.com/x",
    created_at: "2026-12-31T11:00:00Z", updated_at: "2026-12-31T11:50:00Z", repository: { id: 42 },
};

/** Format a `gh api -i` response. */
const http = (status, body) => ({
    exitCode: status < 400 ? 0 : 1,
    stdout: `HTTP/2.0 ${status} X\r\nContent-Type: application/json\r\n\r\n${JSON.stringify(body)}`,
});

test("one failed empty gh auth status keeps the rows and last condition; two in a row sign out", async (t) => {
    const auth = [];
    const run = async (file, args) => {
        if (args[0] === "auth") return auth.shift() ?? { exitCode: 0, stdout: AUTH };
        if (args[2] === `/repos/${SLUG}`) return http(200, { id: 42 });
        if (args[2] === LIST) return http(200, { tasks: [TASK] });
        return http(404, {});
    };
    const provider = createCopilotCloudProvider({ repo: SLUG, run, now: () => NOW });
    t.after(() => provider.stop());

    const first = await provider.listSessions();
    assert.equal(first.complete, true);
    assert.equal(first.sessions.length, 1);

    auth.push({ exitCode: 1, stdout: "" }, { exitCode: 1, stdout: "" });
    const flaky = await provider.listSessions();
    assert.equal(flaky.complete, false, "one failed auth check cleared the rows");
    assert.deepEqual(flaky.condition, { status: "ok" });
    assert.ok(Number.isFinite(flaky.nextPollAt));

    const signedOut = await provider.listSessions();
    assert.equal(signedOut.complete, true);
    assert.deepEqual(signedOut.sessions, []);
    assert.equal(signedOut.condition.status, "not signed in");
});
