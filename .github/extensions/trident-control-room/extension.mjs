import { dirname } from "node:path";
import { fileURLToPath } from "node:url";

import { createCanvas, joinSession } from "@microsoft/copilot-sdk/extension";

import { CANVAS_EXPOSURE, createCanvasActions, selectCanvasUrl } from "./server/canvas.mjs";
import { startServer } from "./server/http.mjs";
import { createSnapshotSource, readRepoSlug } from "./server/snapshot.mjs";
import { createTrackerRegistry } from "./service/tracker.mjs";

// Scope to the repository this extension ships in; an unreadable remote yields an empty snapshot.
const repo = await readRepoSlug(dirname(fileURLToPath(import.meta.url)));
const source = createSnapshotSource({ registry: createTrackerRegistry(repo) });
// Keep one cache for the extension lifetime, independently of panel listeners.
void source.start();

/** Live panels share a single listener, including while its startup is pending. */
const instances = new Set();
let server;

/** Share an in-flight start and only clear state if that listener still owns the panels. */
function startSharedServer() {
    const pending = startServer(source).catch((error) => {
        if (server === pending) {
            server = undefined;
            instances.clear();
        }
        throw error;
    });
    return pending;
}

await joinSession({
    canvases: {
        definitions: [createCanvas({
            id: "trident-control-room",
            displayName: "Trident Control Room",
            description: "Open the reduced Trident Control Room view of this repository's Copilot sessions.",
            inputSchema: { type: "object", additionalProperties: false },
            // Actions read the source directly, so they work with no panel open.
            actions: createCanvasActions(source),
            open: async ({ instanceId }) => {
                instances.add(instanceId);
                server ??= startSharedServer();
                // The canvas may be exposed (T1), so it only ever gets the reduced view.
                return { url: selectCanvasUrl(await server, CANVAS_EXPOSURE), title: "Trident Control Room" };
            },
            onClose: async ({ instanceId }) => {
                if (!instances.delete(instanceId) || instances.size !== 0) return;
                // Detach this listener before awaiting so a new panel gets a fresh capability.
                const closing = server;
                server = undefined;
                const { close } = await closing;
                await close();
                process.stderr.write(`control room canvas closed ${new Date().toISOString()}\n`);
            },
        })],
    },
});
