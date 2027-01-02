// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/factory.js @ 6c8ed97.
// Adapted: the factory page shows a tracker factory (a factory supervisor session) with the tabs
// Overview, Members and Timeline; Magrathea's tasks, reviews and Gantt timeline need data the
// tracker does not have, so the timeline is an event feed of the factory's start and members.

import { factoryList, factoryState, factoryStateLabel, memberStateLabel, stageSteps, timelineEntries }
  from "../lib/factory-model.js";
import { href } from "../lib/router.js";
import { h } from "../lib/vdom.js";
import { Card } from "../ui/card.js";
import { Chip } from "../ui/chip.js";
import { DataTable } from "../ui/data-table.js";
import { EmptyState } from "../ui/empty-state.js";
import { ErrorState } from "../ui/error-state.js";
import { EventFeed } from "../ui/event-feed.js";
import { Cluster, Grid, Page, Stack } from "../ui/layout.js";
import { Link } from "../ui/link.js";
import { PageHeader } from "../ui/page-header.js";
import { RelativeTime } from "../ui/relative-time.js";
import { Skeleton } from "../ui/skeleton.js";
import { StageStepper } from "../ui/stage-stepper.js";
import { StatusBadge } from "../ui/status-badge.js";
import { Tabs } from "../ui/tabs.js";

/** The page's tabs; the first is shown when the route names no tab or an unknown one. */
const tabIds = ["overview", "members", "timeline"];

/** Magrathea status-badge value per member agent state. */
const memberBadge = { working: "running", running: "running", completed: "cancelled", failed: "failed", idle: "waiting" };

/** One fact of the facts grid, as Magrathea's factory facts. */
const fact = (label, value) => h("div", null, h("dt", null, label), h("dd", null, value));

/** The stage stepper, or "Stage unavailable" when the factory's status file could not be read. */
function stage(factory, now) {
  const steps = stageSteps(factory.stage);
  return steps.length
    ? StageStepper({ stages: steps, status: factoryState(factory), statusLabel: factoryStateLabel(factory),
      lastAt: factory.lastActivityAt, now })
    : h("p", null, `${factory.stage.label} · ${factoryStateLabel(factory)}`);
}

/** The Overview tab: stage and facts. */
function overviewTab(factory, now) {
  return Stack({ gap: 3 }, stage(factory, now),
    h("dl", { class: "tracker-agent-facts" }, Grid({ cols: { sm: 1, md: 2, lg: 4 }, gap: 2 },
      fact("Stage", factory.stage.label),
      fact("Members", String(factory.members.length)),
      fact("Started", RelativeTime({ at: factory.createdAt, now })),
      fact("Last activity", RelativeTime({ at: factory.lastActivityAt, now })))),
    factory.row ? Cluster({ gap: 2 }, Link({ label: "Open supervisor session", href: href("session", { key: factory.row.key }),
      variant: "button" })) : null);
}

/** The Members tab: one row per member agent the supervisor started. */
function membersTab(factory) {
  return DataTable({ label: "Members", rowKey: member => member.toolCallId ?? member.agentName, rows: factory.members,
    empty: "This factory has started no member agents yet.", columns: [
      { id: "name", label: "Agent", primary: true, render: member => member.displayName || member.agentName },
      { id: "role", label: "Role", render: member => member.agentName },
      { id: "state", label: "State", render: member => StatusBadge({ status: memberBadge[member.state] ?? "waiting",
        label: memberStateLabel(member.state) }) },
    ] });
}

/**
 * The factory page: header, stage and the Overview, Members and Timeline tabs.
 * @param {{state: object, actions: object}} props the store state (snapshot, failed, now, location
 *     with params.key and params.tab) and the page actions (refresh)
 * @returns {object} vnode
 */
export function FactoryView({ state, actions }) {
  const { snapshot, failed, now } = state;
  const params = state.location?.params ?? {};
  if (!snapshot) {
    return Page({ template: "T3" }, PageHeader({ title: "Factory" }),
      failed ? ErrorState({ thing: "the factory", reason: "The Control Room service did not answer.", onRetry: actions.refresh })
        : Skeleton({ shape: "card", rows: 3 }));
  }
  const factory = factoryList(snapshot).find(entry => entry.key === params.key);
  if (!factory) {
    return Page({ template: "T3" }, PageHeader({ title: "Factory" }),
      EmptyState({ message: "This factory is not in the Control Room's list.",
        action: Link({ label: "All factories", href: href("factories") }) }));
  }
  const tab = tabIds.includes(params.tab) ? params.tab : "overview";
  const panels = { overview: () => overviewTab(factory, now), members: () => membersTab(factory),
    timeline: () => EventFeed({ events: timelineEntries(factory), now }) };
  const titles = { overview: "Overview", members: "Members", timeline: "Timeline" };
  return Page({ template: "T3" }, Stack({ gap: 3 },
    Card({ variant: "status", tone: factoryState(factory) }, Stack({ gap: 2 },
      PageHeader({ overline: "Factory", title: factory.title }),
      Cluster({ gap: 1 }, StatusBadge({ status: factoryState(factory), label: factoryStateLabel(factory) }),
        factory.branch ? Chip({ label: factory.branch }) : null, Chip({ label: factory.supervisor ?? "factory" })))),
    Tabs({ label: "Factory sections", current: tab, items: tabIds.map(id => ({ id, label: titles[id],
      href: href("factory-tab", { key: factory.key, tab: id }), count: id === "members" ? factory.members.length : undefined })) }),
    h("section", { role: "tabpanel", "aria-label": titles[tab] }, Stack({ gap: 2 }, h("h2", null, titles[tab]), panels[tab]()))));
}
