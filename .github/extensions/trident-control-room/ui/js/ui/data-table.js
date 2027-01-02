// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/data-table.js @ 6c8ed97.
// Adapted: no paging; the tracker's tables are short, so every row renders and there are no
// page controls.

import { h } from "../lib/vdom.js";
import { Button } from "./button.js";
import { EmptyState } from "./empty-state.js";
import { asList, part, root, text } from "./shared.js";
import { Skeleton } from "./skeleton.js";

/** A cell's readable text, for its tooltip; hidden labels and tooltips do not count. */
function content(node) {
  if (typeof node === "string") return node;
  if (!node?.children || node.props["aria-hidden"] || node.props.role === "tooltip") return "";
  return node.children.map(content).join("");
}

function* nestedRows(rows, childrenFor, depth = 0) {
  for (const row of rows) {
    yield { row, depth };
    if (childrenFor) yield* nestedRows(asList(childrenFor(row)), childrenFor, depth + 1);
  }
}

/**
 * Magrathea's data table: a sticky header, one row per item, and on narrow screens a compact
 * card per row with the first four columns.
 * @param {object} props `{label, columns: [{id, label, primary?, numeric?, render?}], rows, rowKey?,
 *     sort?, onSort?, selected?, menu?, loading?, empty?, childrenFor?, compactDetails?}`
 * @returns {object} vnode
 */
export function DataTable(props = {}) {
  const { label, rowKey = row => row.id, sort, onSort, selected,
    menu, loading, empty = "No results.", childrenFor, compactDetails } = props;
  const columns = asList(props.columns);
  const rows = asList(props.rows);
  const ordered = [...columns.filter(column => column.primary), ...columns.filter(column => !column.primary)];
  const body = loading ? Array.from({ length: 5 }, (_, index) => h("tr", { key: index, role: "row" },
    h("td", { colspan: ordered.length + Number(Boolean(menu)), role: "cell" }, Skeleton({ shape: "table" })))) :
    rows.length ? Array.from(nestedRows(rows, childrenFor), ({ row, depth }) => {
      const id = rowKey(row);
      const active = Array.isArray(selected) ? selected.includes(id) : selected === id;
      return h("tr", { key: id, role: "row", "data-selected": active || undefined, "data-nested": depth > 0 || undefined,
        "data-compact-details": Boolean(compactDetails) || undefined }, ordered.map((column, index) => {
        const value = column.render ? column.render(row) : row[column.id];
        const attributes = { key: column.id, ...part("cell"), "data-numeric": column.numeric || undefined,
          "data-primary": column.primary || undefined, "data-compact": (column.compact ?? index < 4) || undefined,
          "data-compact-subline": column.compactSubline || undefined,
          title: content(value) || undefined };
        return h(column.primary ? "th" : "td", { ...attributes, role: column.primary ? "rowheader" : "cell",
          scope: column.primary ? "row" : undefined },
          !column.primary ? h("span", { ...part("label"), "aria-hidden": "true" }, column.label) : null,
          h("div", part("value"), value?.type ? value : text(value)));
      }), menu ? h("td", { ...part("menu"), role: "cell" }, menu(row)) : null,
      compactDetails ? h("td", { ...part("compact-details"), role: "cell",
        colspan: ordered.length + Number(Boolean(menu)) }, compactDetails(row)) : null);
    }) : h("tr", { role: "row" }, h("td", { colspan: ordered.length + Number(Boolean(menu)), role: "cell" },
      EmptyState({ message: empty })));
  return h("div", root("data-table", props), h("div", part("scroller"),
    h("table", { class: "table", role: "table", "aria-label": label, "aria-busy": Boolean(loading) },
      h("thead", { role: "rowgroup" }, h("tr", { role: "row" }, ordered.map(column => {
        const direction = sort?.id === column.id ? sort.direction : "none";
        const next = direction === "ascending" ? "descending" : "ascending";
        return h("th", { key: column.id, role: "columnheader", scope: "col", "data-numeric": column.numeric || undefined,
          "aria-sort": column.sortable && direction !== "none" ? direction : undefined },
        column.sortable ? Button({ label: column.label, size: "sm", variant: "ghost",
          icon: direction === "ascending" ? "chevron-right" : direction === "descending" ? "chevron-down" : undefined,
          "aria-label": `Show rows in ${next} order by ${column.label}`, onClick: () => onSort?.(column.id, next) }) :
          column.heading ?? column.label);
      }), menu ? h("th", { role: "columnheader", scope: "col", "aria-label": "Actions" }) : null)),
    h("tbody", { role: "rowgroup" }, body))));
}
