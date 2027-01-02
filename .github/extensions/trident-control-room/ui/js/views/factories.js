// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/views/factories.js @ 6c8ed97.
// Adapted: one table of the tracker's factories with a single status filter; no search, sorting or
// paging, and a closed factory reads "Closed" because the tracker cannot see whether it delivered.

import { factoryList, factoryState, factoryStateLabel } from "../lib/factory-model.js";
import { href } from "../lib/router.js";
import { h } from "../lib/vdom.js";
import { Chip } from "../ui/chip.js";
import { DataTable } from "../ui/data-table.js";
import { EmptyState } from "../ui/empty-state.js";
import { ErrorState } from "../ui/error-state.js";
import { Field } from "../ui/field.js";
import { Cluster, Page, Stack } from "../ui/layout.js";
import { Link } from "../ui/link.js";
import { PageHeader } from "../ui/page-header.js";
import { RelativeTime } from "../ui/relative-time.js";
import { Select } from "../ui/select.js";
import { Skeleton } from "../ui/skeleton.js";
import { StatusBadge } from "../ui/status-badge.js";

/** The status filter's choices, in Magrathea's status order. */
const statusOptions = [
  { value: "", label: "All statuses" },
  { value: "working", label: "Working" },
  { value: "needs-input", label: "Needs input" },
  { value: "queued", label: "Queued" },
  { value: "open", label: "Open" },
  { value: "closed", label: "Closed" },
  { value: "stale", label: "Stale" },
];

/** Whether a factory passes the status filter; "stale" selects stale factories of any state. */
function matches(factory, status) {
  if (!status) return true;
  return status === "stale" ? factory.stale === true : factory.stale !== true && factory.state === status;
}

/** The table's columns, as Magrathea's factory list. */
function columns(now) {
  return [
    { id: "title", label: "Name", primary: true,
      render: factory => Link({ label: factory.title, href: href("factory", { key: factory.key }), variant: "title" }) },
    { id: "status", label: "Status",
      render: factory => StatusBadge({ status: factoryState(factory), label: factoryStateLabel(factory) }) },
    { id: "stage", label: "Stage", render: factory => factory.stage.label },
    { id: "branch", label: "Branch", render: factory => factory.branch ? Chip({ label: factory.branch }) : "—" },
    { id: "members", label: "Members", numeric: true, render: factory => String(factory.members.length) },
    { id: "activity", label: "Last activity", render: factory => RelativeTime({ at: factory.lastActivityAt, now }) },
    { id: "started", label: "Started", render: factory => RelativeTime({ at: factory.createdAt, now }) },
  ];
}

/**
 * The Factories page: every factory supervisor session with its status and stage.
 * @param {{state: object, actions: object}} props the store state (snapshot, failed, now, filters)
 *     and the page actions (filter, refresh)
 * @returns {object} vnode
 */
export function FactoriesView({ state, actions }) {
  const { snapshot, failed, now } = state;
  const filters = state.filters ?? {};
  const header = PageHeader({ title: "Factories",
    subtitle: "Each factory turns one request into a reviewed, tested change." });
  if (!snapshot) {
    return Page({ template: "T1" }, header,
      failed ? ErrorState({ thing: "the factories", reason: "The Control Room service did not answer.", onRetry: actions.refresh })
        : Skeleton({ shape: "table" }));
  }
  const factories = factoryList(snapshot);
  const visible = factories.filter(factory => matches(factory, filters.factoryStatus));
  const count = `${visible.length} ${visible.length === 1 ? "factory" : "factories"}`;
  return Page({ template: "T1" }, Stack({ gap: 3 }, header,
    Cluster({ gap: 2, align: "end" }, Field({ id: "factories-status", label: "Status" },
      Select({ id: "factories-status", value: filters.factoryStatus ?? "", options: statusOptions,
        onChange: value => actions.filter?.("factoryStatus", value) }))),
    h("p", null, count),
    factories.length === 0 ? EmptyState({ message: "No factories yet. A factory appears when a factory supervisor session starts." })
      : DataTable({ label: "Factories", columns: columns(now), rows: visible, rowKey: factory => factory.key,
        empty: "No factories match this status." })));
}
