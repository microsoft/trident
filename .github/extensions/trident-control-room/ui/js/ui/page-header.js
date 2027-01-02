// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/page-header.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Markdown } from "./markdown.js";
import { part, root } from "./shared.js";

export function PageHeader(props = {}) {
  return h("header", root("page-header", props), h("div", part("titles"),
    props.overline ? h("div", part("overline"), props.overline) : null,
    h(props.preview ? "h2" : "h1", { tabindex: props.preview ? undefined : "-1" }, props.title),
    props.subtitleContent != null || props.subtitle ? h("div", part("subtitle"),
      props.subtitleContent ?? Markdown({ text: props.subtitle })) : null),
  props.actions ? h("div", part("actions"), props.actions) : null);
}
