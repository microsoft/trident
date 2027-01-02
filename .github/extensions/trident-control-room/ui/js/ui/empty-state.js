// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/empty-state.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { part, root } from "./shared.js";

export function EmptyState(props = {}) {
  const { message, icon = "inbox", action, variant = "line", title } = props;
  return h("div", root("empty-state", props, "", { "data-variant": variant }),
    Icon({ name: icon, size: 16 }), title && variant === "first-run" ? h("h2", null, title) : null,
    h("span", part("message"), message), action);
}
