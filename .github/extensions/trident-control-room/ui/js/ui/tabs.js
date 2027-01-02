// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/tabs.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { CountBadge } from "./count-badge.js";
import { asList, moveFocus, root } from "./shared.js";

export function Tabs(props = {}) {
  const { label, current, onChange } = props;
  const items = asList(props.items);
  return h("div", root("tabs", props, "tabs", { role: "tablist", "aria-label": label,
    onKeyDown: event => {
      moveFocus(event, '[role="tab"]');
      if (["Enter", " "].includes(event.key) && event.target.getAttribute("role") === "tab") {
        event.preventDefault();
        event.target.click();
      }
    },
  }), items.map((item, index) => h(item.href ? "a" : "button", { key: item.id, role: "tab",
    href: item.href, type: item.href ? undefined : "button", "aria-selected": item.id === current,
    tabindex: item.id === current || (index === 0 && !items.some(entry => entry.id === current)) ? "0" : "-1",
    onClick: onChange ? event => { event.preventDefault(); onChange(item.id); } : undefined,
  }, item.label, CountBadge({ count: item.count }))));
}
