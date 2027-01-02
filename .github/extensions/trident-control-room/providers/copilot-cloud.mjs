// Copilot cloud agent sessions of this repository, read through the gh CLI's active account.
// Records are built field by field so prompts, usage, personal fields and the login never leave.

import { execFile } from "node:child_process";
import { promisify } from "node:util";

import { PROVIDER_CONTRACT } from "./contract.mjs";

/** Use the native binary directly: Windows shell shims are not supported. */
const COMMAND = process.platform === "win32" ? "gh.exe" : "gh";

/** Account check; never `--show-token`, so the token is never printed. */
const AUTH_ARGS = Object.freeze(["auth", "status", "--active", "--hostname", "github.com", "--json", "hosts"]);

/** Bound one gh call; the registry polls again on its own interval. */
const TIMEOUT_MS = 30_000;

/** Bound captured output (a full task page is well under this). */
const MAX_OUTPUT_BYTES = 16 * 1024 * 1024;

/** `rel="next"` links must stay on the API origin; the origin is stripped for `gh api`. */
const API_ORIGIN = "https://api.github.com";

/** Task ids are interpolated into an API path, so only plain identifiers are accepted. */
const TASK_ID = /^[A-Za-z0-9-]+$/;

/** Cloud task and session states after which nothing changes. */
const TERMINAL_STATES = new Set(["completed", "cancelled", "failed"]);

/** Closed tasks are listed for this long after their last update. */
const CLOSED_WINDOW_MS = 24 * 60 * 60 * 1000;

/** List pages followed by one read; the rest wait for a later read. */
const MAX_PAGES = 3;

/** Wait this long after the quota window resets, so the next read lands in the new window. */
const RESET_MARGIN_MS = 1_500;

/** Reads start at most once a minute, whatever the reset header says. */
const MIN_READ_SPACING_MS = 60_000;

/** Inconclusive `gh auth status` checks in a row before the account is treated as signed out. */
const AUTH_FAILURES_TO_SIGN_OUT = 2;

/** Sources and drawer wording of a rate-limited read; it must not name who used the quota. */
const RATE_LIMITED = "rate limited by GitHub (limit shared across your account)";

/** Longest title shown for a row. */
const TITLE_MAX = 80;

/**
 * Attempts of one `gh api` call that printed no HTTP status line (a transport failure such as
 * "EOF", seen live). HTTP responses of any status are never retried.
 */
const TRANSPORT_ATTEMPTS = 3;

/** The status line `gh api -i` prints first when the request reached the server. */
const STATUS_LINE = /^HTTP\/\S+\s+\d{3}\b/;

/** Await the native process without involving a shell. */
const execFileAsync = promisify(execFile);

/**
 * Run gh with an argument array and no shell. A non-zero exit still resolves, with its stdout,
 * because `gh api -i` prints the HTTP status and body of a failed request there. stderr is
 * discarded and nothing is logged.
 * @param {string} file the gh binary
 * @param {string[]} args exact arguments
 * @param {{signal: AbortSignal}} options cancellation
 * @returns {Promise<{exitCode: number, stdout: string}>} rejects only when gh did not run to an exit
 */
async function runGh(file, args, { signal }) {
    try {
        const { stdout } = await execFileAsync(file, args, {
            signal, timeout: TIMEOUT_MS, maxBuffer: MAX_OUTPUT_BYTES, windowsHide: true, shell: false,
        });
        return { exitCode: 0, stdout };
    } catch (error) {
        if (Number.isInteger(error?.code) && typeof error.stdout === "string") {
            return { exitCode: error.code, stdout: error.stdout };
        }
        throw new Error("gh did not complete"); // Drop the original: it can quote arguments or output.
    }
}

/** A failed read, carrying the `{complete, condition}` the provider reports for it. */
class ReadFailure extends Error {
    /**
     * @param {boolean} clears true when the rows must be cleared (the account lacks access)
     * @param {{status: string, hint?: string}} condition the Sources condition
     * @param {number} [httpStatus] the HTTP status that caused it, when there was one
     * @param {number} [resetAt] for a rate limit, the quota reset time in epoch ms, when known
     */
    constructor(clears, condition, httpStatus, resetAt) {
        super(condition.status);
        this.clears = clears;
        this.condition = condition;
        this.httpStatus = httpStatus;
        this.resetAt = resetAt;
    }
}

/**
 * Read `X-RateLimit-Reset` (epoch seconds) as epoch milliseconds.
 * @param {Map<string, string>} headers parsed response headers
 * @returns {number} NaN when the header is missing or not all digits
 */
function resetOf(headers) {
    const reset = headers.get("x-ratelimit-reset") ?? "";
    return /^\d+$/.test(reset) ? Number(reset) * 1000 : NaN;
}

/** Local wall-clock `HH:MM:SS` of an epoch-millisecond time. */
function clock(ms) {
    const date = new Date(ms);
    return [date.getHours(), date.getMinutes(), date.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
}

/**
 * Parse `gh api -i` output: status line, headers, blank line, JSON body.
 * @param {string} stdout raw output
 * @returns {{status: number, headers: Map<string, string>, body: any}} parsed response
 * @throws {ReadFailure} when the output is not a response
 */
function parseResponse(stdout) {
    const match = /\r?\n\r?\n/.exec(stdout);
    const head = (match ? stdout.slice(0, match.index) : stdout).split(/\r?\n/);
    const status = Number(/^HTTP\/\S+\s+(\d{3})\b/.exec(head[0] ?? "")?.[1]);
    if (!Number.isInteger(status)) throw new ReadFailure(false, { status: "unavailable" });
    const headers = new Map();
    for (const line of head.slice(1)) {
        const colon = line.indexOf(":");
        if (colon > 0) headers.set(line.slice(0, colon).trim().toLowerCase(), line.slice(colon + 1).trim());
    }
    let body = null;
    try {
        body = match ? JSON.parse(stdout.slice(match.index + match[0].length)) : null;
    } catch {
        // A non-JSON body only matters for a successful response, checked by the caller.
    }
    return { status, headers, body };
}

/**
 * Return the API path of the `rel="next"` link, or null on the last page.
 * @param {string|undefined} link the `Link` header
 * @returns {string|null} path without the API origin
 * @throws {ReadFailure} for a next link to another origin
 */
function nextPath(link) {
    const url = /<([^>]+)>\s*;\s*rel="next"/.exec(link ?? "")?.[1];
    if (!url) return null;
    if (!url.startsWith(`${API_ORIGIN}/`)) throw new ReadFailure(false, { status: "unavailable" });
    return url.slice(API_ORIGIN.length);
}

/** Return a string field, or null for any other value. */
const text = (value) => typeof value === "string" ? value : null;

/** First line of the first non-empty name, shortened for display. */
function titleOf(...names) {
    const name = names.map(text).find((candidate) => candidate?.trim());
    return name ? name.trim().split(/\r?\n/)[0].slice(0, TITLE_MAX) : null;
}

/** True when the task is still listed (open, or closed within the window). */
function inWindow(task, now) {
    if (!TERMINAL_STATES.has(task.state)) return true;
    const updated = Date.parse(task.updated_at);
    return Number.isFinite(updated) && now - updated <= CLOSED_WINDOW_MS;
}

/**
 * Build the rows of one task: one per session, or one provisional row without sessions.
 * @param {object} task task detail
 * @param {{slug: string, id: number}} repository this checkout
 * @returns {object[]} provider records
 */
function recordsOf(task, repository) {
    const taskId = text(task.id);
    const htmlUrl = text(task.html_url);
    const sessions = Array.isArray(task.sessions) ? task.sessions.filter((session) => text(session?.id)) : [];
    if (sessions.length === 0) {
        const closed = TERMINAL_STATES.has(task.state);
        return [{
            sessionId: null, repository, origin: "copilot-cloud", title: titleOf(task.name), branch: null,
            state: closed ? "closed" : "open", createdAt: text(task.created_at),
            lastActivityAt: text(task.updated_at), closedAt: closed ? text(task.updated_at) : null,
            cloud: { taskId, state: text(task.state), htmlUrl },
        }];
    }
    const ordered = sessions.toSorted((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
    return ordered.map((session, index) => {
        const closed = TERMINAL_STATES.has(session.state);
        return {
            sessionId: session.id, repository, origin: "copilot-cloud", title: titleOf(session.name, task.name),
            branch: text(session.head_ref), state: closed ? "closed" : "open", createdAt: text(session.created_at),
            lastActivityAt: text(session.updated_at), closedAt: closed ? text(session.updated_at) : null,
            cloud: { taskId, attempt: index + 1, state: text(session.state), htmlUrl },
        };
    });
}

/**
 * Build the Copilot cloud provider for one checkout.
 * @param {{repo: string,
 *          run?: (file: string, args: string[], options: {signal: AbortSignal}) =>
 *                Promise<{exitCode: number, stdout: string}>,
 *          now?: () => number}} options `repo` is the checkout's `owner/name` slug; `run` never
 *          rejects on a non-zero exit
 * @returns {object} a scope-authority tracker provider
 */
export function createCopilotCloudProvider({ repo, run = runGh, now = Date.now }) {
    const controller = new AbortController();
    // Per-account state, in memory only: the login is compared, never output.
    let login = null;
    let repoId = null;
    // After a rate-limited list read: no gh call before `until`, the same result is returned.
    let limited = null; // {until, result}
    // Inconclusive auth checks in a row, and the condition of the last result, which such a check
    // repeats so one flaky `gh auth status` does not clear rows or change Sources.
    let authFailures = 0;
    let lastCondition = { status: "unavailable" };

    /**
     * Run one `gh api -i` read and return the parsed successful response.
     * @param {string} path API path
     * @returns {Promise<{status: number, headers: Map<string, string>, body: any}>} the response
     * @throws {ReadFailure} for any unsuccessful response; a rate limit carries its reset time
     */
    async function get(path) {
        const { signal } = controller;
        let stdout = "";
        for (let attempt = 0; attempt < TRANSPORT_ATTEMPTS && !STATUS_LINE.test(stdout); attempt++) {
            signal.throwIfAborted();
            ({ stdout } = await run(COMMAND, ["api", "-i", path], { signal }));
        }
        signal.throwIfAborted();
        const response = parseResponse(stdout);
        const { status, headers } = response;
        if (status === 429 || (status === 403 && headers.get("x-ratelimit-remaining") === "0")) {
            throw new ReadFailure(false, { status: RATE_LIMITED }, status, resetOf(headers));
        }
        if ([401, 403, 404].includes(status)) {
            throw new ReadFailure(true, {
                status: `unavailable (HTTP ${status})`,
                hint: `Run gh auth switch to an account with Copilot access to ${repo}`,
            }, status);
        }
        if (status < 200 || status >= 300 || response.body === null) {
            throw new ReadFailure(false, { status: `unavailable (HTTP ${status})` });
        }
        return response;
    }

    /**
     * Return the active github.com login, null when gh clearly reports no account (a github.com
     * host list without an active login), or undefined when the check is inconclusive (no
     * parseable output or no github.com host list, as from a failed or empty gh run).
     */
    async function activeLogin() {
        const { signal } = controller;
        signal.throwIfAborted();
        // Parse stdout whatever the exit code: a signed-out gh exits 1 with an empty login.
        const { stdout } = await run(COMMAND, [...AUTH_ARGS], { signal });
        signal.throwIfAborted();
        let hosts;
        try {
            hosts = JSON.parse(stdout)?.hosts?.["github.com"];
        } catch {
            return undefined;
        }
        if (!Array.isArray(hosts)) return undefined;
        const entry = hosts.find((host) => host?.active === true && typeof host.login === "string" && host.login !== "");
        return entry?.login ?? null;
    }

    /**
     * Read up to three task pages and build one provisional record per kept task from list fields.
     * @returns {Promise<{records: object[], resetMs: number}>} the records and the last page's reset
     */
    async function read() {
        repoId ??= (await get(`/repos/${repo}`)).body.id;
        if (!Number.isInteger(repoId)) {
            repoId = null;
            throw new ReadFailure(false, { status: "unavailable" });
        }
        const tasks = [];
        let resetMs = NaN;
        let path = `/agents/repos/${repo}/tasks?per_page=100`;
        for (let pages = 0; path && pages < MAX_PAGES; pages++) {
            const { headers, body } = await get(path);
            if (!Array.isArray(body.tasks)) throw new ReadFailure(false, { status: "unavailable" });
            tasks.push(...body.tasks);
            resetMs = resetOf(headers);
            path = nextPath(headers.get("link"));
        }
        const time = now();
        const repository = { slug: repo, id: repoId };
        const records = tasks
            .filter((task) => task?.repository?.id === repoId && typeof task.id === "string"
                && TASK_ID.test(task.id) && inWindow(task, time))
            // A list `sessions` array is ignored, so row identity is always the task.
            .flatMap((task) => recordsOf({ ...task, sessions: [] }, repository));
        return { records, resetMs };
    }

    /** One list poll: see `listSessions`. */
    async function listOnce() {
        let accountChanged = false;
        const start = now();
        if (limited && start < limited.until) return limited.result;
        limited = null;
        const floor = start + MIN_READ_SPACING_MS;
        try {
            controller.signal.throwIfAborted();
            let active = await activeLogin();
            if (active === undefined) {
                // A failed or empty check: keep the rows and the last condition until it repeats.
                if (++authFailures < AUTH_FAILURES_TO_SIGN_OUT) {
                    return { complete: false, sessions: [], condition: lastCondition, nextPollAt: floor };
                }
                active = null;
            } else {
                authFailures = 0;
            }
            if (active !== login) {
                // Only a previously seen login can own rows; the first read after start has none.
                accountChanged = login !== null;
                login = active;
                repoId = null;
            }
            if (active === null) {
                return { complete: true, sessions: [], condition: { status: "not signed in", hint: "Run gh auth login" },
                    nextPollAt: floor };
            }
            const { records, resetMs } = await read();
            // Math.max with NaN is NaN, so a missing reset falls back to the floor.
            const nextPollAt = Number.isFinite(resetMs) ? Math.max(resetMs + RESET_MARGIN_MS, floor) : floor;
            return { complete: true, sessions: records, condition: { status: "ok" }, nextPollAt };
        } catch (error) {
            if (error instanceof ReadFailure && error.condition.status === RATE_LIMITED) {
                // A rejected request uses no quota, so retry right after the reset.
                const until = error.resetAt > start ? error.resetAt + RESET_MARGIN_MS : floor;
                const result = { complete: accountChanged, sessions: [], nextPollAt: until,
                    condition: { status: `${RATE_LIMITED}, next try ${clock(until)}` } };
                limited = { until, result };
                return result;
            }
            // Never pass the error on: it can quote gh output.
            const condition = error instanceof ReadFailure ? error.condition : { status: "unavailable" };
            // Rows of a previous account, or of an account without access, must not survive.
            const clears = accountChanged || (error instanceof ReadFailure && error.clears);
            return { complete: clears, sessions: [], condition, nextPollAt: floor };
        }
    }

    return {
        id: "copilot-cloud",
        label: "Copilot cloud",
        contract: PROVIDER_CONTRACT,
        capabilities: {
            list: true,
            get: true,
            agentMetadata: false,
            liveness: false,
            scopeAuthority: true,
            readEvents: false,
            createSession: { deferred: "no cloud create API" },
        },

        /** No-op: the registry owns polling. */
        start() {},

        /** Cancel any gh call without publishing a partial listing. */
        stop() {
            controller.abort();
        },

        /**
         * Outside a rate-limit wait, check the account and read the task list. Every result carries
         * `nextPollAt`, the time the registry should poll again.
         */
        async listSessions() {
            const result = await listOnce();
            lastCondition = result.condition;
            return result;
        },

        /**
         * Read one task's detail on demand (the session drawer). Never throws and never changes
         * the polling schedule, so a rate-limited detail read does not pause polling.
         * @param {string} taskId the task id from a listed row
         * @returns {Promise<{sessions: object[], condition: {status: string, hint?: string}}|null>}
         *          null before the first successful read or for an invalid id
         */
        async getSession(taskId) {
            if (typeof taskId !== "string" || !TASK_ID.test(taskId) || repoId === null || login === null) return null;
            try {
                const { body } = await get(`/agents/repos/${repo}/tasks/${taskId}`);
                return { sessions: recordsOf({ ...body, id: taskId }, { slug: repo, id: repoId }), condition: { status: "ok" } };
            } catch (error) {
                if (error instanceof ReadFailure && error.condition.status === RATE_LIMITED) {
                    const condition = { status: RATE_LIMITED };
                    if (Number.isFinite(error.resetAt)) condition.hint = `try again after ${clock(error.resetAt + RESET_MARGIN_MS)}`;
                    return { sessions: [], condition };
                }
                return { sessions: [], condition: error instanceof ReadFailure ? error.condition : { status: "unavailable" } };
            }
        },
    };
}
