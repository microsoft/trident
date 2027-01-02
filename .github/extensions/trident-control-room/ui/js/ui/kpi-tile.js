// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/kpi-tile.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { part, root, statusColors, statusIcons, text, word } from "./shared.js";

export function KpiTile(props = {}) {
  const { label, value, status, delta, comparison, unit, href, missingLabel, iconLabel, lowerIsBetter } = props;
  const state = status ? word("status_badge", status) : null;
  const readable = text(value != null && props.formatValue ? props.formatValue(value) : value);
  return h(href ? "a" : "div", root("kpi-tile", props, "stat", { href }), state ?
    h("span", { ...part("icon"), title: iconLabel ?? state.title, role: "img",
      "aria-label": iconLabel ?? state.text, vars: statusColors(status) },
      Icon({ name: Object.hasOwn(statusIcons, status) ? statusIcons[status] : "info", size: 16 })) : null,
  h("span", { ...part("label"), title: typeof label === "string" ? label : undefined }, label),
  value == null && missingLabel ? h("span", part("no-data"), missingLabel) :
    h("strong", { ...part("value"), "data-zero": value === 0 || undefined,
      title: readable === "" ? undefined : unit ? `${readable} ${unit}` : String(readable) }, readable,
      unit ? h("span", part("unit"), ` ${unit}`) : null),
  Number.isFinite(delta) && delta !== 0 ? h("span", { ...part("delta"), "data-positive": lowerIsBetter ? delta < 0 : delta > 0 },
    comparison ? `${delta > 0 ? "▲" : "▼"} ${Math.abs(delta)} ${comparison}` :
      delta > 0 ? `+${delta}` : `−${Math.abs(delta)}`) : null);
}
