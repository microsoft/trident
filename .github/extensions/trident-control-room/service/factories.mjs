import { readFactoryStage } from "./factory-stage.mjs";

/** Custom agents that make a root session a factory. */
export const SUPERVISOR_AGENTS = ["factory-supervisor", "tf-supervisor"];

/** The stage given when reading it failed. */
const UNAVAILABLE = Object.freeze({ available: false, label: "Stage unavailable" });

/**
 * Whether a merged session row is a factory: a real session whose root agent is a supervisor.
 * A supervisor selected inside another session (`isFactoryRoot` false) and a cloud-only row
 * (no session id, or a `cloud-task:` key) are never factories.
 * @param {object} row a merged session row
 * @returns {boolean}
 */
export function isFactory(row) {
    return typeof row?.sessionId === "string" && row.sessionId !== ""
        && !String(row.key ?? "").startsWith("cloud-task:")
        && row.agent?.isFactoryRoot === true
        && SUPERVISOR_AGENTS.includes(row.agent.current);
}

/** Order missing activity dates last. */
function activityTime(factory) {
    const time = Date.parse(factory.lastActivityAt);
    return Number.isNaN(time) ? -Infinity : time;
}

/**
 * Build the snapshot's factory entries from merged session rows, newest activity first.
 * @param {object[]} sessions merged session rows
 * @param {{readStage?: (cwd: string|null|undefined) => Promise<object>}} [options] the stage reader,
 *     injectable for tests; a rejected read gives the unavailable stage
 * @returns {Promise<object[]>} `{key: "session:<row key>", sessionKey, title, branch, state, stale,
 *     supervisor, members, createdAt, lastActivityAt, stage}` for each factory row
 */
export async function buildFactories(sessions, { readStage = readFactoryStage } = {}) {
    const factories = await Promise.all((sessions ?? []).filter(isFactory).map(async (row) => ({
        key: `session:${row.key}`,
        sessionKey: row.key,
        title: row.title,
        branch: row.branch,
        state: row.state,
        stale: row.stale,
        supervisor: row.agent.current,
        members: (Array.isArray(row.agent.members) ? row.agent.members : [])
            .map(({ toolCallId, agentName, displayName, state }) => ({ toolCallId, agentName, displayName, state })),
        createdAt: row.createdAt,
        lastActivityAt: row.lastActivityAt,
        stage: await Promise.resolve().then(() => readStage(row.cwd)).catch(() => ({ ...UNAVAILABLE })),
    })));
    return factories.sort((a, b) => activityTime(b) - activityTime(a));
}
