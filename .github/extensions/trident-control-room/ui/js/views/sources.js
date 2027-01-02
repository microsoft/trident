// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/views/settings.js @ 6c8ed97.
// Adapted: the tracker's Sources page lists each data source as a card (Magrathea's stacked
// section layout) with its condition, fix hint, poll interval and declared capabilities.

import { h } from "../lib/vdom.js";
import { Card } from "../ui/card.js";
import { EmptyState } from "../ui/empty-state.js";
import { Page, Stack } from "../ui/layout.js";
import { PageHeader } from "../ui/page-header.js";
import { RelativeTime } from "../ui/relative-time.js";

/** Display names of the declared capabilities, in display order; only these fields are read. */
const capabilityLabels = [
  ["list", "Lists sessions"],
  ["get", "Reads one session"],
  ["agentMetadata", "Agent metadata"],
  ["liveness", "Liveness"],
  ["scopeAuthority", "Decides repository scope"],
  ["readEvents", "Transcripts"],
  ["createSession", "Creates sessions"],
];

/**
 * The source's status: the provider's own condition when it reported one, else derived from
 * the registry's health fields.
 * @param {object} source a snapshot source
 * @returns {string} the status text
 */
function sourceStatus(source) {
  if (typeof source.condition?.status === "string") return source.condition.status;
  if (source.stale) return "stale";
  if (source.unreadable > 0) return "unreadable";
  return source.fetchedAt ? "ok" : "not read yet";
}

/**
 * The poll interval as people read it.
 * @param {number|null} intervalMs the registry's interval, null for refresh-only sources
 * @returns {string} for example "Polls every 45 seconds"
 */
function interval(intervalMs) {
  if (!(intervalMs > 0)) return "Read on refresh only";
  const seconds = Math.round(intervalMs / 1000);
  return seconds >= 120 && seconds % 60 === 0 ? `Polls every ${seconds / 60} minutes`
    : `Polls every ${seconds} ${seconds === 1 ? "second" : "seconds"}`;
}

/**
 * One labelled line of a source card.
 * @param {string} label the term
 * @param {...object|string} value the description
 * @returns {object} vnode
 */
function row(label, ...value) {
  return h("div", { class: "tracker-source-row" }, h("dt", {}, label), h("dd", {}, ...value));
}

/**
 * One source's card. Only whitelisted fields are rendered, so an account or other provider
 * detail on the source object never reaches the page.
 * @param {object} source a snapshot source
 * @param {number} now current time, epoch milliseconds
 * @returns {object} vnode
 */
function SourceCard(source, now) {
  const capabilities = source.capabilities ?? {};
  const declared = capabilityLabels.filter(([field]) => Boolean(capabilities[field])).map(([, label]) => label);
  if (capabilities.scopeAuthority === false) declared.push("Enrichment only");
  const hint = typeof source.condition?.hint === "string" && source.condition.hint ? source.condition.hint : null;
  return Card({ key: source.id, title: source.label },
    h("dl", { class: "tracker-source" },
      row("Status", sourceStatus(source)),
      hint ? row("How to fix", hint) : null,
      row("Last read", source.fetchedAt ? RelativeTime({ at: source.fetchedAt, now }) : "not read yet"),
      row("Refresh", interval(source.intervalMs)),
      row("Capabilities", declared.length ? declared.join(", ") : "None declared")));
}

/**
 * The Sources page: one card per data source in the snapshot.
 * @param {{state: {now: number, snapshot: object|null}}} props
 * @returns {object} vnode
 */
export function SourcesView({ state }) {
  const sources = state.snapshot?.sources ?? [];
  const page = Page({ template: "T1" },
    PageHeader({ title: "Sources", subtitle: "Where the Control Room reads sessions from, and how each source is doing." }),
    sources.length
      ? Stack({ gap: 3 }, sources.map(source => SourceCard(source, state.now)))
      : EmptyState({ message: state.snapshot ? "No sources are configured." : "Loading sources…" }));
  return { ...page, props: { ...page.props, class: `${page.props.class} tracker-sources-page` } };
}
