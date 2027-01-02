// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/inline-error.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { root } from "./shared.js";

export function InlineError(props = {}) {
  return props.message ? h("div", root("inline-error", props, "", { role: "alert", id: props.id }),
    Icon({ name: "close", size: 16 }), props.message) : null;
}
