// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/drawer.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { IconButton } from "./icon-button.js";
import { overlayFocus } from "./overlay.js";
import { part, root } from "./shared.js";

export function Drawer(props = {}, ...children) {
  const { title, open, inline, tabs, content, onClose } = props;
  if (!open) return null;
  return h("div", root("drawer", props, "drawer", { "data-inline": inline || undefined }),
    !inline ? h("div", { ...part("scrim"), "aria-hidden": "true", onClick: onClose }) : null,
    h("section", { ...part("panel"), role: inline ? undefined : "dialog", "aria-modal": inline ? undefined : "true",
      "aria-label": title, ref: inline ? undefined : overlayFocus },
    h("header", part("header"), h("h2", null, title),
      IconButton({ label: "Close details", icon: "close", "data-overlay-close": true, onClick: onClose })),
    tabs ? h("div", part("tabs"), tabs) : null, h("div", part("body"), children, content)));
}
