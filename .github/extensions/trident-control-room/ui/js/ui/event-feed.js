// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/event-feed.js @ 6c8ed97.
// Adapted: only the plain list form. Tracker factories have a handful of entries, so there is no
// stage grouping, windowing or raw-event details.

import { h } from "../lib/vdom.js";
import { Button } from "./button.js";
import { EmptyState } from "./empty-state.js";
import { Icon } from "./icons.js";
import { RelativeTime } from "./relative-time.js";
import { asList, part, root, severityIcons } from "./shared.js";

/** Rows shown before "Show more", as in Magrathea. */
const pageSize = 25;

function eventRow(event, now, index, total) {
  return h("li", { key: event.id, ...part("event"), "data-event": event.id, "aria-posinset": index + 1,
    "aria-setsize": total },
  h("div", part("line"),
    h("span", { ...part("kind"), role: "img", "aria-label": event.kindLabel ?? "Event" },
      Icon({ name: severityIcons[event.severity] ?? "info", size: 16 })),
    h("span", { ...part("sentence"), title: event.text }, event.text),
    h("span", part("actions"), RelativeTime({ at: event.at, now }))));
}

/**
 * A chronological list of events, one line each with an icon, a sentence and a relative time.
 * @param {object} props `{events: [{id, text, at?, severity?, kindLabel?}], now, shown?, onMore?}`
 * @returns {object} vnode
 */
export function EventFeed(props = {}) {
  const { shown = pageSize, onMore, now } = props;
  const events = asList(props.events);
  const limit = Math.max(pageSize, Number.isInteger(shown) ? shown : pageSize);
  return h("section", root("event-feed", props), !events.length ? EmptyState({ message: "No activity yet." }) :
    h("ol", null, events.slice(0, limit).map((event, index) => eventRow(event, now, index, events.length))),
  events.length > limit ? Button({ label: "Show more", onClick: () => onMore?.(limit + pageSize) }) : null);
}
