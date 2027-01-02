// AC-1: every vendored or adapted UI file carries the Magrathea provenance header, and daisyUI
// is vendored byte-for-byte with its LICENSE, SHA256SUMS and VERSIONS.txt.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import fs from "node:fs/promises";
import { basename, join, relative, sep } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const UI = fileURLToPath(new URL("../../ui/", import.meta.url));
const COPYRIGHT = "Copyright (c) Microsoft Corporation.";
const LICENSE = "Licensed under the MIT License.";
const DERIVED = /Derived from the Magrathea panel, crates\/magrathea-panel\/assets\/\S+ @ 6c8ed97\./;
/** SHA256 of Magrathea's vendored daisyui.css (its own SHA256SUMS), so "unchanged" is checked. */
const UPSTREAM_DAISYUI_SHA256 = "cbec01eb0974b1bfde4b4a2ecae475781a2e041682303c9ca0e540dec2994c8c";

/** List regular files under `dir` recursively; a missing directory yields no files. */
async function walk(dir) {
    let entries;
    try {
        entries = await fs.readdir(dir, { withFileTypes: true });
    } catch (error) {
        if (error.code === "ENOENT") return [];
        throw error;
    }
    const files = [];
    for (const entry of entries) {
        const path = join(dir, entry.name);
        if (entry.isDirectory()) files.push(...await walk(path));
        else if (entry.isFile()) files.push(path);
    }
    return files;
}

const posix = (path) => relative(UI, path).split(sep).join("/");

test("vendored and adapted UI files carry the Magrathea provenance header", async () => {
    const js = await walk(join(UI, "js"));
    const css = await walk(join(UI, "css"));
    const brand = (await walk(join(UI, "brand"))).filter((path) => path.endsWith(".svg"));
    const relJs = js.map(posix);
    assert.ok(relJs.includes("js/main.js"), `ui/js/main.js exists (found ${JSON.stringify(relJs)})`);
    assert.ok(css.length > 0, "ui/css holds the vendored Magrathea stylesheets");
    assert.ok(brand.length > 0, "ui/brand holds the vendored Magrathea brand marks");

    // Tracker-own modules are not derived from Magrathea and carry no "Derived" line.
    const derived = [...js, ...css, ...brand, join(UI, "index.html")]
        .filter((path) => !basename(path).startsWith("tracker-"));
    const missing = [];
    for (const path of derived) {
        const text = (await fs.readFile(path, "utf8")).replace(/\r\n/g, "\n");
        // An SVG may start with its XML declaration; the header follows it.
        const head = text.replace(/^\uFEFF?<\?xml[^>]*\?>\s*/, "").slice(0, 600);
        if (!head.includes(COPYRIGHT) || !head.includes(LICENSE) || !DERIVED.test(head)) missing.push(posix(path));
    }
    assert.deepEqual(missing, [], "files without the provenance header near their start");
});

test("daisyUI is vendored unchanged and verified by its SHA256SUMS", async () => {
    const dir = join(UI, "vendor", "daisyui");
    for (const name of ["daisyui.css", "LICENSE", "SHA256SUMS", "VERSIONS.txt"]) {
        await fs.access(join(dir, name)).catch(() => assert.fail(`ui/vendor/daisyui/${name} exists`));
    }
    const sums = (await fs.readFile(join(dir, "SHA256SUMS"), "utf8"))
        .split(/\r?\n/).filter(Boolean).map((line) => /^([0-9a-f]{64}) [ *]?(.+)$/.exec(line.trim()));
    assert.ok(sums.every(Boolean), "every SHA256SUMS line is `<sha256>  <file>`");
    const listed = new Map(sums.map(([, hash, name]) => [name, hash]));
    assert.ok(listed.has("daisyui.css") && listed.has("LICENSE"), "SHA256SUMS lists daisyui.css and LICENSE");
    for (const [name, hash] of listed) {
        const actual = createHash("sha256").update(await fs.readFile(join(dir, name))).digest("hex");
        assert.equal(actual, hash, `ui/vendor/daisyui/${name} matches SHA256SUMS`);
    }
    assert.equal(listed.get("daisyui.css"), UPSTREAM_DAISYUI_SHA256, "daisyui.css is Magrathea's copy, unchanged");
});
