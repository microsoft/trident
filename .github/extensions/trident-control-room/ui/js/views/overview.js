// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/views/overview.js @ 6c8ed97.
// Adapted: the tiles count tracker sessions, factories and sources (Magrathea's statusTiles),
// "Needs input" lists sessions waiting for the user (its needsYou), and "Running now" lists active
// factories (its runningNow).

import { factoryList, factoryState, factoryStateLabel, overviewKpis } from "../lib/factory-model.js";
import { href } from "../lib/router.js";
import { stateLabel } from "../lib/tracker-model.js";
import { h } from "../lib/vdom.js";
import { Card } from "../ui/card.js";
import { Chip } from "../ui/chip.js";
import { EmptyState } from "../ui/empty-state.js";
import { ErrorState } from "../ui/error-state.js";
import { KpiTile } from "../ui/kpi-tile.js";
import { Cluster, Grid, Page, Split, Stack } from "../ui/layout.js";
import { Link } from "../ui/link.js";
import { PageHeader } from "../ui/page-header.js";
import { RelativeTime } from "../ui/relative-time.js";
import { Skeleton } from "../ui/skeleton.js";
import { StatusBadge } from "../ui/status-badge.js";

/** How far back "Closed in the last 24 h" looks. */
const closedWindowMs = 24 * 60 * 60 * 1000;

/** Full-width factory sections share the same responsive card columns. */
const factoryGridCols = { sm: 1, md: 2, lg: 3 };

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

/** The six status tiles, each with Magrathea's round status icon. */
function tiles(snapshot) {
  const counts = overviewKpis(snapshot);
  return Grid({ cols: { sm: 2, md: 3, lg: 6 }, gap: 2 },
    KpiTile({ label: "Working", value: counts.working, status: "running", href: href("agents") }),
    KpiTile({ label: "Needs input", value: counts.needsInput, status: "needs_you", href: href("agents") }),
    KpiTile({ label: "Open", value: counts.open, status: "waiting", href: href("agents") }),
    KpiTile({ label: "Factories active", value: counts.factories, status: "running", href: href("factories") }),
    KpiTile({ label: "Cloud tasks", value: counts.cloud, status: "queued", href: href("agents") }),
    KpiTile({ label: "Sources", value: counts.sourcesHealthy, unit: `of ${counts.sourcesTotal}`,
      status: counts.sourcesHealthy === counts.sourcesTotal ? "running" : "stalled" }));
}

/** Render decisions in the main column; callers supply at least one fresh waiting row. */
function needsInput(waiting, now) {
  return Stack({ gap: 2 }, h("h2", null, "Needs input"),
    h("p", null, plural(waiting.length, "open decision", "open decisions")),
    waiting.map(row => Card({ key: row.key, variant: "status", tone: "needs_you" },
      Stack({ gap: 1 }, Link({ label: row.title || row.key, href: href("session", { key: row.key }), variant: "title" }),
        Cluster({ gap: 1 }, StatusBadge({ status: "needs_you", label: stateLabel(row.state) }),
          row.branch ? Chip({ label: row.branch }) : null, RelativeTime({ at: row.lastActivityAt, now }))))));
}

/** One factory card for "Running now" and "Closed in the last 24 h". */
function factoryCard(factory, now) {
  return Card({ key: factory.key, variant: "status", tone: factoryState(factory) },
    Stack({ gap: 1 }, Link({ label: factory.title, href: href("factory", { key: factory.key }), variant: "title" }),
      Cluster({ gap: 1 }, StatusBadge({ status: factoryState(factory), label: factoryStateLabel(factory) }),
        Chip({ label: factory.stage.label }), RelativeTime({ at: factory.lastActivityAt, now }))));
}

/** Active factories stack in the aside and use a responsive grid at full width. */
function runningNow(factories, now, fullWidth) {
  const cards = factories.filter(factory => factory.stale !== true && factory.state !== "closed")
    .map(factory => factoryCard(factory, now));
  return Stack({ gap: 2 }, h("h2", null, "Running now"),
    cards.length ? (fullWidth ? Grid({ cols: factoryGridCols, gap: 2 }, cards) : cards)
      : EmptyState({ message: "No factories are running right now." }));
}

/** Factories closed within the last 24 hours, by their last activity. */
function recentlyClosed(factories, now) {
  const closed = factories.filter(factory => factory.state === "closed"
    && now - Date.parse(factory.closedAt ?? factory.lastActivityAt) <= closedWindowMs);
  return closed.length ? Stack({ gap: 2 }, h("h2", null, "Closed in the last 24 h"),
    Grid({ cols: factoryGridCols, gap: 2 }, closed.map(factory => factoryCard(factory, now)))) : null;
}

/**
 * The Overview page: status tiles, what needs the user and which factories are running.
 * @param {{state: object, actions: object}} props the store state and the page actions
 * @returns {object} vnode
 */
export function OverviewView({ state, actions }) {
  const { snapshot, failed, now } = state;
  const header = PageHeader({ title: "Overview" });
  if (!snapshot) {
    return Page({ template: "T2" }, header,
      failed ? ErrorState({ thing: "the overview", reason: "The Control Room service did not answer.", onRetry: actions.refresh })
        : Skeleton({ shape: "card", rows: 3 }));
  }
  const factories = factoryList(snapshot);
  const waiting = (snapshot.sessions ?? []).filter(row => row?.stale !== true && row.state === "needs-input");
  const hasWaiting = waiting.length > 0;
  const running = runningNow(factories, now, !hasWaiting);
  return Page({ template: "T2" }, Stack({ gap: 4 }, header, tiles(snapshot),
    hasWaiting ? Split({ variant: "main-aside" }, needsInput(waiting, now), running)
      : [h("p", null, "Nothing needs your input"), running],
    recentlyClosed(factories, now)));
}
