// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/text-input.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { inputAttrs, onValue, root, text } from "./shared.js";

export function TextInput(props = {}) {
  return h("input", root("text-input", props, "input", { ...inputAttrs(props), type: "text",
    value: text(props.value), placeholder: props.placeholder, readonly: props.readOnly,
    onInput: onValue(props.onInput), onBlur: onValue(props.onBlur),
  }));
}
