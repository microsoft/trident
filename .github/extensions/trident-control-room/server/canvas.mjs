/**
 * Whether the canvas WebView could expose its URL to something other than the user. This is the
 * T1 measurement; with "could-be-exposed" the canvas only ever gets the reduced URL.
 */
export const CANVAS_EXPOSURE = "could-be-exposed";

/** The only session fields a canvas action may return: no titles, prompts, paths or branches. */
const ACTION_FIELDS = ["key", "state", "origin", "createdAt", "lastActivityAt", "closedAt"];

/**
 * Choose the URL the canvas panel opens.
 * @param {{url: string, reducedUrl: string}} urls the server's full and reduced URLs
 * @param {string} exposure the canvas exposure setting
 * @returns {string} the full URL only when exposure is "not-exposed", else the reduced URL
 */
export function selectCanvasUrl({ url, reducedUrl }, exposure) {
    return exposure === "not-exposed" ? url : reducedUrl;
}

/**
 * Build the canvas actions (SDK `CanvasAction` shape) over a snapshot source.
 * Results carry only the allowlisted fields, whatever the source returns.
 * @param {{snapshot: () => Promise<object>|object, getSession: (key: string) => Promise<object|null>|object|null, refresh?: () => Promise<void>}} source
 * @returns {object[]} the `get_sessions`, `get_session` and `refresh` actions, in that order
 */
export function createCanvasActions({ snapshot, getSession, refresh }) {
    const listSessions = async () => {
        const result = await snapshot();
        return { sessions: (result.sessions ?? []).map(toActionRow), generatedAt: result.generatedAt };
    };
    const noInput = { type: "object", additionalProperties: false };
    return [
        {
            name: "get_sessions",
            description: "List this repository's sessions (key, state, origin and times only).",
            inputSchema: noInput,
            handler: listSessions,
        },
        {
            name: "get_session",
            description: "Get one session by key (key, state, origin and times only), or null.",
            inputSchema: {
                type: "object",
                properties: { key: { type: "string" } },
                required: ["key"],
                additionalProperties: false,
            },
            handler: async (ctx) => {
                const row = await getSession(ctx.input?.key);
                return { session: row ? toActionRow(row) : null };
            },
        },
        {
            name: "refresh",
            description: "Re-read the sessions and return them as get_sessions does.",
            inputSchema: noInput,
            handler: async () => {
                await refresh?.();
                return listSessions();
            },
        },
    ];
}

/** Copy only the allowlisted fields into a new object, so nothing else can leak to the agent. */
function toActionRow(row) {
    return Object.fromEntries(ACTION_FIELDS.map((field) => [field, row[field] ?? null]));
}
