// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/code-block.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { highlight } from "../lib/highlight.js";
import { Button } from "./button.js";
import { copy, part, root } from "./shared.js";
import { syntax } from "./syntax.js";

export function CodeBlock(props = {}) {
  const { code, language, onCopied } = props;
  if (typeof code !== "string" || !code) return null;
  return h("div", root("code-block", props, "mockup-code"),
    h("div", part("actions"), Button({ label: "Copy", icon: "copy", size: "sm",
      onClick: event => copy(event, code, onCopied, event.currentTarget.closest(".c-code-block")?.querySelector("code")) })),
    h("pre", null, h("code", null, highlight(code, language).map(syntax))));
}
