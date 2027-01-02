// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/card.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Markdown } from "./markdown.js";
import { part, roleTone, root } from "./shared.js";

export function Card(props = {}, ...children) {
  const { title, subtitle, actions, footer, variant = "default", tone, href, lead } = props;
  const clickable = variant === "clickable" && href;
  const hue = variant === "role" ? `--role-${roleTone(tone)}-fg` :
    `--status-${typeof tone === "string" && /^[a-z_]+$/.test(tone) ? tone.replace("_", "-") : "running"}-solid`;
  return h(clickable ? "a" : "article", root("card", props, "card", { href: clickable || undefined,
    "data-variant": variant, "data-lead": lead || undefined, vars: { "--card-tone": `var(${hue}, var(--panel-border))` },
  }), title || subtitle || actions ? h("header", part("header"), h("div", null,
    title ? h("h3", { title }, title) : null, Markdown({ text: subtitle })),
    actions && !clickable ? h("div", part("actions"), actions) : null) : null,
  children.length ? h("div", part("body"), children) : null,
  footer ? h("footer", part("footer"), footer) : null);
}
