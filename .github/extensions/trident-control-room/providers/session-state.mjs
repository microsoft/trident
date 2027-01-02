// Session-state provider: reads Copilot session directories (`workspace.yaml`, `events.jsonl`,
// `inuse.<pid>.lock`) under a root and derives each session's state and agent metadata.
// It never logs file content.

import { readdir, readFile, stat } from "node:fs/promises";
import { join } from "node:path";

import { PROVIDER_CONTRACT } from "./contract.mjs";

/** Session ids are used as directory names, so only this safe shape is accepted. */
const SESSION_ID_PATTERN = /^[A-Za-z0-9-]+$/;

/** Lock file a running session process holds, with its pid. */
const LOCK_PATTERN = /^inuse\.(\d+)\.lock$/;

/** Longest title kept from a session's name. */
const TITLE_MAX = 80;

/** Default idle time after which a session without a live process counts as closed. */
const DEFAULT_IDLE_MS = 30 * 60 * 1000;

/** Event types that start a new segment of a session's life; state uses the last segment. */
const SEGMENT_STARTS = new Set(["session.start", "session.resume"]);

/** Event types that mark a session as ended. */
const CLOSE_MARKERS = new Set(["session.shutdown", "abort"]);

/** `client_name` values mapped to a session origin; anything else is "copilot". */
const ORIGINS = { "github/cli": "copilot-cli", "github/autopilot": "copilot-app" };

/**
 * Default liveness probe: signal 0 checks that a process exists without affecting it.
 * @param {number} pid process id
 * @returns {boolean} true when the process exists
 */
function defaultIsProcessAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    // EPERM means the process exists but belongs to someone else.
    return error.code === "EPERM";
  }
}

/**
 * Parses a scalar written after `key:` on one line (plain, single- or double-quoted).
 * @param {string} raw the text after the colon, trimmed
 * @returns {string} the value
 */
function parseInlineScalar(raw) {
  if (raw.length >= 2 && raw.startsWith('"') && raw.endsWith('"')) {
    try {
      return JSON.parse(raw);
    } catch {
      return raw.slice(1, -1);
    }
  }
  if (raw.length >= 2 && raw.startsWith("'") && raw.endsWith("'")) {
    return raw.slice(1, -1).replaceAll("''", "'");
  }
  return raw;
}

/**
 * Minimal reader for the top-level `key: value` pairs of `workspace.yaml`. Supports plain and
 * quoted scalars and `|` / `>` block scalars; it is not a general YAML parser, and ignores
 * nested structures.
 * @param {string} text file content (LF or CRLF)
 * @returns {Record<string, string>} the top-level values
 */
function parseWorkspaceYaml(text) {
  const lines = text.split(/\r?\n/);
  const result = {};
  for (let i = 0; i < lines.length; i++) {
    const match = /^([A-Za-z_][\w-]*):(?:\s+(.*))?$/.exec(lines[i]);
    if (!match) {
      continue;
    }
    const [, key, rest = ""] = match;
    const raw = rest.trim();
    const block = /^([|>])[+-]?$/.exec(raw);
    if (!block) {
      result[key] = parseInlineScalar(raw);
      continue;
    }
    // Block scalar: the following indented (or blank) lines, with the common indent removed.
    const body = [];
    while (i + 1 < lines.length && (lines[i + 1].trim() === "" || /^\s/.test(lines[i + 1]))) {
      body.push(lines[++i]);
    }
    while (body.length > 0 && body[body.length - 1].trim() === "") {
      body.pop();
    }
    const indent = Math.min(
      ...body.filter((line) => line.trim() !== "").map((line) => line.length - line.trimStart().length),
    );
    const stripped = body.map((line) => line.slice(Number.isFinite(indent) ? indent : 0));
    result[key] = block[1] === "|" ? stripped.join("\n") : stripped.join(" ");
  }
  return result;
}

/**
 * Parses `events.jsonl` into line-indexed events.
 * @param {string} text file content (LF or CRLF)
 * @returns {{events: {seq: number, event: object}[], lines: number, malformed: number}}
 *   parsed events with their 0-based line index, the line count and the unparsable line count
 */
function parseEvents(text) {
  const lines = text.split(/\r?\n/);
  if (lines.length > 0 && lines[lines.length - 1] === "") {
    lines.pop();
  }
  const events = [];
  let malformed = 0;
  lines.forEach((line, seq) => {
    try {
      const event = JSON.parse(line);
      if (event !== null && typeof event === "object" && typeof event.type === "string") {
        events.push({ seq, event });
        return;
      }
    } catch {
      // Counted below; the line still advances seq.
    }
    malformed++;
  });
  return { events, lines: lines.length, malformed };
}

/**
 * Reads a file as UTF-8, or returns null when it does not exist or cannot be read.
 * @param {string} path file path
 * @returns {Promise<string|null>} the content
 */
async function readOptional(path) {
  try {
    return await readFile(path, "utf8");
  } catch {
    return null;
  }
}

/** Reuses only a successful file projection whose size and modification time still match. */
async function readStamped(cache, sessionId, path, project) {
  let stamp;
  try {
    stamp = await stat(path);
  } catch {
    cache.delete(sessionId);
    return undefined;
  }
  const { mtimeMs, size } = stamp;
  const previous = cache.get(sessionId);
  if (previous?.mtimeMs === mtimeMs && previous.size === size) {
    return previous.value;
  }
  cache.delete(sessionId);
  const text = await readOptional(path);
  if (text === null) {
    return undefined;
  }
  const value = project(text, sessionId);
  cache.set(sessionId, { mtimeMs, size, value });
  return value;
}

/** Projects display metadata from a workspace whose ID agrees with its directory ref. */
function summarizeWorkspace(text, sessionId) {
  const workspace = parseWorkspaceYaml(text);
  if (workspace.id !== sessionId) {
    return null;
  }
  const firstNameLine = (workspace.name ?? "").split("\n").find((line) => line.trim() !== "");
  return {
    repositorySlug: workspace.repository || null,
    origin: ORIGINS[workspace.client_name] ?? "copilot",
    title: firstNameLine ? firstNameLine.trim().slice(0, TITLE_MAX) : sessionId,
    branch: workspace.branch ?? null,
    cwd: workspace.cwd ?? null,
    createdAt: workspace.created_at ?? null,
    updatedAt: workspace.updated_at ?? null,
  };
}

/**
 * Derives the agent metadata of a session from its events.
 * @param {object[]} events all parsed events, in order
 * @returns {object|null} `{current, isFactoryRoot, members}`, or null without subagent events
 */
function deriveAgent(events) {
  let current = null;
  let seen = false;
  const members = new Map();
  const memberStates = {
    "subagent.started": "running",
    "subagent.completed": "completed",
    "subagent.failed": "failed",
  };
  for (const event of events) {
    const data = event.data ?? {};
    if (event.type === "subagent.selected") {
      seen = true;
      // Only a top-level selection names the session's agent; one inside a subagent does not.
      if (event.agentId === undefined && typeof data.agentName === "string") {
        current = data.agentName;
      }
    } else if (Object.hasOwn(memberStates, event.type) && typeof data.toolCallId === "string") {
      seen = true;
      const previous = members.get(data.toolCallId);
      members.set(data.toolCallId, {
        toolCallId: data.toolCallId,
        agentName: typeof data.agentName === "string" ? data.agentName : previous?.agentName ?? null,
        displayName: typeof data.agentDisplayName === "string"
          ? data.agentDisplayName
          : previous?.displayName ?? null,
        state: memberStates[event.type],
      });
    }
  }
  if (!seen) {
    return null;
  }
  return {
    current,
    isFactoryRoot: current !== null && current.endsWith("supervisor"),
    members: [...members.values()],
  };
}

/**
 * Whether the segment has a request still waiting for its `*.completed` event.
 * @param {object[]} segment events after the last session start or resume
 * @returns {boolean} true when input is pending
 */
function hasPendingInput(segment) {
  const pending = new Set();
  for (const event of segment) {
    const kind = /^(permission|user_input)\.(requested|completed)$/.exec(event.type);
    const requestId = event.data?.requestId;
    if (!kind || requestId === undefined) {
      continue;
    }
    const key = `${kind[1]}:${requestId}`;
    if (kind[2] === "requested") {
      pending.add(key);
    } else {
      pending.delete(key);
    }
  }
  return pending.size > 0;
}

/**
 * Whether the segment has an unfinished turn or tool call.
 * @param {object[]} segment events after the last session start or resume
 * @returns {boolean} true when work is in progress
 */
function hasOpenWork(segment) {
  const turns = new Set();
  const tools = new Set();
  for (const event of segment) {
    const data = event.data ?? {};
    // Turn ids restart per agent, so a turn is identified by agent and turn id together.
    const turnKey = `${event.agentId ?? ""}:${data.turnId}`;
    if (event.type === "assistant.turn_start") {
      turns.add(turnKey);
    } else if (event.type === "assistant.turn_end") {
      turns.delete(turnKey);
    } else if (event.type === "tool.execution_start") {
      tools.add(data.toolCallId);
    } else if (event.type === "tool.execution_complete") {
      tools.delete(data.toolCallId);
    }
  }
  return turns.size > 0 || tools.size > 0;
}

/** Keeps timestamp scalars without retaining arbitrary event objects. */
function eventTimestamp(event) {
  const timestamp = event?.timestamp;
  return typeof timestamp === "string" || typeof timestamp === "number" ? timestamp : null;
}

/** Reduces an event log to metadata; neither raw events nor transcript text enter the cache. */
function summarizeEvents(text) {
  const parsed = parseEvents(text);
  const events = parsed.events.map((entry) => entry.event);
  const segmentStart = events.findLastIndex((event) => SEGMENT_STARTS.has(event.type));
  const segment = events.slice(Math.max(segmentStart, 0));
  const marker = segment.findLast((event) => CLOSE_MARKERS.has(event.type));
  return {
    unreadable: parsed.malformed > 0,
    lastActivityAt: eventTimestamp(events.at(-1)),
    closedByMarker: marker !== undefined,
    markerAt: eventTimestamp(marker),
    pendingInput: hasPendingInput(segment),
    openWork: hasOpenWork(segment),
    agent: deriveAgent(events),
  };
}

/**
 * Creates the session-state provider over a directory of session directories.
 * @param {object} options
 * @param {string} options.root directory holding one directory per session
 * @param {() => number} [options.now] clock in epoch ms
 * @param {(pid: number) => boolean} [options.isProcessAlive] liveness probe for lock-file pids
 * @param {number} [options.idleMs] idle time after which a session without a live process is closed
 * @returns {object} a provider following the `tracker/provider@1` contract
 */
export function createSessionStateProvider({
  root,
  now = Date.now,
  isProcessAlive = defaultIsProcessAlive,
  idleMs = DEFAULT_IDLE_MS,
}) {
  const shownTranscripts = new Set();
  /** Independent metadata stamps let a workspace rewrite reuse unchanged event facts. */
  const workspaces = new Map();
  const eventSummaries = new Map();

  /**
   * Materializes metadata and fresh liveness only after workspace admission.
   * @param {string} sessionId directory name under root
   * @param {string|null} wanted normalized repo slug, or null for an unscoped read
   * @returns {Promise<{record: object|null, unreadable: boolean}>}
   */
  async function loadSession(sessionId, wanted = null) {
    const dir = join(root, sessionId);
    const workspace = await readStamped(workspaces, sessionId, join(dir, "workspace.yaml"), summarizeWorkspace);
    if (!workspace || (wanted !== null && workspace.repositorySlug?.toLowerCase() !== wanted)) {
      return { record: null, unreadable: workspace === null };
    }
    const facts = (await readStamped(eventSummaries, sessionId, join(dir, "events.jsonl"), summarizeEvents)) ?? {};

    let entries = [];
    try {
      entries = await readdir(dir);
    } catch {
      // Without a listing there are no lock files, so the session has no live process.
    }
    const live = entries.some((name) => {
      const lock = LOCK_PATTERN.exec(name);
      return lock !== null && isProcessAlive(Number(lock[1]));
    });

    const lastActivityAt = facts.lastActivityAt ?? workspace.updatedAt;
    const nowMs = now();
    let state;
    let closedAt = null;
    if (live) {
      state = facts.pendingInput ? "needs-input" : facts.openWork ? "working" : "open";
    } else {
      // Without a live process, open turns and pending input are stale and ignored.
      const lastMs = Date.parse(lastActivityAt);
      if (facts.closedByMarker) {
        state = "closed";
        closedAt = facts.markerAt ?? lastActivityAt;
      } else if (Number.isFinite(lastMs) && nowMs - lastMs >= idleMs) {
        state = "closed";
        closedAt = lastActivityAt;
      } else {
        state = "unknown";
      }
    }

    const record = {
      sessionId,
      repository: workspace.repositorySlug ? { slug: workspace.repositorySlug } : null,
      origin: workspace.origin,
      title: workspace.title,
      branch: workspace.branch,
      cwd: workspace.cwd,
      state,
      local: {
        liveness: live ? "process-open" : "no-process",
        observedAt: new Date(nowMs).toISOString(),
      },
      createdAt: workspace.createdAt,
      lastActivityAt,
      closedAt,
      agent: structuredClone(facts.agent ?? null),
    };
    return { record, unreadable: facts.unreadable ?? false };
  }

  return {
    id: "session-state",
    label: "Local session state",
    contract: PROVIDER_CONTRACT,
    capabilities: {
      list: true,
      get: true,
      readEvents: "content",
      agentMetadata: true,
      liveness: true,
      scopeAuthority: true,
      createSession: false,
    },

    /** No-op: the registry owns timers. */
    start() {},

    /** No-op: the provider holds no resources. */
    stop() {},

    /**
     * Lists the sessions under root, optionally only those of one repository.
     * @param {{repo?: string}} [options] repository slug such as `microsoft/trident`
     * @returns {Promise<{complete: boolean, sessions: object[], condition: {unreadable: number}}>}
     */
    async listSessions({ repo } = {}) {
      let dirents;
      try {
        dirents = await readdir(root, { withFileTypes: true });
      } catch {
        return { complete: false, sessions: [], condition: { unreadable: 0 } };
      }
      const ids = new Set(dirents.filter((dirent) => dirent.isDirectory()).map((dirent) => dirent.name));
      for (const cache of [workspaces, eventSummaries]) {
        for (const id of cache.keys()) {
          if (!ids.has(id)) {
            cache.delete(id);
          }
        }
      }
      const wanted = repo === undefined ? null : repo.toLowerCase();
      const sessions = [];
      let unreadable = 0;
      for (const id of ids) {
        const { record, unreadable: bad } = await loadSession(id, wanted);
        if (bad) {
          unreadable++;
        }
        if (record !== null) {
          sessions.push(record);
        }
      }
      return { complete: true, sessions, condition: { unreadable } };
    },

    /**
     * Returns one session's record.
     * @param {string} sessionId session id
     * @returns {Promise<object|null>} the record, or null for an unknown, invalid or malformed session
     */
    async getSession(sessionId) {
      if (typeof sessionId !== "string" || !SESSION_ID_PATTERN.test(sessionId)) {
        return null;
      }
      return (await loadSession(sessionId)).record;
    },

    /**
     * Rechecks the current identity before transcript access, without consulting the cache or log.
     * @param {string} ref directory name under root
     * @returns {Promise<{sessionId: string, repository: {slug: string}}|null>} current scope proof
     */
    async getWorkspaceIdentity(ref) {
      if (typeof ref !== "string" || !SESSION_ID_PATTERN.test(ref)) {
        return null;
      }
      const text = await readOptional(join(root, ref, "workspace.yaml"));
      const workspace = text === null ? null : summarizeWorkspace(text, ref);
      return workspace?.repositorySlug
        ? { sessionId: ref, repository: { slug: workspace.repositorySlug } }
        : null;
    },

    /**
     * Reads a session's events from a line offset, only while its transcript is shown.
     * @param {string} sessionId session id
     * @param {{after?: number}} [options] first 0-based line index to return
     * @returns {Promise<{entries: object[], next: number}>} entries and the offset to read from next
     */
    async readEvents(sessionId, { after = 0 } = {}) {
      if (!shownTranscripts.has(sessionId) || !SESSION_ID_PATTERN.test(sessionId)) {
        return { entries: [], next: after };
      }
      const text = await readOptional(join(root, sessionId, "events.jsonl"));
      if (text === null) {
        return { entries: [], next: after };
      }
      const parsed = parseEvents(text);
      const entries = parsed.events
        .filter(({ seq }) => seq >= after)
        .map(({ seq, event }) => ({
          seq,
          type: event.type,
          timestamp: event.timestamp ?? null,
          agentId: event.agentId ?? null,
          data: event.data ?? null,
        }));
      return { entries, next: parsed.lines };
    },

    /**
     * Show/Hide switch for a session's transcript; readEvents returns nothing while hidden.
     * @param {string} sessionId session id
     * @param {boolean} shown whether the transcript is shown
     */
    setTranscriptShown(sessionId, shown) {
      if (shown) {
        shownTranscripts.add(sessionId);
      } else {
        shownTranscripts.delete(sessionId);
      }
    },
  };
}
