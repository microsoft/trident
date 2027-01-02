// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/app-shell.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Sprite } from "./icons.js";
import { part, root } from "./shared.js";

export function AppShell(props = {}, ...children) {
  return h("div", root("app-shell", props, "", { "data-inline": props.preview || undefined }), props.preview ? null : Sprite(), props.rail,
    h("div", part("workspace"), props.topBar, props.alert,
      h("div", part("content"), children)), props.overlay);
}
