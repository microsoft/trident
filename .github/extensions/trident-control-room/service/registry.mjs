import { assertProvider } from "../providers/contract.mjs";

import { matchesRepository, mergeSessions } from "./merge.mjs";

/** Keep only display scalars, including when a provider returns nested metadata. */
function pick(record, fields) {
    return Object.fromEntries(fields.flatMap((field) => {
        const value = record?.[field];
        return value === null || ["string", "number", "boolean"].includes(typeof value) ? [[field, value]] : [];
    }));
}

/**
 * Keep only the display strings of a provider's health condition for the Sources view.
 * @param {object} [condition] the provider result's `condition`
 * @returns {{status?: string, hint?: string}|null} null when neither string is present
 */
function publicCondition(condition) {
    const picked = Object.fromEntries(["status", "hint"]
        .filter((field) => typeof condition?.[field] === "string")
        .map((field) => [field, condition[field]]));
    return Object.keys(picked).length > 0 ? picked : null;
}

/** Project before caching so provider payloads and transcripts never enter retained contributions. */
function project(record, { scopeAuthority, agentMetadata }) {
    const identity = {
        sessionId: typeof record.sessionId === "string" ? record.sessionId : null,
        repository: pick(record.repository, ["slug", "id"]),
        ...pick(record, ["origin"]),
    };
    if (!scopeAuthority) return identity;
    const { cloud, local, agent } = record;
    return {
        ...identity,
        ...pick(record, ["title", "branch", "cwd", "state", "createdAt", "lastActivityAt", "closedAt"]),
        ...(cloud && { cloud: pick(cloud, ["taskId", "attempt", "state", "htmlUrl"]) }),
        ...(local && { local: pick(local, ["liveness", "observedAt"]) }),
        ...(agentMetadata && agent !== undefined && { agent: agent && {
            ...pick(agent, ["current", "isFactoryRoot"]),
            ...(Array.isArray(agent.members) && {
                members: agent.members.map((member) => pick(member, ["toolCallId", "agentName", "displayName", "state"])),
            }),
        } }),
    };
}

/**
 * Build a repository-scoped cache with one polling lifecycle and one published view.
 * @param {{repo: {slug: string, id?: number}|null, providers: object[], now?: () => number}} options
 * Providers are registered as `{provider, intervalMs?}`; no interval means explicit refresh only.
 * @returns {object} Lifecycle and cached read methods, plus workspace-checked transcript operations.
 */
export function createRegistry({ repo, providers, now = Date.now }) {
    const sources = providers.map(({ provider, intervalMs }) => ({
        provider: assertProvider(provider), intervalMs: intervalMs > 0 ? intervalMs : null,
        records: [], fetchedAt: null, complete: false, unreadable: 0, condition: null, stale: false,
    }));
    let startPromise;
    let stopPromise;
    let stopped = false;
    let publication = publish();

    /** Publish the snapshot and both indexes together; no request performs a listing. */
    function publish() {
        const sessions = mergeSessions(sources.filter(({ fetchedAt }) => fetchedAt !== null));
        const byKey = new Map(sessions.map((row) => [row.key, row]));
        const transcript = new Map();
        for (const { provider, records, stale } of sources) {
            if (stale || !provider.capabilities.scopeAuthority || provider.capabilities.readEvents !== "content"
                || typeof provider.getWorkspaceIdentity !== "function"
                || typeof provider.setTranscriptShown !== "function") continue;
            for (const { sessionId } of records) {
                if (sessionId && byKey.has(sessionId) && !transcript.has(sessionId)) transcript.set(sessionId, provider);
            }
        }
        return {
            byKey, transcript,
            snapshot: {
                sessions,
                factories: sessions.filter(({ agent }) => agent?.isFactoryRoot === true)
                    .map(({ key, state, stale }) => ({ key: `session:${key}`, sessionKey: key, state, stale })),
                // Each source carries a copy of its provider's declared capabilities, so the server can
                // decide transcript availability without being handed a separate capability map.
                sources: sources.map(({ provider: { id, label, capabilities }, complete, unreadable, condition,
                    fetchedAt, stale, intervalMs }) => ({
                    id, label, complete, unreadable, condition, fetchedAt, stale, intervalMs,
                    capabilities: { ...capabilities },
                })),
                requests: [],
                generatedAt: new Date(now()).toISOString(),
            },
        };
    }

    /** Keep one in-flight list per source; a failed read cannot replace its last-good records. */
    function poll(source) {
        if (stopped || !repo || !source.ready || !source.provider.capabilities.list) return;
        source.inFlight ??= Promise.resolve().then(async () => {
            if (stopped) return;
            let complete = false;
            let unreadable = 0;
            let condition = null;
            let nextPollAt;
            try {
                const result = await source.provider.listSessions({ repo: repo.slug });
                nextPollAt = result?.nextPollAt;
                if (stopped) return;
                if (Number.isSafeInteger(result.condition?.unreadable)) unreadable = result.condition.unreadable;
                condition = publicCondition(result.condition);
                if (result.complete === true) {
                    source.records = result.sessions
                        .filter((record) => matchesRepository(repo, record?.repository))
                        .map((record) => project(record, source.provider.capabilities));
                    source.fetchedAt = new Date(now()).toISOString();
                    complete = true;
                }
            } catch {
                // Diagnostics expose only source health, not provider failures or partial payloads.
            }
            if (stopped) return;
            Object.assign(source, { complete, unreadable, condition, stale: !complete && source.fetchedAt !== null });
            publication = publish();
            schedule(source, nextPollAt);
        }).finally(() => { source.inFlight = undefined; });
        return source.inFlight;
    }

    /**
     * Replace a timer-driven source's interval with a timeout at the provider's `nextPollAt`. Once a
     * source is timed, a poll without `nextPollAt` (the provider threw) falls back to one interval,
     * so the chain of timeouts never ends. Sources that never return `nextPollAt` keep `setInterval`.
     * @param {object} source the polled source
     * @param {unknown} nextPollAt the provider's next poll time in epoch ms, if any
     */
    function schedule(source, nextPollAt) {
        if (stopped || !source.intervalMs) return;
        const timed = Number.isFinite(nextPollAt);
        if (!timed && !source.timed) return;
        source.timed = true;
        clearInterval(source.timer); // Clears a timeout too, in Node and in browsers.
        const delay = timed ? Math.max(0, nextPollAt - now()) : source.intervalMs;
        source.timer = setTimeout(() => poll(source), delay);
        source.timer.unref?.();
    }

    /** Check current workspace scope before delegating a read or a Show/Hide. Never read raw detail. */
    async function withTranscript(key, use) {
        const row = publication.byKey.get(key);
        if (!row) return null;
        const provider = publication.transcript.get(key);
        if (stopped || !provider) return undefined;
        const ref = row.sessionId;
        const identity = await provider.getWorkspaceIdentity(ref);
        if (identity?.sessionId !== ref || !matchesRepository(repo, identity.repository)
            || !publication.byKey.has(key)) return null;
        if (stopped || publication.transcript.get(key) !== provider) return undefined;
        return use(provider, ref);
    }

    return {
        /** Start providers once and resolve when the initial listing attempts settle. */
        start() {
            if (stopped) return stopPromise;
            return startPromise ??= Promise.all(sources.map(async (source) => {
                source.started = true;
                try {
                    await source.provider.start({ repo: repo?.slug });
                } catch {
                    return; // An unavailable provider must not stop the other sources.
                }
                if (stopped) return;
                source.ready = true;
                if (repo && source.provider.capabilities.list && source.intervalMs) {
                    source.timer = setInterval(() => poll(source), source.intervalMs);
                    source.timer.unref?.();
                }
                await poll(source);
            }));
        },
        /** Poll each ready source, joining overlapping reads for that source. */
        async refresh() {
            await Promise.all(sources.map(poll));
        },
        /** Prevent new publications before releasing timers and provider resources. */
        stop() {
            if (stopped) return stopPromise;
            stopped = true;
            return stopPromise = Promise.allSettled(sources.filter(({ started }) => started).map(async (source) => {
                clearInterval(source.timer);
                await source.provider.stop();
            }));
        },
        /** Return the last published snapshot without accessing providers. */
        snapshot: () => publication.snapshot,
        /** Resolve only keys from the current repository publication. */
        getSession: (key) => publication.byKey.get(key) ?? null,
        /**
         * Resolve a key and, for a cloud row, add the on-demand detail of a source that declares
         * `get`. A stale source still qualifies: a rate-limited list read makes it stale, which is
         * when the drawer must show the detail's rate-limit condition.
         * @param {string} key a published row key
         * @returns {Promise<object|null>} the row, with `detail: {attempts, condition}` when read
         */
        async getSessionDetail(key) {
            const row = publication.byKey.get(key);
            if (!row) return null;
            const taskId = row.cloud?.taskId;
            const ids = new Set((row.sources ?? []).map(({ id }) => id));
            const source = typeof taskId === "string" ? sources.find(({ provider }) => ids.has(provider.id)
                && provider.capabilities.get === true && typeof provider.getSession === "function") : undefined;
            if (!source || stopped) return row;
            let attempts = [];
            let condition = { status: "unavailable" };
            try {
                const result = await source.provider.getSession(taskId);
                attempts = (result?.sessions ?? []).filter((record) => matchesRepository(repo, record?.repository))
                    .map((record) => pick(record, ["sessionId", "branch", "state", "createdAt", "lastActivityAt"]));
                condition = publicCondition(result?.condition);
            } catch {
                // Diagnostics expose only the condition, not provider failures.
            }
            return { ...row, detail: { attempts, condition } };
        },
        /** Read content only after workspace identity is confirmed; the provider enforces Show. */
        readEvents: (key, options) => withTranscript(key, (provider, ref) => provider.readEvents(ref, options)),
        /** Toggle Show/Hide after the same scope check, without reading any content. */
        setTranscriptShown: (key, shown) => withTranscript(key, async (provider, ref) => {
            await provider.setTranscriptShown(ref, shown);
            return { shown };
        }),
    };
}
