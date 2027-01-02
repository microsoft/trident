// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/relative-time.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { absoluteTime, relativeTime } from "../lib/format.js";
import { root } from "./shared.js";

export function RelativeTime(props = {}) {
  if (!Number.isFinite(props.now)) return null;
  const value = relativeTime(props.at, props.now);
  return value ? h("time", root("relative-time", props, "", { datetime: props.at, title: absoluteTime(props.at) }), value) : null;
}
