// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/syntax.js @ 6c8ed97.

const colors = {
  keyword: "role-product-fg", meta: "role-product-fg", string: "diff-add-fg", added: "diff-add-fg",
  number: "accent-strong", name: "accent-strong", comment: "text-muted", operator: "role-test-fg",
  removed: "diff-del-fg",
};

export function syntax(node) {
  if (!node || typeof node === "string") return node;
  const token = node.props["data-token"];
  if (Object.hasOwn(colors, token)) {
    return { ...node, props: { ...node.props, vars: { "--syntax-color": `var(--${colors[token]})` } } };
  }
  return { ...node, children: node.children.map(syntax) };
}
