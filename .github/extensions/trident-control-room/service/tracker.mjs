// The production provider set of the tracker: which sources one checkout reads, and how often.

import { homedir } from "node:os";
import { join } from "node:path";

import { createAgencyProvider } from "../providers/agency.mjs";
import { createCopilotCloudProvider } from "../providers/copilot-cloud.mjs";
import { createSessionStateProvider } from "../providers/session-state.mjs";

import { createRegistry } from "./registry.mjs";

/** Where the Copilot CLI keeps its per-session state; the session-state provider reads it. */
const SESSION_STATE_ROOT = join(homedir(), ".copilot", "session-state");

/** Poll local metadata more frequently than the optional Agency inventory. */
const SESSION_STATE_INTERVAL_MS = 15_000;
/** Agency only refines origin hints, so it can refresh less often. */
const AGENCY_INTERVAL_MS = 60_000;
/** Space capped cloud reads over the API's one-minute rate-limit window. */
const COPILOT_CLOUD_INTERVAL_MS = 60_000;

/**
 * Assemble the production registry for one checkout; a missing origin slug admits no rows.
 * @param {string|null} repoSlug checkout's `owner/repo` origin slug
 * @param {{sessionStateRoot?: string, runGh?: Function, runAgency?: Function}} [options] test seams: the
 *        session-state directory, the gh runner of the cloud provider and the Agency inventory runner
 * @returns {ReturnType<typeof createRegistry>} the registry, not yet started
 */
export function createTrackerRegistry(repoSlug, { sessionStateRoot = SESSION_STATE_ROOT, runGh, runAgency } = {}) {
    // Without a slug the registry never polls, so the cloud provider never builds an API path.
    return createRegistry({
        repo: repoSlug ? { slug: repoSlug } : null,
        providers: [
            { provider: createSessionStateProvider({ root: sessionStateRoot }), intervalMs: SESSION_STATE_INTERVAL_MS },
            { provider: createAgencyProvider(runAgency && { run: runAgency }), intervalMs: AGENCY_INTERVAL_MS },
            {
                provider: createCopilotCloudProvider({ repo: repoSlug, ...(runGh && { run: runGh }) }),
                intervalMs: COPILOT_CLOUD_INTERVAL_MS,
            },
        ],
    });
}
