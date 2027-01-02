// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/rail.js @ 6c8ed97.
// Adapted: tracker destinations, relative brand paths and the "control room" wordmark.

import { h } from "../lib/vdom.js";
import { href } from "../lib/router.js";
import { CountBadge } from "./count-badge.js";
import { IconButton } from "./icon-button.js";
import { Icon } from "./icons.js";
import { overlayFocus } from "./overlay.js";
import { part, root } from "./shared.js";

// The tracker's destinations: [route id, label, icon]. Sources has no icon of its own in the
// sprite, so it borrows "activity".
const destinations = [
  ["overview", "Overview", "overview"], ["agents", "Agents", "agents"], ["factories", "Factories", "factories"],
  ["sources", "Sources", "activity"], ["settings", "Settings", "settings"],
];

export function Rail(props = {}) {
  const { current, collapsed, drawerOpen, inboxCount, agentCount, onToggle, onClose, preview } = props;
  const compact = Boolean(collapsed && !drawerOpen);
  const toggleLabel = compact ? "Expand" : "Collapse";
  return h("div", root("rail", props, drawerOpen ? "drawer" : "", { "data-collapsed": compact,
    "data-drawer-open": Boolean(drawerOpen), "data-inline": preview || undefined }),
  drawerOpen && !preview ? h("div", { ...part("scrim"), "aria-hidden": "true", onClick: onClose }) : null,
  h("div", { ...part("panel"), role: drawerOpen && !preview ? "dialog" : undefined,
    "aria-modal": drawerOpen && !preview ? "true" : undefined,
    "aria-label": drawerOpen && !preview ? "Navigation" : undefined,
    ref: drawerOpen && !preview ? overlayFocus : undefined,
  }, h("a", { ...part("brand"), href: href("overview"), "aria-label": "Trident Control Room" },
    h("img", { ...part("mark-light"), src: "brand/mark.svg", alt: "" }),
    h("img", { ...part("mark-dark"), src: "brand/mark-dark.svg", alt: "" }),
    h("span", part("wordmark"), "control room")),
  drawerOpen ? IconButton({ label: "Close menu", icon: "close", "data-overlay-close": true, onClick: onClose }) : null,
  h(preview ? "div" : "nav", { ...part("navigation"), "aria-label": preview ? undefined : "Main navigation" },
    destinations.map(([id, label, icon]) => h("a", { key: id, ...part("destination"),
      href: href(id), "aria-label": label, "aria-current": id === current ? "page" : undefined,
      onClick: drawerOpen ? onClose : undefined,
    }, Icon({ name: icon }), h("span", part("label"), label),
    compact ? h("span", { ...part("tip"), "aria-hidden": "true" }, label) : null,
    id === "inbox" && inboxCount > 0 ? h("span", part("count"),
      CountBadge({ count: inboxCount, tone: "needs-you" })) : null,
    id === "agents" && agentCount > 0 ? h("span", part("count"), CountBadge({ count: agentCount })) : null))),
  h("button", { ...part("toggle"), class: "btn", type: "button", "aria-label": toggleLabel,
    "aria-expanded": !compact, title: toggleLabel, onClick: () => onToggle?.(!compact),
  }, Icon({ name: compact ? "chevron-right" : "chevron-left" }), h("span", part("label"), toggleLabel))));
}
