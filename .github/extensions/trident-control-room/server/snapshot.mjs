import { execFile } from "node:child_process";
import { promisify } from "node:util";

import { PROVIDER_CONTRACT } from "../providers/contract.mjs";
import { buildFactories } from "../service/factories.mjs";
import { createRegistry } from "../service/registry.mjs";
import { jsonReply } from "./http.mjs";
import { createSettings } from "./settings.mjs";

const execFileAsync = promisify(execFile);

/** HTTP status of each create-service error outcome. */
const CREATE_ERROR_STATUS = {
    invalid: 400, "not-found": 404, "not-running": 409, git: 409, failed: 502, unavailable: 503,
};

/** Send a create-service outcome: the request as 200, an error as its JSON status. */
async function createReply(outcome) {
    const { request, error, message } = await outcome;
    return error ? jsonReply(CREATE_ERROR_STATUS[error] ?? 500, { error, message }) : request;
}

/**
 * Read the `owner/repo` slug from a GitHub remote URL.
 * @param {string} remoteUrl an https (`https://github.com/o/r(.git)`) or ssh (`git@github.com:o/r(.git)`) remote
 * @returns {string|null} the slug, or null for any other form
 */
export function parseRepoSlug(remoteUrl) {
    const match = /^(?:https:\/\/github\.com\/|git@github\.com:)([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+?)(?:\.git)?\/?$/
        .exec(remoteUrl ?? "");
    return match ? match[1] : null;
}

/**
 * Read the slug of the `origin` remote of the repository containing `dir`.
 * @param {string} dir a directory inside the repository
 * @returns {Promise<string|null>} the slug, or null when git fails or the remote is not GitHub
 */
export async function readRepoSlug(dir) {
    try {
        // Argument array and no shell, so `dir` is never interpreted.
        const { stdout } = await execFileAsync("git", ["-C", dir, "remote", "get-url", "origin"]);
        return parseRepoSlug(stdout.trim());
    } catch {
        return null;
    }
}

/**
 * Adapt the scoped registry for HTTP and canvas. Production supplies a registry and owns its
 * lifecycle. The older single-provider form is only for T2 fixtures.
 *
 * @param {object} options
 * @param {ReturnType<typeof createRegistry>} [options.registry] the production repository boundary
 * @param {ReturnType<typeof import("../service/create.mjs").createCreateService>} [options.create]
 *        session-creation service; without it the snapshot has no requests and the create routes answer 501
 * @param {() => boolean} [options.transcriptsAllowed] fixed full-view GET switch; when omitted the
 *        server-held Allow transcripts setting decides (off by default)
 * @param {ReturnType<typeof createSettings>} [options.settings] the settings store, created when omitted
 * @param {Map<string, object>|Record<string, object>} [options.providerCapabilities] each provider's
 *        declared capabilities by provider id; decides which rows can show a transcript
 * @param {{id: string, label: string, listSessions: Function}} [options.provider] legacy listing fixture
 * @param {string|null} [options.repo] legacy repository slug
 * @param {() => number} [options.now] legacy clock, in epoch milliseconds
 * @returns {object} source lifecycle, cached projections and transcript callbacks
 */
export function createSnapshotSource({
    registry, create, transcriptsAllowed, providerCapabilities = new Map(), provider, repo, now,
    settings = createSettings(),
}) {
    if (!registry) return createLegacySource(provider, repo, now);

    const { start, stop, refresh, snapshot, getSession, readEvents, setTranscriptShown } = registry;
    // An explicit map wins; otherwise the registry's published sources carry each provider's
    // capabilities, which is how the production entry points (extension.mjs, standalone.mjs) get them.
    const capabilitiesOf = (id) => providerCapabilities.get?.(id) ?? providerCapabilities[id]
        ?? snapshot().sources?.find((source) => source.id === id)?.capabilities;
    // Keys the user selected Show transcript for, so the UI can offer Hide; cleared by Hide.
    const shownKeys = new Set();
    // Without a fixed switch the Settings page decides; with one (older callers and fixtures) the
    // switch only gates reads, as before.
    const settingsMode = transcriptsAllowed === undefined;
    const allowed = settingsMode ? () => settings.get().allowTranscripts : transcriptsAllowed;
    // Turning transcripts off forgets every Show, so turning them on again starts hidden.
    if (settingsMode) settings.onChange(({ allowTranscripts }) => { if (!allowTranscripts) shownKeys.clear(); });

    /** Add the capabilities the UI offers controls from, so the UI never decides by provider id. */
    const decorate = (row) => {
        const readable = typeof row.sessionId === "string" && (row.sources ?? []).some((source) =>
            !source.stale && capabilitiesOf(source.id)?.readEvents === "content");
        const transcript = !readable || (settingsMode && !allowed()) ? "unavailable" : shownKeys.has(row.key) ? "shown" : "hidden";
        return { ...row, capabilities: { transcript, openInCloud: typeof row.cloud?.htmlUrl === "string" } };
    };

    return {
        start, stop, refresh,
        async snapshot() {
            const result = snapshot();
            return {
                ...result,
                sessions: (result.sessions ?? []).map(decorate),
                factories: await buildFactories(result.sessions ?? []),
                sources: (result.sources ?? []).map((source) => ({ ...source, capabilities: capabilitiesOf(source.id) })),
                // Statuses come from the raw rows: confirmation needs their sources.
                requests: create ? create.list(result.sessions ?? []) : [],
                ...(create && { creation: create.info() }),
            };
        },
        /** A cloud row carries its on-demand detail; fake registries without it use the plain lookup. */
        async getSession(key) {
            const row = await (registry.getSessionDetail ?? getSession)(key);
            return row ? decorate(row) : row;
        },
        transcripts: { allowed, read: readEvents },
        settings,
        handlers: {
            async showTranscript(key, body) {
                // While transcripts are off there is nothing to show, so Show is refused.
                if (settingsMode && !allowed()) return { shown: false };
                const result = await setTranscriptShown(key, body?.show === true);
                if (result?.shown === true) shownKeys.add(key);
                else if (result?.shown === false) shownKeys.delete(key);
                return result;
            },
            ...(create && {
                createRequest: (body) => createReply(create.create(body)),
                stopRequest: (id) => createReply(create.stop(id)),
                removeWorktree: (id) => createReply(create.removeWorktree(id)),
            }),
        },
    };
}

/** Keep T2 fixtures on the same scoped index, without a timer or access to raw detail. */
function createLegacySource(provider, repo, now) {
    const registry = createRegistry({
        repo: repo ? { slug: repo } : null,
        now,
        providers: [{ provider: {
            id: provider.id,
            label: provider.label,
            contract: PROVIDER_CONTRACT,
            capabilities: {
                list: true, get: false, agentMetadata: true, liveness: false, scopeAuthority: true,
                readEvents: false, createSession: false,
            },
            start() {},
            stop() {},
            listSessions: (options) => provider.listSessions(options),
        } }],
    });
    return {
        async snapshot() {
            await registry.start();
            return { ...registry.snapshot(), factories: [] };
        },
        async getSession(key) {
            await registry.start();
            return registry.getSession(key);
        },
    };
}
