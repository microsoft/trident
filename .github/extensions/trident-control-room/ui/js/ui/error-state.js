// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/error-state.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { Button } from "./button.js";
import { Disclosure } from "./disclosure.js";
import { InlineError } from "./inline-error.js";
import { Markdown } from "./markdown.js";
import { root } from "./shared.js";

export function ErrorState(props = {}) {
  const { thing = "this page", reason, detail, onRetry } = props;
  return h("section", root("error-state", props),
    InlineError({ message: `Couldn't load ${thing}.` }), Markdown({ text: reason }),
    onRetry ? Button({ label: "Retry", onClick: onRetry }) : null,
    detail ? Disclosure({ label: "Technical details" }, Markdown({ text: detail })) : null);
}
