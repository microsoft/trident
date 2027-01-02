// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/breadcrumbs.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { Link } from "./link.js";
import { part, root } from "./shared.js";

export function Breadcrumbs(props = {}) {
  const items = (props.items ?? []).filter(item => typeof item?.label === "string" && item.label);
  if (!items.length) return null;
  const parent = items.length > 1 ? items.at(-2) : null;
  return h("nav", root("breadcrumbs", props, "", { "aria-label": "Breadcrumbs" }),
    h("ol", part("trail"), items.map((item, index) => h("li", { key: index },
      index > 0 ? Icon({ name: "chevron-right", size: 12 }) : null,
      index === items.length - 1 ? (item.href ?
        h("a", { href: item.href, "aria-current": "page", title: item.label }, item.label) :
        h("span", { "aria-current": "page", title: item.label }, item.label)) :
        Link({ label: item.label, href: item.href, title: item.label })))),
    parent?.href ? h("div", part("parent"), Link({ href: parent.href, title: parent.label },
      Icon({ name: "chevron-left", size: 12 }), h("span", null, parent.label))) : null);
}
