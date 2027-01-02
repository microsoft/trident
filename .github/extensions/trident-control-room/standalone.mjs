import { createCliProvider } from "./providers/cli.mjs";
import { startServer } from "./server/http.mjs";
import { createSnapshotSource, readRepoSlug } from "./server/snapshot.mjs";
import { createCreateService } from "./service/create.mjs";
import { createTrackerRegistry } from "./service/tracker.mjs";

// Scope to the repository of the current working directory (the checkout root).
const slug = await readRepoSlug(process.cwd());
// Only the standalone full view can create sessions: the canvas gets the reduced URL, which refuses POSTs.
const create = createCreateService({ checkoutDir: process.cwd(), repo: slug, provider: createCliProvider() });
await create.start();
const source = createSnapshotSource({ registry: createTrackerRegistry(slug), create });
// Bind without waiting for the first provider reads; requests use the last publication.
void source.start();
const { url, close } = await startServer(source).catch(async (error) => {
    await source.stop();
    throw error;
});

/** Stop polling as the listener shuts down; both signals share the same shutdown. */
async function shutdown() {
    process.off("SIGINT", shutdown);
    process.off("SIGTERM", shutdown);
    await Promise.all([source.stop(), close()]);
}

// Only the full view is printed; it stays in the local terminal.
process.stdout.write(`Trident Control Room full view: ${url}\n`);
process.once("SIGINT", shutdown);
process.once("SIGTERM", shutdown);
