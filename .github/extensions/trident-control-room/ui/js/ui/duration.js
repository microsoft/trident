// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/duration.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { duration } from "../lib/format.js";
import { root } from "./shared.js";

export function Duration(props = {}) {
  const value = duration(props.secs);
  return value ? h("span", root("duration", props), value) : null;
}
