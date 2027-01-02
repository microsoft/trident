// Reference tests for job t10: the cli provider's exported API, createCliProvider({spawn, copilotHome, env}).
// The spawn is a fake that records its arguments; no agency process runs.
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { createCliProvider } from "./cli.mjs";
import { assertProvider } from "./contract.mjs";

const SESSION = "11111111-aaaa-4bbb-8ccc-000000000001";
const OTHER = "22222222-aaaa-4bbb-8ccc-000000000002";
const COMMAND = process.platform === "win32" ? "agency.exe" : "agency";

/**
 * A fake `child_process.spawn`: records each call and returns an EventEmitter child with a
 * recorded `kill()`, which emits `spawn` (or `error`, when told to fail) on the next tick.
 * @param {{fail?: boolean}} [options]
 * @returns {{spawn: Function, calls: Array<{file: string, args: string[], options: object, child: EventEmitter}>}}
 */
function fakeSpawn({ fail = false } = {}) {
    const calls = [];
    const spawn = (file, args, options) => {
        const child = new EventEmitter();
        child.kills = [];
        child.kill = (signal) => { child.kills.push(signal); return true; };
        child.pid = 4242 + calls.length;
        calls.push({ file, args, options, child });
        setImmediate(() => {
            if (fail) child.emit("error", Object.assign(new Error(`spawn ${file} ENOENT`), { code: "ENOENT" }));
            else child.emit("spawn");
        });
        return child;
    };
    return { spawn, calls };
}

async function tempHome(t) {
    const home = await fs.mkdtemp(join(tmpdir(), "tracker-cli-home-"));
    t.after(() => fs.rm(home, { recursive: true, force: true }));
    return home;
}

async function writeJson(path, value) {
    await fs.mkdir(join(path, ".."), { recursive: true });
    await fs.writeFile(path, typeof value === "string" ? value : JSON.stringify(value));
}

const expectedArgs = (sessionId, prompt, names) => [
    "copilot", "--no-aec", "--no-config-plugins", "--no-default-mcps", "--session-id", sessionId, "-p", prompt,
    "--", "--disable-builtin-mcps", ...names.flatMap((name) => ["--disable-mcp-server", name]),
    "--deny-tool", "read", "write", "shell", "url", "--no-custom-instructions",
];

test("AC-3: the provider passes the provider contract with createSession backend cli", async (t) => {
    const provider = createCliProvider({ spawn: fakeSpawn().spawn, copilotHome: await tempHome(t), env: {} });
    assert.equal(assertProvider(provider), provider);
    assert.equal(provider.id, "cli");
    assert.deepEqual(provider.capabilities.createSession, { backend: "cli" });
});

test("AC-3: createSession spawns native agency with exactly the T9 flags and config MCP names, no shell", async (t) => {
    const home = await tempHome(t);
    await writeJson(join(home, "mcp-config.json"), { mcpServers: { alpha: { command: "a" }, beta: { url: "b" } } });
    await writeJson(join(home, "installed-plugins", "m1", "p1", ".mcp.json"), { mcpServers: { gamma: {}, alpha: {} } });
    await writeJson(join(home, "installed-plugins", "m1", "p0", ".mcp.json"), "{ not json");
    await writeJson(join(home, "installed-plugins", "m0", "p2", ".mcp.json"), { mcpServers: { delta: {} } });
    const { spawn, calls } = fakeSpawn();
    const provider = createCliProvider({ spawn, copilotHome: home, env: { KEEP_ME: "1" } });
    const cwd = join(home, "worktree");

    const result = await provider.createSession({ sessionId: SESSION, prompt: "Say \"hello\" & exit", cwd });
    assert.deepEqual(result, { expectedSessionId: SESSION });
    assert.equal(calls.length, 1);
    const [{ file, args, options }] = calls;
    assert.equal(file, COMMAND);
    assert.deepEqual(args, expectedArgs(SESSION, "Say \"hello\" & exit", ["alpha", "beta", "delta", "gamma", "computer-use"]));
    assert.ok(args.every((arg) => !arg.startsWith("--allow")), "no --allow-* flag");
    assert.equal(options.shell, false);
    assert.equal(options.cwd, cwd);
    assert.equal(options.env.COPILOT_PLUGIN_DIR_ONLY, "true");
    assert.equal(options.env.KEEP_ME, "1");
});

test("AC-3: with no config files the only disabled MCP server is computer-use", async (t) => {
    const { spawn, calls } = fakeSpawn();
    const provider = createCliProvider({ spawn, copilotHome: await tempHome(t), env: {} });
    await provider.createSession({ sessionId: SESSION, prompt: "hi", cwd: tmpdir() });
    assert.deepEqual(calls[0].args, expectedArgs(SESSION, "hi", ["computer-use"]));
});

test("AC-3: a spawn error rejects createSession", async (t) => {
    const provider = createCliProvider({ spawn: fakeSpawn({ fail: true }).spawn, copilotHome: await tempHome(t), env: {} });
    await assert.rejects(provider.createSession({ sessionId: SESSION, prompt: "hi", cwd: tmpdir() }));
    assert.equal(provider.isRunning(SESSION), false);
});

test("AC-5: stopSession kills only that session's child; nothing once it exited", async (t) => {
    const { spawn, calls } = fakeSpawn();
    const provider = createCliProvider({ spawn, copilotHome: await tempHome(t), env: {} });
    await provider.createSession({ sessionId: SESSION, prompt: "one", cwd: tmpdir() });
    await provider.createSession({ sessionId: OTHER, prompt: "two", cwd: tmpdir() });
    const [mine, other] = calls.map(({ child }) => child);
    assert.equal(provider.isRunning(SESSION), true);
    assert.equal(provider.isRunning(OTHER), true);

    assert.equal(provider.stopSession(SESSION), true);
    assert.equal(mine.kills.length, 1);
    assert.equal(other.kills.length, 0);
    assert.equal(provider.stopSession("33333333-aaaa-4bbb-8ccc-000000000003"), false);

    other.emit("exit", 0, null);
    assert.equal(provider.isRunning(OTHER), false);
    assert.equal(provider.stopSession(OTHER), false);
    assert.equal(other.kills.length, 0);
});

test("AC-5 (amendment A3): a late child error event does not crash the tracker", async (t) => {
    const { spawn, calls } = fakeSpawn();
    const provider = createCliProvider({ spawn, copilotHome: await tempHome(t), env: {} });
    await provider.createSession({ sessionId: SESSION, prompt: "hi", cwd: tmpdir() });
    assert.doesNotThrow(() => calls[0].child.emit("error", new Error("kill EPERM")));
});
