// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/skeleton.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { part, root } from "./shared.js";

export function Skeleton(props = {}) {
  const { shape = "line", rows = 1 } = props;
  return h("div", root("skeleton", props, "", { "data-shape": shape, role: "status", "aria-label": "Loading" }),
    Array.from({ length: Math.min(50, Math.max(1, rows)) }, (_, index) => h("div", {
      key: index, ...part("row"), "aria-hidden": "true",
    })));
}
