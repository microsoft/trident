// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/field.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { InlineError } from "./inline-error.js";
import { TextInput } from "./text-input.js";
import { part, root } from "./shared.js";

export function Field(props = {}, ...children) {
  const { id, label, optional, help, error, group } = props;
  const helpId = help ? `${id}-help` : undefined;
  const errorId = error ? `${id}-error` : undefined;
  const describe = child => {
    if (typeof child === "string") return child;
    if (child.props.id !== id || !["input", "textarea", "select"].includes(child.type)) {
      return { ...child, children: child.children.map(describe) };
    }
    return { ...child, props: { ...child.props, "aria-describedby":
      [child.props["aria-describedby"], helpId, errorId].filter(Boolean).join(" ") || undefined,
    "aria-invalid": error ? "true" : child.props["aria-invalid"] } };
  };
  const controls = children.length && children.every(child => typeof child === "string") ?
    [TextInput({ id, "aria-label": group ? label : undefined, value: children.join(" "), readOnly: true, error })] : children;
  return h(group ? "fieldset" : "div", root("field", props, "fieldset", {
    "aria-describedby": group ? [helpId, errorId].filter(Boolean).join(" ") || undefined : undefined,
    "aria-invalid": group && error ? "true" : undefined,
  }), label ? h(group ? "legend" : "label", { for: group ? undefined : id }, label,
    optional ? h("span", part("optional"), "Optional") : null) : null, controls.map(describe),
  help ? h("div", { ...part("help"), id: helpId }, help) : null,
  error ? InlineError({ message: error, id: errorId }) : null);
}
