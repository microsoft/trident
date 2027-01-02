/** A comparable disagreement defeats a match on the other repository identifier. */
export function matchesRepository(repo, repository) {
    const slug = repo?.slug && typeof repository?.slug === "string" && repository.slug;
    const id = Number.isInteger(repo?.id) && Number.isInteger(repository?.id);
    return Boolean((slug || id)
        && (!slug || repo.slug.toLowerCase() === repository.slug.toLowerCase())
        && (!id || repo.id === repository.id));
}

/** Cloud states normalized by the tracker, independent of the provider's ID. */
const CLOUD_STATES = new Map([
    ["queued", "queued"],
    ["in_progress", "working"],
    ["waiting_for_user", "needs-input"],
]);

/** Prefer live readings only when the provider can attest to current process liveness. */
function priority({ record, source }) {
    if (source.stale) return 0;
    if (source.provider.capabilities.liveness && record.local?.liveness === "process-open") return 3;
    return record.cloud?.state ? 2 : 1;
}

/** Normalize the winning cloud reading without inferring vendor-specific terminal states. */
function stateOf(record, live) {
    if (live || !record.cloud?.state || (!record.sessionId && record.state === "never-started")) {
        return record.state ?? "unknown";
    }
    return CLOUD_STATES.get(record.cloud.state) ?? (record.state === "closed" ? "closed" : "unknown");
}

/** Order known creation dates first without treating the Unix epoch as a missing date. */
function createdTime(row) {
    const time = Date.parse(row.createdAt);
    return Number.isNaN(time) ? Infinity : time;
}

/**
 * Merge already scoped, projected provider contributions into display rows.
 * Contributions are in registration order, which also breaks fetch-time ties.
 */
export function mergeSessions(contributions) {
    const groups = new Map();
    const hints = new Map();
    // Stable sorting keeps the first registered source first for equal fetch times.
    const ordered = contributions.toSorted((a, b) => Number(a.stale) - Number(b.stale)
        || b.fetchedAt.localeCompare(a.fetchedAt));
    for (const source of ordered) {
        for (const record of source.records) {
            if (!source.provider.capabilities.scopeAuthority) {
                if (record.sessionId && ["copilot-app", "copilot-cli"].includes(record.origin)
                    && !hints.has(record.sessionId)) hints.set(record.sessionId, { origin: record.origin, source });
                continue;
            }
            const key = record.sessionId || (record.cloud?.taskId && `cloud-task:${record.cloud.taskId}`);
            if (!key) continue;
            if (!groups.has(key)) groups.set(key, []);
            groups.get(key).push({ record, source });
        }
    }

    const sessions = [];
    const provisional = [];
    const attempts = new Map();
    for (const [key, readings] of groups) {
        // A real session ID takes precedence over the synthetic key namespace.
        const hasSession = readings.some(({ record }) => record.sessionId);
        const scoped = readings.filter(({ record }) => Boolean(record.sessionId) === hasSession);
        const records = scoped.map(({ record }) => record);
        const winner = scoped.reduce((best, reading) => priority(reading) > priority(best) ? reading : best);
        const { record, source } = winner;
        const metadata = (field) => records.find((candidate) => candidate[field] != null)?.[field] ?? null;
        const cloud = metadata("cloud");
        const origin = metadata("origin") ?? "copilot";
        const hint = origin === "copilot" ? hints.get(record.sessionId) : undefined;
        const provenance = new Set(scoped.map((reading) => reading.source));
        if (hint) provenance.add(hint.source);
        const row = {
            key, sessionId: record.sessionId || null, repository: record.repository,
            origin: hint?.origin ?? origin,
            title: metadata("title"), branch: metadata("branch"), cwd: metadata("cwd"),
            state: stateOf(record, priority(winner) === 3), closedAt: record.closedAt ?? null, stale: source.stale,
            createdAt: metadata("createdAt"), lastActivityAt: metadata("lastActivityAt"),
            local: metadata("local"),
            // Explicit null from the newest provider with agent metadata clears its earlier value.
            agent: records.find((candidate) => candidate.agent !== undefined)?.agent ?? null,
            ...(cloud && { cloud: { ...cloud } }),
            sources: [...provenance]
                .map(({ provider, fetchedAt, stale }) => ({ id: provider.id, fetchedAt, stale })),
        };
        if (!hasSession) {
            provisional.push(row);
            continue;
        }
        sessions.push(row);
        if (cloud?.taskId) {
            if (!attempts.has(cloud.taskId)) attempts.set(cloud.taskId, []);
            attempts.get(cloud.taskId).push(row);
        }
    }
    for (const rows of attempts.values()) {
        rows.sort((a, b) => createdTime(a) - createdTime(b) || a.key.localeCompare(b.key));
        rows.forEach(({ cloud }, index) => {
            if (!Number.isInteger(cloud.attempt) || cloud.attempt < 1) cloud.attempt = index + 1;
        });
    }
    return sessions.concat(provisional.filter(({ cloud }) => !attempts.has(cloud.taskId)));
}
