// AC-1: every file under ui/ is reachable from the page entry
// (index.html -> app.mjs -> js/main.js), license and notice files excepted.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import { basename, dirname, join, relative, resolve, sep } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const UI = fileURLToPath(new URL("../../ui/", import.meta.url));

/** List regular files under `dir` recursively. */
async function walk(dir) {
    const files = [];
    for (const entry of await fs.readdir(dir, { withFileTypes: true })) {
        const path = join(dir, entry.name);
        if (entry.isDirectory()) files.push(...await walk(path));
        else if (entry.isFile()) files.push(path);
    }
    return files;
}

const posix = (path) => relative(UI, path).split(sep).join("/");
/** License and notice files are shipped alongside, not loaded by the page. */
const exempt = (path) => ["LICENSE", "SHA256SUMS"].includes(basename(path)) || path.endsWith(".txt");

/** Resolve a page or module reference to a file under ui/, or null for fragments and external URLs. */
function target(reference, baseDir) {
    const ref = reference.trim().replace(/[?#].*$/, "");
    if (!ref || /^[a-z][a-z0-9+.-]*:/i.test(reference.trim()) || reference.trim().startsWith("#")
        || reference.trim().startsWith("//")) return null;
    const path = resolve(baseDir, ref);
    return path.startsWith(UI) ? path : null;
}

/** References a file makes, by kind: HTML attributes, JS imports, CSS @import/url(). */
function references(path, text) {
    const found = [];
    const add = (regex, group = 1) => { for (const match of text.matchAll(regex)) found.push(match[group]); };
    if (path.endsWith(".html")) {
        add(/\b(?:src|href)\s*=\s*"([^"]*)"/g);
        add(/\b(?:src|href)\s*=\s*'([^']*)'/g);
    } else if (/\.m?js$/.test(path)) {
        add(/\bimport\s+[^"'`;]*?\bfrom\s*(["'])([^"']+)\1/g, 2);
        add(/\bexport\s+[^"'`;]*?\bfrom\s*(["'])([^"']+)\1/g, 2);
        add(/\bimport\s*(["'])([^"']+)\1/g, 2);
        add(/\bimport\s*\(\s*(["'`])([^"'`]+)\1\s*\)/g, 2);
    } else if (path.endsWith(".css")) {
        add(/@import\s+(["'])([^"']+)\1/g, 2);
        add(/url\(\s*(["']?)([^"')]+)\1\s*\)/g, 2);
    }
    return found;
}

/** JS modules may build markup that names page assets (for example the brand mark) as strings. */
function assetStrings(text) {
    return [...text.matchAll(/(["'`])([\w./-]+\.(?:svg|png|css|json))\1/g)].map((match) => match[2]);
}

test("the page entry chain is index.html -> app.mjs -> js/main.js", async () => {
    const index = await fs.readFile(join(UI, "index.html"), "utf8");
    assert.match(index, /<script\b[^>]*type="module"[^>]*src="app\.mjs"/);
    const app = await fs.readFile(join(UI, "app.mjs"), "utf8");
    assert.match(app, /\bimport\s*(?:[^"';]*from\s*)?["']\.\/js\/main\.js["']/, "app.mjs imports ./js/main.js");
});

test("every ui/ file is reachable from index.html", async () => {
    const all = (await walk(UI)).filter((path) => !exempt(path));
    const reached = new Set();
    const queue = [join(UI, "index.html")];
    while (queue.length) {
        const path = queue.pop();
        if (reached.has(path)) continue;
        reached.add(path);
        let text;
        try {
            text = await fs.readFile(path, "utf8");
        } catch {
            continue; // A dangling reference is not this test's concern; reachability is.
        }
        const refs = references(path, text).map((ref) => target(ref, dirname(path)));
        if (/\.m?js$/.test(path)) {
            // Asset strings in modules resolve against the page (ui/) or the module itself.
            for (const asset of assetStrings(text)) refs.push(target(asset, UI), target(asset, dirname(path)));
        }
        queue.push(...refs.filter(Boolean));
    }
    assert.ok(reached.has(join(UI, "js", "main.js")), "js/main.js is reached from index.html");
    const unreached = all.filter((path) => !reached.has(path)).map(posix);
    assert.deepEqual(unreached, [], "ui/ files not reachable from index.html");
});
