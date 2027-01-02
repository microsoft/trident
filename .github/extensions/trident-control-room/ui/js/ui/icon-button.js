// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/icon-button.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { blocked, part, root } from "./shared.js";

export function IconButton(props = {}) {
  const { label, variant = "ghost", size = "md", icon, loading, disabledReason, onClick } = props;
  const disabled = blocked(props);
  return h("button", root("icon-button", props, "btn", { type: "button", "aria-label": label,
    title: disabledReason || label, "data-variant": variant, "data-size": size,
    disabled: disabled && !disabledReason, "aria-disabled": disabled || undefined,
    "aria-busy": loading || undefined, "data-overlay-close": props["data-overlay-close"],
    onClick: disabled ? event => event.preventDefault() : onClick,
  }), loading ? h("span", { ...part("spinner"), class: "loading", "aria-hidden": "true" }) : Icon({ name: icon }));
}
