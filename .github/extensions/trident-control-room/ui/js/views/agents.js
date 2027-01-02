// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/agents-layout.js @ 6c8ed97.
// Adapted: tracker rows instead of Magrathea agents. Every control comes from the row's
// capabilities and every label from the row's fields, never from which source supplied it.

import { href } from "../lib/router.js";
import { kpis, rowControls, rowStatus, stateLabel } from "../lib/tracker-model.js";
import { h } from "../lib/vdom.js";
import { Button } from "../ui/button.js";
import { Card } from "../ui/card.js";
import { Chip } from "../ui/chip.js";
import { Drawer } from "../ui/drawer.js";
import { EmptyState } from "../ui/empty-state.js";
import { ErrorState } from "../ui/error-state.js";
import { Field } from "../ui/field.js";
import { KpiTile } from "../ui/kpi-tile.js";
import { Cluster, Grid, Page, Stack } from "../ui/layout.js";
import { Link } from "../ui/link.js";
import { LiveDot } from "../ui/live-dot.js";
import { PageHeader } from "../ui/page-header.js";
import { RelativeTime } from "../ui/relative-time.js";
import { RoleAvatar } from "../ui/role-avatar.js";
import { Select } from "../ui/select.js";
import { Skeleton } from "../ui/skeleton.js";
import { StatusBadge } from "../ui/status-badge.js";

/** Display order of the state groups. */
const stateOrder = ["needs-input", "working", "queued", "open", "never-started", "closed"];

/** Magrathea status-badge vocabulary for each tracker state. */
const badgeStatus = {
  working: "running", "needs-input": "needs_you", queued: "queued", open: "waiting", closed: "delivered",
};

/**
 * The status badge value for a row; a stale row is "stalled" because its state is not current.
 * @param {object} row
 * @returns {string}
 */
export function badgeFor(row) {
  if (row.stale === true) return "stalled";
  return badgeStatus[row.state] ?? "unknown";
}

/** "Local" or "Cloud", from the row's own cloud field. */
export const originOf = row => row.cloud ? "Cloud" : "Local";

/** A row's display title; the reduced view blanks titles, so fall back to the short key. */
export const titleOf = row => row.title || `Session ${String(row.key ?? "").slice(0, 8)}`;

/**
 * The labels of the sources a row was seen in, looked up in the snapshot's source list.
 * @param {object} row
 * @param {object[]} sources snapshot sources
 * @returns {string[]}
 */
export const sourceLabels = (row, sources) => (row.sources ?? [])
  .map(source => sources.find(({ id }) => id === source.id)?.label ?? source.id);

function sourceHealth(source) {
  if (source.stale) return "stale";
  if (source.unreadable > 0) return "unreadable";
  return "ok";
}

/** One chip per source: label · health · when, and "enrich only" for non-authoritative sources. */
function SourceStrip({ sources, now }) {
  return Cluster({ gap: 2 }, sources.map(source => Chip({
    key: source.id,
    label: [source.label, source.condition?.status ?? sourceHealth(source),
      source.fetchedAt ? RelativeTime({ at: source.fetchedAt, now }) : "not read yet",
      source.capabilities?.scopeAuthority === false ? "enrich only" : null]
      .filter(Boolean).flatMap((part, index) => index ? [" · ", part] : [part]),
  })));
}

function Filters({ rows, sources, filters, onFilter }) {
  const unique = values => [...new Set(values.filter(Boolean))].sort();
  const select = (id, label, values, format = value => value) => Field({ id: `agents-${id}`, label },
    Select({ id: `agents-${id}`, value: filters[id] ?? "",
      options: [{ value: "", label: "All" }, ...values.map(value => ({ value, label: format(value) }))],
      onChange: value => onFilter(id, value) }));
  // Magrathea's toolbar(): a responsive grid, so each select fills its column instead of collapsing.
  const toolbar = Grid({ cols: { sm: 1, md: 3, lg: 5 }, gap: 2 },
    select("origin", "Origin", ["Local", "Cloud"]),
    select("state", "State", unique(rows.map(row => row.state)), stateLabel),
    select("source", "Source", unique(rows.flatMap(row => sourceLabels(row, sources)))),
    select("branch", "Branch", unique(rows.map(row => row.branch))),
    Field({ id: "agents-group-by", label: "Group by" },
      Select({ id: "agents-group-by", value: filters.groupBy ?? "state",
        options: [{ value: "none", label: "None" }, { value: "state", label: "State" }],
        onChange: value => onFilter("groupBy", value) })));
  return { ...toolbar, props: { ...toolbar.props, class: `${toolbar.props.class} tracker-agents-filters` } };
}

function matches(row, filters, sources) {
  return (!filters.origin || originOf(row) === filters.origin)
    && (!filters.state || row.state === filters.state)
    && (!filters.source || sourceLabels(row, sources).includes(filters.source))
    && (!filters.branch || row.branch === filters.branch);
}

/** A labelled fact in a definition list; absent values leave no label behind. */
const fact = (label, value) => value == null || value === "" ? null
  : [h("dt", null, label), h("dd", null, value)];

/**
 * The row facts shown in the drawer and on the Session page.
 * @param {{row: object, sources: object[], now: number}} props
 * @returns {object} vnode
 */
export function RowFacts({ row, sources, now }) {
  return h("dl", { class: "tracker-facts" },
    fact("Origin", originOf(row)),
    fact("Branch", row.branch),
    fact("Seen in", sourceLabels(row, sources).join(", ")),
    fact("Started", row.startedAt ? RelativeTime({ at: row.startedAt, now }) : null),
    fact("Last activity", row.lastActivityAt ? RelativeTime({ at: row.lastActivityAt, now }) : null));
}

/**
 * The on-demand detail of a cloud row, as the store fetched it (`detail = {key, body}`). A
 * condition other than "ok" (for example a rate limit) is shown instead of the attempts.
 * `failed` marks a fetch that rejected or answered 5xx.
 * @param {{row: object, detail: ?{key: string, body: ?object, failed?: boolean}}} props
 * @returns {?object} vnode, or null for a row without cloud detail
 */
function DetailFacts({ row, detail }) {
  if (!row.cloud) return null;
  if (detail?.key !== row.key) return h("p", null, "Loading details…");
  if (detail.failed) return h("p", null, "Couldn't load details");
  if (!detail.body) return h("p", null, "Details unavailable");
  const { attempts = [], condition } = detail.body;
  if (condition && condition.status !== "ok") {
    return h("dl", { class: "tracker-facts" }, fact("Details", condition.status), fact("Hint", condition.hint));
  }
  return h("dl", { class: "tracker-facts" },
    fact("Attempts", attempts.length),
    fact("Latest branch", attempts.at(-1)?.branch));
}

/** Treat blank identity fields as absent without rewriting the supplied display text. */
const suppliedText = value => typeof value === "string" && value.trim() ? value : null;

/**
 * One session as Magrathea's agents-layout row(): a full-width status card with a coloured left
 * border and four columns (identity, facts, times, actions). Clicking the card outside a control
 * opens the details drawer, as in Magrathea.
 */
function AgentRow({ row, sources, now, onSelect }) {
  const controls = rowControls(row);
  const status = badgeFor(row);
  const name = suppliedText(row.agent?.current) ?? "Copilot";
  const model = suppliedText(row.model);
  const card = Card({ key: `agent:${row.key}`, variant: "status", tone: status },
    Grid({ cols: { sm: 1, md: 2, lg: 4 }, gap: 3 },
      h("div", { class: "tracker-agent-identity" },
        Cluster({ gap: 2 }, row.state === "working" && !row.stale ? LiveDot({ status }) : null,
          StatusBadge({ status, label: rowStatus(row, now) })),
        RoleAvatar({ name, showName: true }),
        model ? h("div", { "data-part": "model" }, model) : null,
        h("div", { "data-part": "origin" }, originOf(row))),
      h("dl", { class: "tracker-agent-facts" },
        fact("Title", Link({ label: titleOf(row), href: href("session", { key: row.key }) })),
        fact("Branch", row.branch),
        fact("Seen in", sourceLabels(row, sources).join(", "))),
      h("dl", { class: "tracker-agent-facts" },
        fact("Started", row.startedAt ? RelativeTime({ at: row.startedAt, now }) : null),
        fact("Last activity", row.lastActivityAt ? RelativeTime({ at: row.lastActivityAt, now }) : null)),
      Cluster({ gap: 2 },
        Button({ label: "View details", size: "sm", "aria-haspopup": "dialog", onClick: () => onSelect(row.key) }),
        controls.has("open-in-cloud")
          ? Link({ label: "Open on GitHub", href: row.cloud.htmlUrl, variant: "button", external: true })
          : Link({ label: "Open session", href: href("session", { key: row.key }), variant: "button" }))));
  return { ...card, props: { ...card.props, class: `${card.props.class} tracker-agent-card`, onClick: event => {
    if (!event.target.closest("a, button, summary, input, [role=button], [tabindex]") &&
        !event.currentTarget.ownerDocument.defaultView.getSelection?.()?.toString()) onSelect(row.key);
  } } };
}

/** "1 session" / "N sessions", as Magrathea's counter. */
const sessionCount = n => `${n} ${n === 1 ? "session" : "sessions"}`;

function groups(rows) {
  const byState = new Map();
  for (const row of rows) {
    const state = stateOrder.includes(row.state) ? row.state : "unknown";
    byState.set(state, [...(byState.get(state) ?? []), row]);
  }
  return [...stateOrder, "unknown"].filter(state => byState.has(state)).map(state => [state, byState.get(state)]);
}

/**
 * The Agents page.
 * @param {object} props
 * @param {object} props.state store state: snapshot, failed, now, filters, selected, detail
 * @param {object} props.actions store actions: filter, select, refresh
 * @param {boolean} [props.reduced] reduced view: no New session action, as it cannot post
 * @returns {object} vnode
 */
export function AgentsView({ state, actions, reduced }) {
  const { snapshot, failed, now, filters, selected, detail } = state;
  const rows = snapshot?.sessions ?? [];
  const sources = snapshot?.sources ?? [];
  const slug = rows.find(row => row?.repository?.slug)?.repository.slug ?? "this repository";
  const header = PageHeader({ title: "Agents",
    subtitle: `Sessions created in ${slug}, local and cloud, with their honest state.`,
    actions: reduced ? null : Link({ label: "New session", href: href("new-session"), variant: "button" }) });
  if (!snapshot) {
    return Page({ template: "T6" }, header,
      failed ? ErrorState({ thing: "the agents", reason: "The Control Room service did not answer.", onRetry: actions.refresh })
        : Skeleton({ shape: "card", rows: 3 }));
  }
  const counts = kpis(rows);
  const visible = rows.filter(row => matches(row, filters, sources));
  const open = rows.find(row => row.key === selected);
  const renderRow = row => AgentRow({ row, sources, now, onSelect: actions.select });
  const cards = filters.groupBy === "none" ? visible.map(renderRow)
    : groups(visible).flatMap(([group, members]) => [
      h("h2", { key: `group:${group}` }, `${stateLabel(group)} · ${sessionCount(members.length)}`),
      ...members.map(renderRow),
    ]);
  // As Magrathea's agentPage(): KPI tiles with its round status icons, then the
  // count line and one column of cards with optional state headings.
  const page = Page({ template: "T6" }, Stack({ gap: 3 }, header,
    Filters({ rows, sources, filters, onFilter: actions.filter }),
    SourceStrip({ sources, now }),
    Grid({ cols: { sm: 2, md: 4 }, gap: 2 },
      KpiTile({ label: "Working", value: counts.working, status: "running" }),
      KpiTile({ label: "Needs input", value: counts.needsInput, status: "needs_you" }),
      KpiTile({ label: "Open (idle)", value: counts.open, status: "waiting" }),
      KpiTile({ label: "Cloud tasks", value: counts.cloud, status: "queued" })),
    visible.length === 0 ? EmptyState({ message: rows.length ? "No sessions match these filters." : "No sessions yet." })
      : h("div", { class: "tracker-agent-list" }, h("p", null, sessionCount(visible.length)), cards)),
    Drawer({ title: open ? titleOf(open) : "", open: Boolean(open), onClose: () => actions.select(null) },
      open ? Stack({ gap: 3 }, StatusBadge({ status: badgeFor(open), label: rowStatus(open, now) }),
        RowFacts({ row: open, sources, now }),
        DetailFacts({ row: open, detail }),
        Link({ label: "Open session", href: href("session", { key: open.key }), variant: "button" })) : null));
  return { ...page, props: { ...page.props, class: `${page.props.class} tracker-agents-page` } };
}
