import assert from "node:assert/strict";
import { get } from "node:http";
import { test } from "node:test";

import { startServer } from "./http.mjs";

async function read(url, headers) {
    const response = await new Promise((resolve, reject) => {
        get(url, { agent: false, headers, signal: AbortSignal.timeout(3000) }, resolve)
            .once("error", reject);
    });
    response.setEncoding("utf8");
    let body = "";
    for await (const chunk of response) body += chunk;
    return { status: response.statusCode, headers: response.headers, body };
}

test("serves and closes the standalone token-scoped probe", async (t) => {
    const { url, close } = await startServer();
    let closed = false;
    t.after(async () => {
        if (!closed) await close();
    });

    const page = new URL(url);
    assert.equal(page.protocol, "http:");
    assert.equal(page.hostname, "127.0.0.1");
    assert.ok(/^\/t\/[A-Za-z0-9_-]{22}\/$/.test(page.pathname), "expected a token-scoped path");
    const fetchResource = (path) => read(new URL(path, page));

    const index = await fetchResource("");
    assert.equal(index.status, 200);
    assert.match(index.headers["content-type"], /^text\/html\b/i);
    const directives = (index.headers["content-security-policy"] ?? "").split(";").map((part) => part.trim());
    assert.ok(directives.includes("default-src 'self'"));
    for (const directive of directives) {
        const [name, ...sources] = directive.split(/\s+/);
        if (["script-src", "script-src-elem", "script-src-attr"].includes(name.toLowerCase())) {
            assert.ok(sources.every((source) => ["'self'", "'none'"].includes(source)),
                `${name} must not weaken the self-only, no-inline script policy`);
        }
    }
    const sources = directives.find((part) => part.startsWith("frame-ancestors "))?.split(/\s+/).slice(1);
    assert.ok(sources?.length && sources.every((source) =>
        /^[a-z][a-z\d+.-]*:\/\/(?:[a-z\d.-]+|\[[a-f\d:]+\])(?::\d+)?$/i.test(source)),
        "frame-ancestors must name explicit origins");
    assert.match(index.body, /<script\b(?=[^>]*\btype=["']module["'])(?=[^>]*\bsrc=["'](?:\.\/)?app\.mjs["'])[^>]*>\s*<\/script>/i);
    assert.doesNotMatch(index.body, /<script\b(?![^>]*\bsrc\s*=)[^>]*>/i);
    assert.match(index.body, /<link\b(?=[^>]*\brel=["']stylesheet["'])(?=[^>]*\bhref=["'](?:\.\/)?styles\.css["'])[^>]*>/i);

    for (const path of ["app.mjs", "status.mjs", "styles.css", "api/snapshot"]) {
        const resource = await fetchResource(path);
        assert.equal(resource.status, 200, path);
        if (path.endsWith(".mjs")) {
            assert.match(resource.headers["content-type"], /^(?:text|application)\/javascript\b/i);
            if (path === "app.mjs") assert.match(resource.body, /\bimport\b\s*(?:[^;'"]*\bfrom\s*)?["']\.\/status\.mjs["']/);
        } else if (path === "styles.css") {
            assert.match(resource.headers["content-type"], /^text\/css\b/i);
        } else {
            assert.match(resource.headers["content-type"], /^application\/json\b/i);
            const { generatedAt } = JSON.parse(resource.body);
            assert.equal(typeof generatedAt, "string");
            assert.ok(Number.isFinite(Date.parse(generatedAt)));
        }
    }

    const wrongHost = await read(new URL("api/snapshot", page), { Host: "invalid.example" });
    assert.equal(wrongHost.status, 403);
    assert.doesNotMatch(wrongHost.body, /"generatedAt"/);
    const wrongPort = page.port === "1" ? "2" : "1";
    const wrongPortHost = await read(new URL("api/snapshot", page), { Host: `127.0.0.1:${wrongPort}` });
    assert.equal(wrongPortHost.status, 403);
    assert.doesNotMatch(wrongPortHost.body, /"generatedAt"/);
    const wrongToken = page.pathname.includes("AAAAAAAAAAAAAAAAAAAAAA") ? "BBBBBBBBBBBBBBBBBBBBBA" : "AAAAAAAAAAAAAAAAAAAAAA";
    const scopedRejection = await fetchResource(`/t/${wrongToken}/api/snapshot`);
    assert.equal(scopedRejection.status, 404);
    assert.doesNotMatch(scopedRejection.body, /"generatedAt"/);

    await close();
    closed = true;
    await assert.rejects(() => fetchResource(""), { code: "ECONNREFUSED" });

    const restarted = await startServer();
    t.after(() => restarted.close());
    const restartedPath = new URL(restarted.url).pathname;
    assert.ok(/^\/t\/[A-Za-z0-9_-]{22}\/$/.test(restartedPath), "expected a token-scoped path on restart");
    assert.ok(page.pathname.split("/")[2] !== restartedPath.split("/")[2], "each start must issue a fresh token");
});
