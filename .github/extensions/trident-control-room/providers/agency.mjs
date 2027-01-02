// Agency supplies origin hints; only the registry can attach them to authoritative rows.

import { execFile } from "node:child_process";
import { promisify } from "node:util";

import { PROVIDER_CONTRACT } from "./contract.mjs";

/** Use the native binary directly: Windows shell shims are not supported. */
const COMMAND = process.platform === "win32" ? "agency.exe" : "agency";

/** Read only the local inventory; event retrieval is unnecessary for origin hints. */
const ARGS = Object.freeze(["hub", "list-local-sessions", "--json"]);

/** Keep the prior inventory budget: a large history can take more than ten seconds. */
const TIMEOUT_MS = 30_000;

/** Bound captured output even when the inventory is unexpectedly large. */
const MAX_OUTPUT_BYTES = 64 * 1024 * 1024;

/** Only recognized Copilot sources can supply a hint. SDK does not identify a frontend. */
const ORIGINS = new Map([
    ["copilot_app", "copilot-app"],
    ["copilot_cli", "copilot-cli"],
    ["copilot", "copilot"],
    ["copilot_sdk", "copilot"],
]);

/** Only accept repository slugs, not URLs or paths. */
const REPOSITORY_SLUG = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;

/** Await the native process without involving a shell. */
const execFileAsync = promisify(execFile);

/** Run the bounded inventory command and return stdout for local parsing only. */
async function runInventory(file, args, { signal }) {
    const { stdout } = await execFileAsync(file, args, {
        signal, timeout: TIMEOUT_MS, maxBuffer: MAX_OUTPUT_BYTES, windowsHide: true, shell: false,
    });
    return stdout;
}

/**
 * Build a read-only inventory provider for one registry lifetime.
 * @param {{run?: (file: string, args: string[], options: {signal: AbortSignal}) => Promise<string>}} [options]
 * @returns {object} an enrichment-only tracker provider
 */
export function createAgencyProvider({ run = runInventory } = {}) {
    const controller = new AbortController();
    return {
        id: "agency",
        label: "Agency inventory",
        contract: PROVIDER_CONTRACT,
        capabilities: {
            list: true,
            get: false,
            agentMetadata: false,
            liveness: false,
            scopeAuthority: false,
            readEvents: false,
            createSession: false,
        },

        /** No-op: the registry owns polling. */
        start() {},

        /** Cancel any inventory command without publishing a partial listing. */
        stop() {
            controller.abort();
        },

        /** Project only join keys and recognized origins; the registry checks repository membership. */
        async listSessions() {
            const { signal } = controller;
            try {
                signal.throwIfAborted();
                const stdout = await run(COMMAND, [...ARGS], { signal });
                signal.throwIfAborted();
                // The CLI can print banner lines before the JSON object.
                const start = stdout.search(/^\{/m);
                const inventory = start < 0 ? null : JSON.parse(stdout.slice(start));
                if (Array.isArray(inventory?.sessions)) {
                    const sessions = [];
                    for (const entry of inventory.sessions) {
                        const { session_id: sessionId, repository: slug, source } = entry ?? {};
                        const origin = ORIGINS.get(source);
                        if (origin && typeof sessionId === "string" && sessionId.trim() &&
                            typeof slug === "string" && REPOSITORY_SLUG.test(slug)) {
                            sessions.push({ sessionId, repository: { slug }, origin });
                        }
                    }
                    return { complete: true, sessions, condition: { unreadable: 0 } };
                }
            } catch {
                // Process and parser errors can quote private inventory data.
            }
            return { complete: false, sessions: [], condition: { unreadable: 0 } };
        },
    };
}
