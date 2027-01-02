import * as fsPromises from "node:fs/promises";
import { join } from "node:path";

/** The tracker factory protocol's stages, in order; an index into this list is a stage's position. */
export const FACTORY_STAGES = [
    "intake", "baseline", "spec", "design", "design review", "reference tests", "reference review",
    "task loop", "integration test", "acceptance", "deliver", "retrospective", "ready for review",
];

/** The stage shown whenever no status file or no stage line can be read. */
const UNAVAILABLE = Object.freeze({ available: false, label: "Stage unavailable" });

/** A `Stage:` line, plain or bold, optionally as a list item. */
const STAGE_LINE = /^\s*(?:[-*]\s*)?(?:\*\*)?Stage(?:\*\*)?\s*:\s*(?:\*\*)?\s*(.+?)\s*$/i;

/** A level-one Markdown heading. */
const H1 = /^#\s+(.+?)\s*$/;

/**
 * Find the protocol stage a free-text value starts with.
 * The longest stage wins, so "design review" is not read as "design"; the stage must end at a
 * word boundary, so "designer" is not "design".
 * @param {string} value the stage text as written in the status file
 * @returns {number} the FACTORY_STAGES index, or -1 when the value names no stage
 */
function stageIndex(value) {
    const normalized = value.toLowerCase().replace(/[-_]/g, " ").replace(/\s+/g, " ").trim();
    let best = -1;
    FACTORY_STAGES.forEach((stage, index) => {
        if (normalized.startsWith(stage) && !/[a-z0-9]/.test(normalized.charAt(stage.length))
            && (best < 0 || stage.length > FACTORY_STAGES[best].length)) best = index;
    });
    return best;
}

/**
 * Read the stage from a factory status file's text.
 * The first `Stage:` line wins; without one, the first H1 counts only when it names a protocol stage.
 * @param {string} text the status file's content
 * @returns {{label: string, index: number}|null} null when the text names no stage
 */
export function parseStage(text) {
    const lines = String(text ?? "").split(/\r?\n/);
    for (const line of lines) {
        const match = STAGE_LINE.exec(line);
        if (match) {
            const label = match[1].replaceAll("**", "").trim();
            if (label) return { label, index: stageIndex(label) };
        }
    }
    const heading = lines.map((line) => H1.exec(line)).find(Boolean);
    if (!heading) return null;
    const label = heading[1].replaceAll("**", "").trim();
    const index = stageIndex(label);
    return index >= 0 ? { label, index } : null;
}

/**
 * Find the newest `<cwd>/.factory-work/<job>/status.md` by modification time.
 * @returns {Promise<{path: string, job: string}|null>} null when there is none
 */
async function newestJobStatus(cwd, fs) {
    let entries;
    try {
        entries = await fs.readdir(join(cwd, ".factory-work"), { withFileTypes: true });
    } catch {
        return null;
    }
    let newest = null;
    for (const entry of entries.filter((item) => item.isDirectory())) {
        const path = join(cwd, ".factory-work", entry.name, "status.md");
        try {
            const { mtimeMs } = await fs.stat(path);
            if (!newest || mtimeMs > newest.mtimeMs) newest = { path, job: entry.name, mtimeMs };
        } catch {
            // A job directory without a status file is not a candidate.
        }
    }
    return newest && { path: newest.path, job: newest.job };
}

/**
 * Read a factory session's current stage from the status file under its working directory.
 * Looks at the newest `<cwd>/.factory-work/<job>/status.md`, else `<cwd>/status.md`. The working
 * directory is trusted as given (no git verification). Never throws.
 * @param {string|null|undefined} cwd the session's working directory
 * @param {{fs?: object}} [options] `fs` is a `node:fs/promises`-compatible module, for tests
 * @returns {Promise<{available: true, label: string, index: number, job: string|null}
 *     |{available: false, label: string}>}
 */
export async function readFactoryStage(cwd, { fs = fsPromises } = {}) {
    if (typeof cwd !== "string" || cwd === "") return { ...UNAVAILABLE };
    try {
        const file = await newestJobStatus(cwd, fs) ?? { path: join(cwd, "status.md"), job: null };
        const stage = parseStage(await fs.readFile(file.path, "utf8"));
        return stage ? { available: true, ...stage, job: file.job } : { ...UNAVAILABLE };
    } catch {
        return { ...UNAVAILABLE };
    }
}
