// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/browse-metrics.js @ 6c8ed97.
// Adapted: the Overview counts and the factory view model come from the tracker snapshot's
// sessions, factories and sources instead of Magrathea's factory metrics.

import { kpis, stateLabel } from "./tracker-model.js";

/**
 * The tracker factory protocol's stages, in order; a factory stage's `index` points into it.
 * Mirrors FACTORY_STAGES in service/factory-stage.mjs, which the browser cannot import.
 */
export const FACTORY_STAGES = [
  "intake", "baseline", "spec", "design", "design review", "reference tests", "reference review",
  "task loop", "integration test", "acceptance", "deliver", "retrospective", "ready for review",
];

/** The stage of a factory whose status file could not be read. */
const UNAVAILABLE = Object.freeze({ available: false, label: "Stage unavailable" });

/** Magrathea status-badge value per factory state; a closed factory is never "delivered". */
const badgeStatus = {
  working: "running", "needs-input": "needs_you", queued: "queued", open: "waiting", closed: "cancelled",
};

/**
 * The Overview KPI counts. Stale rows, stale factories and stale or incomplete sources never count.
 * @param {object} snapshot `{sessions, factories, sources}`
 * @returns {{working: number, needsInput: number, open: number, cloud: number, factories: number,
 *     sourcesHealthy: number, sourcesTotal: number}}
 */
export function overviewKpis(snapshot) {
  const factories = (snapshot?.factories ?? []).filter(factory => factory?.stale !== true && factory.state !== "closed");
  const sources = snapshot?.sources ?? [];
  return {
    ...kpis(snapshot?.sessions),
    factories: factories.length,
    sourcesHealthy: sources.filter(source => source?.stale !== true && source?.complete === true).length,
    sourcesTotal: sources.length,
  };
}

/**
 * The snapshot's factories, each joined to its session row; missing fields are taken from the
 * row, and a missing stage reads "Stage unavailable".
 * @param {object} snapshot `{sessions, factories}`
 * @returns {object[]} factories with `title`, `branch`, `members`, `stage`, `createdAt`, `closedAt`
 *     and `row` (the session row, or undefined)
 */
export function factoryList(snapshot) {
  const sessions = snapshot?.sessions ?? [];
  return (snapshot?.factories ?? []).map(factory => {
    const row = sessions.find(candidate => candidate?.key === factory.sessionKey);
    return {
      ...factory,
      title: factory.title || row?.title || factory.sessionKey,
      branch: factory.branch ?? row?.branch,
      members: Array.isArray(factory.members) ? factory.members : row?.agent?.members ?? [],
      stage: factory.stage ?? UNAVAILABLE,
      createdAt: factory.createdAt ?? row?.createdAt ?? row?.startedAt,
      lastActivityAt: factory.lastActivityAt ?? row?.lastActivityAt,
      closedAt: row?.closedAt,
      row,
    };
  });
}

/**
 * The Magrathea status-badge value for a factory; a stale factory is "stalled".
 * @param {object} factory
 * @returns {string}
 */
export function factoryState(factory) {
  if (factory?.stale === true) return "stalled";
  return Object.hasOwn(badgeStatus, factory?.state) ? badgeStatus[factory.state] : "waiting";
}

/**
 * The readable state of a factory, with the tracker's state words ("Closed", never "Delivered").
 * @param {object} factory
 * @returns {string}
 */
export function factoryStateLabel(factory) {
  return factory?.stale === true ? "Stale" : stateLabel(factory?.state);
}

/**
 * The readable state of a member agent ("working", "completed", "failed", ...), capitalised.
 * @param {string} state
 * @returns {string}
 */
export function memberStateLabel(state) {
  return typeof state === "string" && state ? state.charAt(0).toUpperCase() + state.slice(1).replace(/-/g, " ") : "Unknown";
}

/**
 * The stage stepper's segments: stages before the current one are done, the rest not started.
 * @param {object} stage the factory's stage, `{available, label, index}`
 * @returns {{stage: string, state: string}[]} empty when the stage is unavailable or unknown
 */
export function stageSteps(stage) {
  if (stage?.available !== true || !Number.isInteger(stage.index) || stage.index < 0) return [];
  return FACTORY_STAGES.map((name, index) => ({
    stage: name, state: index < stage.index ? "done" : index === stage.index ? "current" : "pending",
  }));
}

/**
 * Timeline entries for a factory: its start, one per member agent, and its latest activity.
 * Members carry no times of their own, so they sit between the start and the latest activity.
 * @param {object} factory an entry from factoryList()
 * @returns {{id: string, text: string, at?: string, severity: string, kindLabel: string}[]}
 */
export function timelineEntries(factory) {
  const members = (factory?.members ?? []).map((member, index) => ({
    id: `member:${member.toolCallId ?? index}`,
    text: `${member.displayName || member.agentName} · ${memberStateLabel(member.state)}`,
    severity: member.state === "failed" ? "error" : member.state === "completed" ? "success" : "info",
    kindLabel: "Member agent",
  }));
  return [
    factory?.createdAt ? { id: "start", text: "Factory started", at: factory.createdAt, severity: "info", kindLabel: "Start" } : null,
    ...members,
    factory?.lastActivityAt ? { id: "activity", text: "Last activity", at: factory.lastActivityAt, severity: "notice",
      kindLabel: "Activity" } : null,
  ].filter(Boolean);
}
