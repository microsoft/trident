// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/chip.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { IconButton } from "./icon-button.js";
import { copy, part, root } from "./shared.js";

export function Chip(props = {}) {
  const { label, href, onRemove, copyValue, displayValue, onCopied, disabled } = props;
  if (!label && !copyValue) return null;
  const copying = typeof copyValue === "string" && copyValue.length > 0;
  const abbreviated = copying && displayValue && displayValue !== copyValue;
  const valueLabel = copying ? label ? `Copy value: ${label}` : "Copy value" : label;
  return h("span", root("chip", props, "badge", { "data-variant": copying ? "copy" : href ? "linked" : "tag" }),
    h(copying ? "button" : href ? "a" : "span", { ...part("value"), href: copying || disabled ? undefined : href,
      type: copying ? "button" : undefined, disabled: copying && disabled, title: copying ? `${valueLabel}: ${copyValue}` : label,
      "aria-label": copying ? valueLabel : undefined,
      onClick: copying ? event => {
        const button = event.currentTarget;
        const fallback = abbreviated ? button.parentElement.querySelector("input") : null;
        return copy(event, copyValue, onCopied, fallback ? () => {
          fallback.hidden = false;
          fallback.focus();
          fallback.setSelectionRange(0, fallback.value.length);
        } : button);
      } : undefined,
    }, copying ? h("code", null, displayValue || copyValue) : label),
    abbreviated ? h("input", { type: "text", readonly: true, hidden: true, value: copyValue,
      "aria-label": "Full value to copy" }) : null,
    onRemove ? IconButton({ label: `Remove tag: ${label}`, icon: "close", size: "sm", disabled, onClick: onRemove }) : null);
}
