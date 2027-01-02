// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/banner.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { IconButton } from "./icon-button.js";
import { part, root, severityIcons, word } from "./shared.js";

export function Banner(props = {}) {
  const { severity = "info", message, action, onDismiss } = props;
  const urgent = severity === "error" || severity === "critical";
  return h("div", root("banner", props, "alert", { role: urgent ? "alert" : "status", "data-tone": severity }),
    Icon({ name: severityIcons[severity] ?? "info" }), h("div", part("message"),
      h("strong", null, word("severity", severity).text), " · ", message), action,
    onDismiss ? IconButton({ label: "Dismiss notice", icon: "close", onClick: onDismiss }) : null);
}
