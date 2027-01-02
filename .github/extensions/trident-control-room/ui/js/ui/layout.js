// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/layout.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { root } from "./shared.js";

const space = gap => `var(--space-${Number.isInteger(gap) && gap >= 1 && gap <= 7 ? gap : 4})`;
const columnCount = n => Number.isInteger(n) && n >= 1 && n <= 12 ? n : 1;

// Adjacent text nodes would merge into one flex or grid item.
const items = children => children.flat(Infinity).map(child =>
  typeof child === "string" || typeof child === "number" ? h("div", null, child) : child);

export function Stack(props = {}, ...children) {
  return h("div", root("stack", props, "", { vars: { "--stack-gap": space(props.gap) } }), items(children));
}
export function Cluster(props = {}, ...children) {
  return h("div", root("cluster", props, "", { vars: { "--cluster-gap": space(props.gap),
    "--cluster-align": props.align === "start" ? "start" : "center" } }), items(children));
}
export function Grid(props = {}, ...children) {
  const { sm, md = sm, lg = md } = props.cols ?? {};
  return h("div", root("grid", props, "", { vars: {
    "--grid-columns-sm": columnCount(sm), "--grid-columns-md": columnCount(md),
    "--grid-columns-lg": columnCount(lg), "--layout-gap": space(props.gap),
  } }), items(children));
}
export function Split(props = {}, ...children) {
  return h("div", root("split", props, "", { "data-variant": props.variant ?? "main-aside" }),
    children.map(child => h("div", null, child)));
}
export function Page(props = {}, ...children) {
  return h(props.preview ? "div" : "main", root("page", props, "", { "data-template": props.template ?? "T1" }), items(children));
}
