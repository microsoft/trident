// Launches Copilot CLI sessions through native `agency`, with tools and MCP servers turned off,
// and keeps a handle on each child it started so Stop can end exactly that one.

import { spawn as nodeSpawn } from "node:child_process";
import { once } from "node:events";
import { readdir, readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";

import { PROVIDER_CONTRACT } from "./contract.mjs";

/** Use the native binary directly: Windows shell shims are not supported. */
const COMMAND = process.platform === "win32" ? "agency.exe" : "agency";

/** MCP servers Agency injects itself (T9 measurement); no config file names them. */
const AGENCY_INJECTED_MCP_SERVERS = Object.freeze(["computer-use"]);

/**
 * Read the `mcpServers` keys of one JSON file, in file order.
 * @param {string} path the config file
 * @returns {Promise<string[]>} the names, or [] when the file is missing or unparsable
 */
async function serverNamesIn(path) {
    try {
        const servers = JSON.parse(await readFile(path, "utf8"))?.mcpServers;
        return servers && typeof servers === "object" ? Object.keys(servers) : [];
    } catch {
        return [];
    }
}

/** Sorted subdirectory names of `dir`, or [] when it cannot be read. */
async function subdirectories(dir) {
    try {
        return (await readdir(dir, { withFileTypes: true }))
            .filter((entry) => entry.isDirectory()).map((entry) => entry.name).sort();
    } catch {
        return [];
    }
}

/**
 * Every MCP server name the session could start, so each one can be disabled: the user config,
 * then each installed plugin (marketplace, then plugin, both sorted), then the Agency-injected
 * names. De-duplicated, keeping the first position.
 * @param {string} copilotHome the Copilot home directory
 * @returns {Promise<string[]>}
 */
async function readMcpServerNames(copilotHome) {
    const names = [...await serverNamesIn(join(copilotHome, "mcp-config.json"))];
    const pluginsDir = join(copilotHome, "installed-plugins");
    for (const marketplace of await subdirectories(pluginsDir)) {
        for (const plugin of await subdirectories(join(pluginsDir, marketplace))) {
            names.push(...await serverNamesIn(join(pluginsDir, marketplace, plugin, ".mcp.json")));
        }
    }
    names.push(...AGENCY_INJECTED_MCP_SERVERS);
    return [...new Set(names)];
}

/**
 * Build the `agency copilot` argument list. The flag set is exactly the one T9 measured: no
 * built-in or configured MCP server, no read/write/shell/url tool, no custom instructions, and
 * never an `--allow-*` flag.
 */
function launchArgs(sessionId, prompt, mcpNames) {
    return [
        "copilot", "--no-aec", "--no-config-plugins", "--no-default-mcps", "--session-id", sessionId, "-p", prompt,
        "--", "--disable-builtin-mcps", ...mcpNames.flatMap((name) => ["--disable-mcp-server", name]),
        "--deny-tool", "read", "write", "shell", "url", "--no-custom-instructions",
    ];
}

/**
 * Create the `cli` session-creation provider.
 * @param {object} [options]
 * @param {typeof nodeSpawn} [options.spawn] process launcher (tests pass a fake)
 * @param {string} [options.copilotHome] Copilot home holding the MCP config; default `~/.copilot`
 * @param {NodeJS.ProcessEnv} [options.env] base environment of the child; default `process.env`
 * @returns {object} a provider with `createSession`, `isRunning` and `stopSession`
 */
export function createCliProvider({ spawn = nodeSpawn, copilotHome = join(homedir(), ".copilot"), env = process.env } = {}) {
    /** Children this tracker run started and that have not exited, by session id. */
    const children = new Map();
    return {
        id: "cli",
        label: "Copilot CLI (agency)",
        contract: PROVIDER_CONTRACT,
        capabilities: {
            list: false, get: false, readEvents: false, agentMetadata: false,
            liveness: false, scopeAuthority: false, createSession: { backend: "cli" },
        },
        start() {},
        /** Children are left running: closing the tracker must not end the user's sessions. */
        stop() {},
        /**
         * Launch one session in `cwd`.
         * @param {{sessionId: string, prompt: string, cwd: string}} request
         * @returns {Promise<{expectedSessionId: string}>} rejects when the process cannot start
         */
        async createSession({ sessionId, prompt, cwd }) {
            const args = launchArgs(sessionId, prompt, await readMcpServerNames(copilotHome));
            // Argument array and no shell, so the prompt is never interpreted.
            const child = spawn(COMMAND, args, {
                cwd, env: { ...env, COPILOT_PLUGIN_DIR_ONLY: "true" }, shell: false, windowsHide: true, stdio: "ignore",
            });
            // `once` rejects on an "error" emitted before "spawn" (for example ENOENT).
            await once(child, "spawn");
            children.set(sessionId, child);
            child.on("exit", () => {
                if (children.get(sessionId) === child) children.delete(sessionId);
            });
            // A later error (for example a failed kill) must not crash the tracker as an
            // unhandled "error" event.
            child.on("error", () => {});
            return { expectedSessionId: sessionId };
        },
        /** @param {string} sessionId @returns {boolean} whether this run's child for it is alive */
        isRunning: (sessionId) => children.has(sessionId),
        /**
         * Kill the child of that session only.
         * @param {string} sessionId
         * @returns {boolean} false when this run has no live child for it
         */
        stopSession(sessionId) {
            const child = children.get(sessionId);
            if (!child) return false;
            child.kill();
            return true;
        },
    };
}
