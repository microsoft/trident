// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/top-bar.js @ 6c8ed97.
// Adapted: the tracker has no search, inbox, new-factory or glossary; it adds Refresh.

import { h } from "../lib/vdom.js";
import { Breadcrumbs } from "./breadcrumbs.js";
import { Button } from "./button.js";
import { Icon } from "./icons.js";
import { SegmentedControl } from "./segmented-control.js";
import { part, root } from "./shared.js";

const themes = [{ id: "system", label: "System" }, { id: "light", label: "Light" }, { id: "dark", label: "Dark" }];

/** The workspace header: menu (narrow screens), breadcrumbs, Refresh and the appearance menu. */
export function TopBar(props = {}) {
  const { crumbs, theme = "system", menuOpen, accountOpen, onTheme, onMenu, onAccount, onRefresh } = props;
  return h("header", root("top-bar", props), h("div", part("menu"),
    Button({ label: "Menu", icon: "menu", variant: "ghost", "aria-expanded": Boolean(menuOpen),
      onClick: () => onMenu?.(!menuOpen) })),
  Breadcrumbs({ items: crumbs }), h("div", part("actions"),
    Button({ label: h("span", part("label"), "Refresh"), "aria-label": "Refresh", variant: "ghost", size: "sm",
      icon: "refresh", onClick: onRefresh }),
    h("div", { ...part("account"), onKeyDown: event => {
      if (accountOpen && event.key === "Escape") {
        event.preventDefault();
        event.currentTarget.querySelector("button")?.focus();
        onAccount?.(false);
      }
    } }, Button({ label: h("span", part("label"), "Appearance"), "aria-label": "Appearance", variant: "ghost", size: "sm",
      "aria-expanded": Boolean(accountOpen), onClick: () => onAccount?.(!accountOpen) },
    Icon({ name: "chevron-down", size: 16 })),
    accountOpen ? h("div", part("appearance"), SegmentedControl({ label: "Appearance", options: themes,
      value: theme, onChange: onTheme, size: "sm" })) : null)));
}