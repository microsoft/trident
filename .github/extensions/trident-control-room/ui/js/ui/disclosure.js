// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/disclosure.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { part, root } from "./shared.js";

export function Disclosure(props = {}, ...children) {
  const ref = props.open === undefined ? node => { if (props.defaultOpen) node.open = true; } : undefined;
  return h("details", root("disclosure", props, "collapse", { open: props.open, ref }), h("summary", null,
    Icon({ name: "chevron-right", size: 16 }), props.label), h("div", part("body"), children));
}
