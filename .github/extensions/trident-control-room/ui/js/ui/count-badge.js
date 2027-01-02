// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/count-badge.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { count as formatCount } from "../lib/format.js";
import { root } from "./shared.js";

export function CountBadge(props = {}) {
  const { count, tone = "neutral" } = props;
  return Number.isFinite(count) && count > 0 ? h("span", root("count-badge", props, "badge", {
    "data-tone": tone, title: count > 99 ? formatCount(count) : undefined,
  }), count > 99 ? "99+" : formatCount(count)) : null;
}
