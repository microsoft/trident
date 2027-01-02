// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/button.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { CountBadge } from "./count-badge.js";
import { Icon } from "./icons.js";
import { blocked, part, root } from "./shared.js";

export function Button(props = {}, ...children) {
  const { label, variant = "secondary", size = "md", type = "button", icon, count, onClick,
    disabledReason, loading } = props;
  const disabled = blocked(props);
  return h("button", root("button", props, "btn", {
    type, "data-variant": variant, "data-size": size, disabled: disabled && !disabledReason,
    "aria-disabled": disabled || undefined, "aria-busy": loading || undefined,
    title: disabledReason, "aria-label": props["aria-label"], "aria-expanded": props["aria-expanded"],
    "aria-haspopup": props["aria-haspopup"], "aria-controls": props["aria-controls"],
    onClick: disabled ? event => event.preventDefault() : onClick,
  }), loading ? h("span", { ...part("spinner"), class: "loading", "aria-hidden": "true" })
    : Icon({ name: icon, size: 16 }), label, children, CountBadge({ count }));
}
