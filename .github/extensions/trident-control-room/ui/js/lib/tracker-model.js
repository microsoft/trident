// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Pure helpers that turn snapshot rows into what the views show. They read only the row's
// fields and its capabilities, never which provider supplied it, so every source is treated alike.

import { relativeTime } from "./format.js";

/** Readable labels for the tracker's row states. */
const stateLabels = {
  working: "Working", "needs-input": "Needs input", queued: "Queued", open: "Open",
  closed: "Closed", "never-started": "Never started",
};

/**
 * The label of a row's state.
 * @param {string} state
 * @returns {string}
 */
export function stateLabel(state) {
  return Object.hasOwn(stateLabels, state) ? stateLabels[state] : "Unknown";
}

/** The newest valid time among `lastActivityAt` and, failing that, the sources' fetch times. */
function lastSeen(row) {
  const activity = Date.parse(row.lastActivityAt ?? "");
  if (Number.isFinite(activity)) return activity;
  const fetched = (row.sources ?? []).map(source => Date.parse(source?.fetchedAt ?? "")).filter(Number.isFinite);
  return fetched.length ? Math.max(...fetched) : NaN;
}

/**
 * The status line of a row: its state label, or "last seen <state> · <when>" for a stale row,
 * because a stale row's state is only what was last observed.
 * @param {object} row snapshot row
 * @param {number} [now] epoch milliseconds
 * @returns {string}
 */
export function rowStatus(row, now = Date.now()) {
  const label = stateLabel(row?.state);
  if (row?.stale !== true) return label;
  const at = lastSeen(row);
  const when = Number.isFinite(at) ? relativeTime(new Date(at).toISOString(), now) : "";
  return `last seen ${label.toLowerCase()} · ${when || "unknown time"}`;
}

/**
 * The controls a row offers, decided by its capabilities only.
 * @param {object} row snapshot row
 * @returns {Set<"show-transcript"|"hide-transcript"|"open-in-cloud">}
 */
export function rowControls(row) {
  const capabilities = row?.capabilities ?? {};
  const controls = new Set();
  if (capabilities.transcript === "hidden") controls.add("show-transcript");
  if (capabilities.transcript === "shown") controls.add("hide-transcript");
  if (capabilities.openInCloud === true) controls.add("open-in-cloud");
  return controls;
}

/**
 * The Session page tabs. The Transcript tab exists only after the user selected Show and only
 * when the row's transcript can be read.
 * @param {object} row snapshot row
 * @param {boolean} shown whether the user selected Show transcript
 * @returns {string[]}
 */
export function sessionTabs(row, shown) {
  const available = row?.capabilities?.transcript === "hidden" || row?.capabilities?.transcript === "shown";
  return shown && available ? ["transcript", "details", "sources"] : ["details", "sources"];
}

/**
 * The Agents page KPIs over fresh rows; stale rows are not counted as current work.
 * @param {object[]} rows snapshot rows
 * @returns {{working: number, needsInput: number, open: number, cloud: number}}
 */
export function kpis(rows) {
  const fresh = (rows ?? []).filter(row => row?.stale !== true);
  const count = test => fresh.filter(test).length;
  return {
    working: count(row => row.state === "working"),
    needsInput: count(row => row.state === "needs-input"),
    open: count(row => row.state === "open"),
    cloud: count(row => Boolean(row.cloud)),
  };
}
