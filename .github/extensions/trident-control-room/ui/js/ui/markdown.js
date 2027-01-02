// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/markdown.js @ 6c8ed97.

import { renderMarkdown } from "../lib/markdown.js";
import { h } from "../lib/vdom.js";
import { Button } from "./button.js";
import { measureLayout, part, root } from "./shared.js";
import { syntax } from "./syntax.js";

let nextContentId = 0;

function preview(wrapper) {
  const [content, toggle] = wrapper.children;
  const [body] = content.children;
  const id = `markdown-content-${++nextContentId}`;
  content.setAttribute("id", id);
  toggle.setAttribute("aria-controls", id);

  const { ResizeObserver, MutationObserver } = wrapper.ownerDocument.defaultView;
  if (!ResizeObserver || !MutationObserver) return undefined;
  const measure = () => measureLayout(content, () => {
    const bottom = content.getBoundingClientRect().bottom;
    const collapsed = content.hasAttribute("data-collapsed");
    const clipped = collapsed && body.getBoundingClientRect().bottom > bottom;
    const targets = Array.from(body.querySelectorAll("a[href], pre, table"), element => ({
      element, clipped: clipped && Array.from(element.getClientRects()).every(rect => rect.top >= bottom),
    }));
    return () => {
      toggle.hidden = collapsed && !clipped;
      for (const { element, clipped: offscreen } of targets) {
        if (offscreen) element.setAttribute("tabindex", "-1");
        else element.removeAttribute("tabindex");
      }
    };
  });
  const resize = new ResizeObserver(measure);
  resize.observe(body);
  resize.observe(content);
  const mutation = new MutationObserver(measure);
  mutation.observe(content, { attributes: true, attributeFilter: ["data-collapsed"] });
  mutation.observe(body, { childList: true, characterData: true, subtree: true, attributes: true, attributeFilter: ["href"] });
  measure();
  return () => { resize.disconnect(); mutation.disconnect(); };
}

export function Markdown(props = {}) {
  const node = typeof props.text === "string" ? renderMarkdown(props.text, { headingBase: props.headingBase }) : null;
  if (!node) return null;
  const { collapseLines, inline, onToggle } = props;
  const content = syntax({ ...node, props: { ...node.props, ...root("markdown", props) } });
  if (!Number.isInteger(collapseLines) || collapseLines < 1) return content;
  const expanded = Boolean(props.expanded ?? inline);
  return h("div", root("markdown", props, "", { ref: preview }),
    h("div", { ...part("content"), "data-collapsed": !expanded || undefined,
      vars: { "--markdown-lines": collapseLines },
    }, content),
    Button({ label: expanded ? "Show less" : "Show all", variant: "ghost",
      "aria-expanded": expanded, onClick: () => onToggle?.(!expanded) }));
}
