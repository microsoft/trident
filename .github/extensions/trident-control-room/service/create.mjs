// Session creation requests: validates a confirmed request, adds its git worktree, asks the
// provider to launch the session there, and records the request (never its prompt) so the UI can
// follow it, stop it and remove its worktree.

import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdir, readFile, rmdir, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";

/** Request ids the UI generates (UUIDs) and that fit the server's route segment. */
const REQUEST_ID = /^[A-Za-z0-9-]{8,64}$/;

/** A branch name git accepts and that cannot be read as an option; `..` is refused separately. */
const BASE_BRANCH = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$/;

/** Longest prompt, kept well inside the Windows command-line limit of the launch. */
const MAX_PROMPT_CHARS = 8000;

/** Longest name slug used in the branch and folder name. */
const MAX_NAME_CHARS = 40;

/** A request without a confirmed session after this long is reported `unknown`. */
const CONFIRM_TIMEOUT_MS = 600_000;

/** How long Remove keeps retrying a folder that Windows still holds open. */
const REMOVE_RETRY_MS = 60_000;

/** Pause between two folder-delete attempts. */
const REMOVE_RETRY_INTERVAL_MS = 5_000;

/** Parent of the Copilot app's worktree folders; only worktrees under it show in the app sidebar. */
const APP_WORKTREES_DIR = "copilot-worktrees";

/** Version of the `requests.json` layout. */
const STORE_VERSION = 1;

/** Run git without a shell; resolve with the exit code instead of rejecting on a non-zero exit. */
function defaultRunGit(args) {
    return new Promise((done) => {
        execFile("git", args, { shell: false, windowsHide: true }, (error, stdout, stderr) => {
            // A numeric code is git's exit status; anything else (for example ENOENT) means git did not run.
            const ran = !error || typeof error.code === "number";
            const code = !error ? 0 : ran ? error.code : 1;
            done({ code, stdout: String(stdout ?? ""), stderr: ran ? String(stderr ?? "") : error.message });
        });
    });
}

/** Default location of `requests.json`, in the user's local state directory. */
function defaultRequestsPath() {
    const base = process.env.LOCALAPPDATA ?? join(homedir(), ".local", "state");
    return join(base, "trident-agent-tracker", "requests.json");
}

/** Lowercase slug for branch and folder names: runs of other characters become `-`. */
function slugify(name) {
    return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "")
        .slice(0, MAX_NAME_CHARS).replace(/-+$/, "");
}

/** Worktree paths of `git worktree list --porcelain`, main worktree first, as native paths. */
function parseWorktrees(stdout) {
    return stdout.split(/\r?\n/).filter((line) => line.startsWith("worktree "))
        .map((line) => resolve(line.slice("worktree ".length)));
}

/** Compare paths the way the file system does: case-insensitively on Windows. */
function samePath(a, b) {
    const normal = (path) => process.platform === "win32" ? resolve(path).toLowerCase() : resolve(path);
    return normal(a) === normal(b);
}

/**
 * The app's worktree folder for this repository: the parent shared by most linked worktrees whose
 * grandparent is `copilot-worktrees` (ties go to the first seen), or null when there is none.
 */
function appWorktreeFolder(linked) {
    const votes = new Map();
    for (const path of linked) {
        const parent = dirname(path);
        if (basename(dirname(parent)).toLowerCase() === APP_WORKTREES_DIR) votes.set(parent, (votes.get(parent) ?? 0) + 1);
    }
    let best = null;
    for (const [folder, count] of votes) if (best === null || count > votes.get(best)) best = folder;
    return best;
}

/**
 * Check a create body.
 * @returns {{error: string, message: string}|{requestId: string, prompt: string, baseBranch: string, slug: string}}
 */
function validate(body) {
    const invalid = (message) => ({ error: "invalid", message });
    if (body === null || typeof body !== "object") return invalid("The request body must be an object.");
    const { requestId, prompt, baseBranch, name, confirmed } = body;
    if (typeof requestId !== "string" || !REQUEST_ID.test(requestId)) return invalid("The request id is not valid.");
    if (confirmed !== true) return invalid("The request was not confirmed.");
    if (typeof prompt !== "string" || prompt.trim() === "") return invalid("Enter a prompt.");
    if (prompt.length > MAX_PROMPT_CHARS) return invalid(`The prompt is longer than ${MAX_PROMPT_CHARS} characters.`);
    if (typeof baseBranch !== "string" || !BASE_BRANCH.test(baseBranch) || baseBranch.includes("..")) {
        return invalid("The base branch is not a valid branch name.");
    }
    const slug = typeof name === "string" ? slugify(name) : "";
    if (slug === "") return invalid("Enter a name with at least one letter or digit.");
    return { requestId, prompt: prompt.trim(), baseBranch, slug };
}

/**
 * Create the session-creation service.
 *
 * Outcomes are `{request}` on success or `{error, message?}` with `error` one of `invalid`,
 * `unavailable`, `failed`, `not-found`, `not-running`, `git`. Requests never hold the prompt.
 *
 * @param {object} options
 * @param {string} options.checkoutDir any directory inside the checkout; every git call is `-C checkoutDir`
 * @param {string|null} options.repo origin slug; null makes creation unavailable
 * @param {{createSession: Function, isRunning: Function, stopSession: Function}} options.provider launch backend
 * @param {(args: string[]) => Promise<{code: number, stdout: string, stderr: string}>} [options.runGit]
 *        git runner that never rejects on a non-zero exit
 * @param {string} [options.requestsPath] where requests are persisted
 * @param {() => number} [options.now] clock, epoch milliseconds
 * @param {() => string} [options.newSessionId] expected session id generator
 * @param {(ms: number) => Promise<void>} [options.sleep] delay between folder-delete retries
 * @param {(path: string) => Promise<void>} [options.removeDir] non-recursive folder delete
 * @returns {{start: Function, info: Function, list: Function, create: Function, stop: Function, removeWorktree: Function}}
 */
export function createCreateService({
    checkoutDir, repo, provider,
    runGit = defaultRunGit,
    requestsPath = defaultRequestsPath(),
    now = Date.now,
    newSessionId = randomUUID,
    sleep = (ms) => new Promise((done) => setTimeout(done, ms)),
    removeDir = (path) => rmdir(path),
}) {
    /** Stored requests by id, in creation order. */
    const requests = new Map();
    /**
     * In-flight and finished creates by request id. Holding the promise makes a concurrent
     * duplicate wait for the first instead of adding a second worktree.
     */
    const creates = new Map();
    let mainWorktree = resolve(checkoutDir);
    let appFolder = null;
    /** Serializes writes so an older snapshot of the requests never overwrites a newer one. */
    let writing = Promise.resolve();

    const fallbackFolder = () => join(dirname(mainWorktree), `${basename(mainWorktree)}-worktrees`);

    const listWorktrees = async () => {
        const { code, stdout } = await runGit(["-C", checkoutDir, "worktree", "list", "--porcelain"]);
        return code === 0 ? parseWorktrees(stdout) : null;
    };

    const persist = () => {
        const text = `${JSON.stringify({ version: STORE_VERSION, requests: [...requests.values()] }, null, 2)}\n`;
        writing = writing.catch(() => {}).then(async () => {
            await mkdir(dirname(requestsPath), { recursive: true });
            await writeFile(requestsPath, text);
        });
        return writing;
    };

    /** The public form: the stored fields plus the status computed now. */
    const publicRequest = (stored, sessions = []) => {
        let status = "pending";
        if (stored.launch === "failed") status = "failed";
        else if (sessions.some((row) => row.sessionId === stored.expectedSessionId
            && (row.sources ?? []).some((source) => source.id === "session-state"))) status = "confirmed";
        else if (now() - Date.parse(stored.createdAt) >= CONFIRM_TIMEOUT_MS) status = "unknown";
        return { ...stored, status, running: provider.isRunning(stored.expectedSessionId) };
    };

    const outcomeOf = (stored) => ({ request: publicRequest(stored) });

    const info = () => ({
        backend: "cli",
        available: Boolean(repo),
        reason: repo ? null : "This checkout has no GitHub origin remote, so sessions cannot be created.",
        worktreeFolder: appFolder ?? fallbackFolder(),
        sidebar: appFolder !== null,
    });

    /** Add the worktree, launch, and persist; the error outcomes here leave nothing behind. */
    async function launch({ requestId, prompt, baseBranch, slug }) {
        const sessionId = newSessionId();
        const leaf = `${slug}-${sessionId.slice(0, 8)}`;
        const branch = `tracker/${leaf}`;
        const worktreePath = join(appFolder ?? fallbackFolder(), leaf);
        const added = await runGit(["-C", checkoutDir, "worktree", "add", "-b", branch, worktreePath, baseBranch]);
        if (added.code !== 0) {
            return { error: "failed", message: added.stderr.trim() || `git exited with code ${added.code}` };
        }
        let launched = "started";
        try {
            await provider.createSession({ sessionId, prompt, cwd: worktreePath });
        } catch {
            // The error text is not echoed: it can carry the command line, which holds the prompt.
            launched = "failed";
        }
        const stored = {
            id: requestId, backend: "cli", expectedSessionId: sessionId, name: slug, branch, baseBranch,
            worktreePath, createdAt: new Date(now()).toISOString(), launch: launched, worktreeRemoved: false,
        };
        requests.set(requestId, stored);
        await persist();
        return { stored };
    }

    return {
        /** Load the stored requests and find the app's worktree folder. */
        async start() {
            try {
                const data = JSON.parse(await readFile(requestsPath, "utf8"));
                for (const stored of Array.isArray(data?.requests) ? data.requests : []) {
                    if (typeof stored?.id !== "string") continue;
                    requests.set(stored.id, stored);
                    creates.set(stored.id, Promise.resolve({ stored }));
                }
            } catch {
                // Missing or malformed: start empty.
            }
            const worktrees = await listWorktrees();
            if (worktrees?.length) {
                mainWorktree = worktrees[0];
                appFolder = appWorktreeFolder(worktrees.slice(1));
            }
        },

        /**
         * Creation settings for the UI; `sidebar` is false when the worktree goes to the fallback
         * folder, where the app does not list it.
         * @returns {{backend: "cli", available: boolean, reason: string|null, worktreeFolder: string, sidebar: boolean}}
         */
        info,

        /**
         * Every stored request, newest first, with its status against the published rows.
         * @param {Array<{sessionId?: string, sources?: Array<{id: string}>}>} sessions registry rows
         */
        list(sessions) {
            return [...requests.values()].reverse().map((stored) => publicRequest(stored, sessions));
        },

        /** Create a session from a confirmed request; a repeated request id returns the first result. */
        async create(body) {
            const checked = validate(body);
            if (checked.error) return checked;
            if (!repo) return { error: "unavailable", message: info().reason };
            let pending = creates.get(checked.requestId);
            if (!pending) {
                pending = launch(checked);
                creates.set(checked.requestId, pending);
            }
            const result = await pending;
            if (result.error) {
                // Not cached (amendment A2): a retry with the same id tries again.
                if (creates.get(checked.requestId) === pending) creates.delete(checked.requestId);
                return result;
            }
            return outcomeOf(result.stored);
        },

        /** Stop the session this tracker run launched for the request. */
        async stop(id) {
            const stored = requests.get(id);
            if (!stored) return { error: "not-found" };
            if (!provider.stopSession(stored.expectedSessionId)) return { error: "not-running" };
            return outcomeOf(stored);
        },

        /**
         * Remove the request's worktree with `git worktree remove` (never `--force`), then delete
         * a leftover folder that Windows still held open, retrying for about a minute.
         */
        async removeWorktree(id) {
            const stored = requests.get(id);
            if (!stored) return { error: "not-found" };
            const removed = await runGit(["-C", checkoutDir, "worktree", "remove", stored.worktreePath]);
            const stderr = removed.stderr.trim();
            const worktrees = await listWorktrees();
            if (!worktrees || worktrees.some((path) => samePath(path, stored.worktreePath))) {
                return { error: "git", message: stderr || `git exited with code ${removed.code}` };
            }
            const deadline = now() + REMOVE_RETRY_MS;
            for (;;) {
                try {
                    await removeDir(stored.worktreePath);
                    break;
                } catch (error) {
                    if (error?.code === "ENOENT") break;
                    if (now() >= deadline) {
                        return { error: "git", message: stderr || "The worktree folder is still in use; try Remove again later." };
                    }
                }
                await sleep(REMOVE_RETRY_INTERVAL_MS);
            }
            stored.worktreeRemoved = true;
            await persist();
            return outcomeOf(stored);
        },
    };
}
