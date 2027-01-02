// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/link.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { blocked, optional, part, root } from "./shared.js";

export function Link(props = {}, ...children) {
  const { label, href, variant = "text", external, title } = props;
  const disabled = blocked(props);
  return h("a", root("link", props, variant === "button" ? "btn" : "", {
    href: disabled ? undefined : href, title, "aria-disabled": disabled || undefined,
    "data-variant": variant, "aria-label": props["aria-label"],
  }), optional("span", label, part("text")),
  children.map(child => typeof child === "string" ? h("span", part("text"), child) : child),
  external ? Icon({ name: "external-link", size: 16 }) : null);
}
