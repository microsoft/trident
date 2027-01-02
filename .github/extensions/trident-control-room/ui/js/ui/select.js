// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/select.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { blocked, inputAttrs, onValue, root, text } from "./shared.js";

export function Select(props = {}) {
  return h("select", root("select", props, "select", { ...inputAttrs(props),
    disabled: blocked(props), value: text(props.value), onChange: onValue(props.onChange),
  }), (props.options ?? []).map(option => h("option", { key: option.value, value: option.value }, option.label)));
}
