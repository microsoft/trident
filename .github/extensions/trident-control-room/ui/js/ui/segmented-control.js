// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/segmented-control.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { asList, blocked, moveFocus, root } from "./shared.js";

export function SegmentedControl(props = {}) {
  const { label, value, size = "md", onChange } = props;
  const options = asList(props.options);
  return h("div", root("segmented-control", props, "", { role: "radiogroup", "aria-label": label,
    "data-size": size, onKeyDown: event => {
      const key = event.key === "ArrowUp" ? "ArrowLeft" : event.key === "ArrowDown" ? "ArrowRight" : event.key;
      moveFocus({ key, target: event.target, currentTarget: event.currentTarget,
        preventDefault: () => event.preventDefault() }, '[role="radio"]',
      { select: node => onChange?.(node.getAttribute("data-value")) });
    },
  }), options.map((option, index) => h("button", { key: option.id, type: "button", role: "radio",
    "data-value": option.id, "aria-checked": option.id === value, disabled: blocked(props),
    tabindex: option.id === value || (index === 0 && !options.some(entry => entry.id === value)) ? "0" : "-1",
    onClick: () => onChange?.(option.id),
  }, option.label)));
}
