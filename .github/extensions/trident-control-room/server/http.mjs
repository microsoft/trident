import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { readdir, readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { isIPv4 } from "node:net";
import { extname, join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";

import { openBrowser as defaultOpenBrowser } from "./open-browser.mjs";
import { TRACKER_VERSION } from "./settings.mjs";

/** Largest POST body the server reads; anything larger is refused before parsing. */
const MAX_BODY_BYTES = 64 * 1024;

/** A `:key` or `:id` path segment; anything else is an unknown route (404). */
const SEGMENT = /^[A-Za-z0-9._:-]{1,128}$/;

/**
 * Start the tracker's loopback HTTP server.
 *
 * Two capability URLs are issued per call: `url` (full view, carries the CSRF value in its
 * index.html and may mutate) and `reducedUrl` (titles blanked, no transcripts, no mutations).
 * Every option has a safe default so the server can start with no data sources.
 *
 * @param {object} [options]
 * @param {string} [options.address="127.0.0.1"] IPv4 literal in 127.0.0.0/8; anything else rejects
 * @param {() => Promise<object>|object} [options.snapshot] returns the snapshot object
 * @param {(key: string) => Promise<object|null>|object|null} [options.getSession] one session row, or null
 * @param {{allowed: () => boolean, read?: (key: string, opts: {after: number}) => Promise<object>|object}} [options.transcripts]
 *        transcript switch and reader; reads are refused while `allowed()` is false
 * @param {{showTranscript?: Function, createRequest?: Function, stopRequest?: Function, removeWorktree?: Function}} [options.handlers]
 *        mutation handlers; a missing one answers 501. Both transcript callbacks return
 *        null for an unknown key and undefined if unavailable.
 * @param {{get: () => object, update: (patch: object) => object}} [options.settings] server-held settings; without one
 *        `api/settings` reports the transcript switch and refuses changes (501)
 * @param {(url: string) => Promise<{opened: boolean}>|{opened: boolean}} [options.openBrowser] opens
 *        the full-view URL in the user's browser for `api/open-full`; the system browser by default
 * @returns {Promise<{url: string, reducedUrl: string, close: () => Promise<void>}>}
 */
export async function startServer(options = {}) {
    const {
        address = "127.0.0.1",
        snapshot = () => ({ sessions: [], factories: [], sources: [], requests: [], generatedAt: new Date().toISOString() }),
        getSession = () => null,
        transcripts = { allowed: () => false },
        handlers = {},
        settings,
        openBrowser = defaultOpenBrowser,
    } = options;
    if (!isLoopback(address)) {
        throw new Error("tracker server: address must be loopback (127.0.0.0/8)");
    }

    const fullPrefix = `/t/${randomBytes(16).toString("base64url")}/`;
    const reducedPrefix = `/t/${randomBytes(16).toString("base64url")}/`;
    const csrf = randomBytes(16).toString("base64url");
    const assets = await loadAssets(fileURLToPath(new URL("../ui/", import.meta.url)));
    // Only the full view's index carries the CSRF value, so a page holding the reduced token
    // can never obtain what a mutation needs.
    const fullIndex = Buffer.from(assets.get("").body.toString("utf8")
        .replace("</head>", `<meta name="tracker-csrf" content="${csrf}">\n</head>`));

    const routeHandlers = {
        asset: {
            GET: ({ route, reduced }) => {
                const asset = assets.get(route);
                return new Reply(200, route === "" && !reduced ? fullIndex : asset.body, asset.type);
            },
        },
        snapshot: {
            GET: async ({ reduced }) => {
                const result = await snapshot();
                return reduced
                    ? { ...result, sessions: (result.sessions ?? []).map(reduceRow), requests: [], creation: null }
                    : result;
            },
        },
        session: {
            GET: async ({ param, reduced }) => {
                const row = await getSession(param);
                if (!row) return new Reply(404);
                return reduced ? reduceRow(row) : row;
            },
        },
        transcript: {
            GET: ({ param, query }) => {
                const raw = new URLSearchParams(query).get("after");
                if (raw !== null && !/^\d+$/.test(raw)) return new Reply(400);
                const after = raw === null ? 0 : Number(raw);
                return transcriptReply(transcripts.read?.(param, { after }));
            },
            POST: ({ param, body }) => transcriptReply(call(handlers.showTranscript, param, body)),
        },
        createRequest: { POST: ({ body }) => call(handlers.createRequest, body) },
        stopRequest: { POST: ({ param, body }) => call(handlers.stopRequest, param, body) },
        removeWorktree: { POST: ({ param, body }) => call(handlers.removeWorktree, param, body) },
        settings: {
            GET: () => settings?.get() ?? { allowTranscripts: transcripts.allowed() === true, version: TRACKER_VERSION },
            POST: ({ body }) => {
                if (typeof body?.allowTranscripts !== "boolean") return new Reply(400);
                return settings ? settings.update({ allowTranscripts: body.allowTranscripts }) : NOT_IMPLEMENTED;
            },
        },
        // Answers only whether the browser was asked to open; the URL and its token never leave the server.
        openFull: {
            POST: async () => {
                let result;
                try {
                    result = await openBrowser(`http://${host}${fullPrefix}`);
                } catch {
                    result = null;
                }
                return { opened: result?.opened === true };
            },
        },
    };

    const server = createServer((req, res) => {
        handle(req, res).catch(() => {
            // Never echo an error message: it could carry session data.
            if (!res.headersSent) sendJson(res, 500, { error: "internal" });
            else res.destroy();
        });
    });

    /** Apply the checks in the design's fixed order; each refusal happens before any handler runs. */
    async function handle(req, res) {
        // Headers first, so every status (including refusals) carries them.
        res.setHeader("Cache-Control", "no-store");
        res.setHeader("Referrer-Policy", "no-referrer");
        res.setHeader("X-Content-Type-Options", "nosniff");
        // The app loads the canvas as a top-level guest WebView (measured in T1: no ancestors),
        // so only the page's own origin may frame it.
        res.setHeader("Content-Security-Policy", `default-src 'self'; frame-ancestors http://${host}`);

        if (req.headers.host !== host) return void res.writeHead(403).end();

        // Match the raw request path so URL normalization cannot broaden the allowlist.
        const separator = req.url.indexOf("?");
        const path = separator === -1 ? req.url : req.url.slice(0, separator);
        const query = separator === -1 ? "" : req.url.slice(separator + 1);
        let reduced;
        if (path.startsWith(fullPrefix)) reduced = false;
        else if (path.startsWith(reducedPrefix)) reduced = true;
        else return void res.writeHead(404).end();

        if (req.method !== "GET" && req.method !== "POST") return void res.writeHead(405).end();

        const route = path.slice((reduced ? reducedPrefix : fullPrefix).length);
        if (req.method === "POST") {
            const mediaType = (req.headers["content-type"] ?? "").split(";")[0].trim().toLowerCase();
            // Open full view is the only POST without the CSRF value, because the reduced page
            // never has it. Its custom header forces a CORS preflight this server never answers,
            // so another origin cannot send it; the exemption covers this one route only.
            const authorized = route === "api/open-full"
                ? req.headers["x-tracker-open"] === "1"
                : req.headers["x-tracker-csrf"] === csrf;
            if (!authorized || mediaType !== "application/json") {
                return void res.writeHead(403).end();
            }
        }

        const match = matchRoute(route, assets);
        if (!match) return void res.writeHead(404).end();
        const handler = routeHandlers[match.name][req.method];
        if (!handler) return void res.writeHead(405).end();

        if (reduced && (match.name === "transcript" || (req.method === "POST" && match.name !== "openFull"))) {
            return void res.writeHead(403).end();
        }
        if (match.name === "transcript" && req.method === "GET" && !transcripts.allowed()) {
            return void res.writeHead(403).end();
        }

        let body;
        if (req.method === "POST") {
            body = await readJsonBody(req);
            if (body === undefined) return void res.writeHead(400).end();
        }

        const result = await handler({ route, param: match.param, query, reduced, body });
        if (result === NOT_IMPLEMENTED) {
            sendJson(res, 501, { error: "not-implemented" });
        } else if (result instanceof Reply) {
            res.writeHead(result.status, result.type ? { "Content-Type": `${result.type}; charset=utf-8` } : {})
                .end(result.body);
        } else {
            sendJson(res, 200, result);
        }
    }

    server.listen(0, address);
    await once(server, "listening");
    const host = `${address}:${server.address().port}`;
    return {
        url: `http://${host}${fullPrefix}`,
        reducedUrl: `http://${host}${reducedPrefix}`,
        close: () => new Promise((resolve, reject) => {
            server.close((error) => error ? reject(error) : resolve());
        }),
    };
}

/** True for an IPv4 literal in 127.0.0.0/8; names such as `localhost` are refused because they may resolve elsewhere. */
function isLoopback(address) {
    return isIPv4(address) && /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(address);
}

/**
 * Map the path after the token prefix to a route name and its `:key`/`:id` parameter.
 * @returns {{name: string, param?: string}|null} null for an unknown route
 */
function matchRoute(route, assets) {
    if (assets.has(route)) return { name: "asset" };
    if (route === "api/snapshot") return { name: "snapshot" };
    if (route === "api/session-requests") return { name: "createRequest" };
    if (route === "api/settings") return { name: "settings" };
    if (route === "api/open-full") return { name: "openFull" };
    const parts = route.split("/");
    if (parts.length < 3 || parts[0] !== "api" || !SEGMENT.test(parts[2])) return null;
    const [, kind, param, ...rest] = parts;
    const tail = rest.join("/");
    if (kind === "sessions" && tail === "") return { name: "session", param };
    if (kind === "sessions" && tail === "transcript") return { name: "transcript", param };
    if (kind === "session-requests" && tail === "stop") return { name: "stopRequest", param };
    if (kind === "session-requests" && tail === "remove-worktree") return { name: "removeWorktree", param };
    return null;
}

/**
 * A non-JSON reply from a route handler (an asset or a bare status), kept distinct from handler
 * data so a returned object can never be mistaken for a status.
 */
class Reply {
    constructor(status, body, type) {
        this.status = status;
        this.body = body;
        this.type = type;
    }
}

/** Marker for a route whose handler the caller did not supply (answered 501). */
const NOT_IMPLEMENTED = new Reply(501);

/**
 * A JSON reply with a status other than 200, for a mutation handler to return (for example a
 * 404 `{error: "not-found"}`); a plain returned object is always sent as 200.
 * @param {number} status HTTP status
 * @param {unknown} value JSON-serializable body
 * @returns {Reply}
 */
export function jsonReply(status, value) {
    return new Reply(status, JSON.stringify(value), "application/json");
}

/** Call a mutation handler, or answer 501 when the caller did not supply one. */
function call(handler, ...args) {
    return handler ? handler(...args) : NOT_IMPLEMENTED;
}

/** Map only transcript callback results to HTTP statuses after route permissions pass. */
async function transcriptReply(result) {
    const data = await result;
    if (data === null) return new Reply(404);
    return data === undefined ? NOT_IMPLEMENTED : data;
}

/**
 * Read a JSON request body up to MAX_BODY_BYTES.
 * @returns {Promise<unknown>} the parsed value, or undefined when the body is too large or not JSON
 */
async function readJsonBody(req) {
    const chunks = [];
    let size = 0;
    for await (const chunk of req) {
        size += chunk.length;
        // Keep draining past the cap so the client still gets the 400 instead of a reset.
        if (size <= MAX_BODY_BYTES) chunks.push(chunk);
    }
    if (size > MAX_BODY_BYTES) return undefined;
    try {
        return JSON.parse(Buffer.concat(chunks).toString("utf8"));
    } catch {
        return undefined;
    }
}

/** Send a JSON response with the given status. */
function sendJson(res, status, value) {
    res.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
    res.end(JSON.stringify(value));
}

/**
 * Shallow copy of a row for the reduced view: title blanked and transcript marked unavailable,
 * since the reduced view can never read one. The caller's row is not mutated.
 */
function reduceRow(row) {
    return { ...row, title: "", capabilities: { ...row.capabilities, transcript: "unavailable" } };
}

/** Content types of the files the UI ships, by extension; any other file is not served. */
const CONTENT_TYPES = {
    ".html": "text/html", ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
    ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json", ".txt": "text/plain",
};

/**
 * Read every servable file under the UI directory once, at startup, into the route allowlist.
 * Routes are posix paths relative to `root`; `""` is index.html. Only files present at startup
 * are ever served, so a request path can never reach outside `root`.
 * @param {string} root the UI directory
 * @returns {Promise<Map<string, {type: string, body: Buffer}>>}
 */
async function loadAssets(root) {
    const assets = new Map();
    for (const entry of await readdir(root, { recursive: true, withFileTypes: true })) {
        const type = CONTENT_TYPES[extname(entry.name).toLowerCase()];
        if (!entry.isFile() || !type) continue;
        const file = join(entry.parentPath ?? entry.path, entry.name);
        const route = relative(root, file).split(sep).join("/");
        assets.set(route === "index.html" ? "" : route, { type, body: await readFile(file) });
    }
    return assets;
}
