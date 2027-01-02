// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/icons.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { root } from "./shared.js";

const paths = {
  search: "M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z",
  check: "m4 12 5 5L20 6", close: "m6 6 12 12M18 6 6 18", minus: "M5 12h14", plus: "M12 5v14M5 12h14",
  play: "m8 4 12 8-12 8z", clock: "M12 7v5l4 2m6-2a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z",
  warning: "M12 8v5m0 4h.01M2 20 12 3l10 17Z", info: "M12 11v6m0-10h.01m10 5a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z",
  inbox: "M3 12l3-8h12l3 8v8H3zM3 12h5l2 3h4l2-3h5", menu: "M4 6h16M4 12h16M4 18h16",
  "chevron-down": "m6 9 6 6 6-6", "chevron-right": "m9 6 6 6-6 6", "chevron-left": "m15 6-6 6 6 6",
  "external-link": "M13 4h7v7m0-7-9 9m7 0v7H4V6h7", refresh: "M20 8a8 8 0 1 0 0 8m0-13v5h-5",
  copy: "M8 8h12v12H8zM4 16V4h12", overview: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  agents: "M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21a8 8 0 0 1 16 0", products: "m3 7 9-4 9 4v10l-9 4-9-4zm0 0 9 4 9-4m-9 4v10",
  factories: "M3 21V9l6 4V9l6 4V5h6v16z", activity: "M2 12h5l3-7 4 14 3-7h5",
  reports: "M4 4v16h16M8 16v-4m5 4V8m5 8V5", settings: "M4 6h16M4 12h16M4 18h16M8 4v4m8 2v4m-5 2v4",
};

const grid = 24;
const bounds = `0 0 ${grid} ${grid}`;
const strokePx = 1.5;

export function Sprite() {
  return h("svg", { class: "c-icon", "aria-hidden": "true", "data-part": "sprite" },
    Object.entries(paths).map(([name, d]) => h("symbol", { id: `panel-icon-${name}`, viewBox: bounds }, h("path", { d }))));
}

export function Icon(props = {}) {
  const { name, size = 20 } = props;
  if (!Object.hasOwn(paths, name)) return null;
  return h("svg", root("icon", props, "", { width: size, height: size, viewBox: bounds,
    fill: "none", stroke: "currentColor", "stroke-width": strokePx * grid / size, "stroke-linecap": "round",
    "stroke-linejoin": "round", "aria-hidden": "true", focusable: "false" }),
  h("use", { href: `#panel-icon-${name}` }));
}
