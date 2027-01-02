// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/live-dot.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { relativeTime, absoluteTime } from "../lib/format.js";
import { part, root, statusIcons, word } from "./shared.js";

export function LiveDot(props = {}) {
  const { status, heartbeatAt, now } = props;
  if (!status) return null;
  const label = word("status_badge", status);
  const age = Number.isFinite(now) ? relativeTime(heartbeatAt, now) : "";
  const known = Object.hasOwn(statusIcons, status);
  const tone = props.fresh && status === "running" ? "delivered" :
    known && status !== "queued" ? status.replace("_", "-") : "cancelled";
  return h("span", root("live-dot", props, "", { role: "img", "data-status": known ? status : undefined,
    "aria-label": age ? `${label.text}, last activity ${age}` : label.text,
    title: age ? `${label.text} · ${age} (${absoluteTime(heartbeatAt)})` : label.title,
    vars: { "--dot-color": `var(--status-${tone}-fg)` },
  }), h("span", part("dot")));
}
