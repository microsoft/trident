// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/role-avatar.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { part, roleTone, root, word } from "./shared.js";

/**
 * Render a role avatar, or use a supplied display name verbatim for its label.
 * Named avatars reuse vocabulary colors where possible, with a shared accent otherwise.
 */
export function RoleAvatar(props = {}) {
  const { role, name, size = "md", showName } = props;
  if (!role && !name) return null;
  const label = name ? { text: name, title: name } : word("role", role, true);
  const namedRole = name?.trim().toLowerCase().replace(/^tf-/, "").replaceAll("-", "_");
  const mappedTone = roleTone(namedRole ?? role);
  const tone = name && (mappedTone === "neutral" || typeof mappedTone !== "string") ? "design" : mappedTone;
  return h("span", root("role-avatar", props, "", { title: label.title, "data-size": size,
    vars: { "--avatar-fg": `var(--role-${tone}-fg, var(--text))`, "--avatar-bg": `var(--role-${tone}-bg, var(--surface-2))` },
  }), h("span", { ...part("avatar"), role: showName ? undefined : "img",
    "aria-hidden": showName ? "true" : undefined, "aria-label": showName ? undefined : label.text,
  }, size !== "dot" ? Array.from(label.text.trim())[0] : null), showName ? h("span", null, label.text) : null);
}
