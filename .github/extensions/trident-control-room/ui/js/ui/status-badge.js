// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/status-badge.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { root, statusColors, statusIcons, word } from "./shared.js";

export function StatusBadge(props = {}) {
  if (!props.status) return null;
  const status = Object.hasOwn(statusIcons, props.status) ? props.status : "unknown";
  const label = word("status_badge", props.status);
  return h("span", root("status-badge", props, "badge", { "data-status": status, title: label.title,
    vars: statusColors(status),
  }), Icon({ name: statusIcons[status] ?? "info", size: 12 }), props.label || label.text);
}
