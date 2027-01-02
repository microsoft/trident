// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/focus.js @ 6c8ed97.

const candidates = "a[href], area[href], button, input, select, textarea, summary, [tabindex], [contenteditable]";
const stacks = new WeakMap();

function available(node, root) {
  if (node.matches(":disabled") || node.getAttribute("type") === "hidden" || node.tabIndex < 0) return false;
  for (let parent = node; parent; parent = parent.parentElement) {
    if (parent.hidden || parent.inert || parent.getAttribute("aria-hidden") === "true") return false;
    if (parent.localName === "details" && !parent.open && parent !== node) {
      const summary = Array.from(parent.children).find((child) => child.localName === "summary");
      if (!summary?.contains(node)) return false;
    }
    const style = parent.ownerDocument.defaultView?.getComputedStyle?.(parent);
    if (style?.display === "none" || style?.visibility === "hidden" || style?.visibility === "collapse") return false;
    if (parent === root) break;
  }
  return true;
}

export function trapFocus(element, { onEscape } = {}) {
  const document = element.ownerDocument;
  const stack = stacks.get(document) ?? [];
  stacks.set(document, stack);
  const trap = { opener: document.activeElement, element };
  stack.push(trap);
  const original = element.getAttribute("tabindex");
  if (original == null) element.setAttribute("tabindex", "-1");
  function tabbable() {
    const list = Array.from(element.querySelectorAll(candidates)).filter((node) => available(node, element));
    return list.filter((node) => {
      if (node.localName !== "input" || node.type !== "radio" || !node.name) return true;
      const group = list.filter((other) => other.localName === "input" && other.type === "radio" &&
        other.name === node.name && other.form === node.form);
      return node === (group.find((other) => other.checked) ?? group[0]);
    }).sort((a, b) => (a.tabIndex || Infinity) - (b.tabIndex || Infinity));
  }
  const move = (node) => (node ?? element).focus({ preventScroll: true });
  function keydown(event) {
    if (stack.at(-1) !== trap || event.defaultPrevented) return;
    if (event.key === "Escape" && onEscape) {
      event.preventDefault();
      onEscape(event);
      return;
    }
    if (event.key !== "Tab") return;
    const list = tabbable();
    const at = list.indexOf(document.activeElement);
    event.preventDefault();
    const next = event.shiftKey ? (at <= 0 ? list.length - 1 : at - 1) : (at + 1) % list.length;
    move(list[next]);
  }
  function focusin(event) {
    if (stack.at(-1) === trap && !element.contains(event.target)) move(tabbable()[0]);
  }
  document.addEventListener("keydown", keydown);
  document.addEventListener("focusin", focusin);
  move(tabbable()[0]);
  return () => {
    const index = stack.indexOf(trap);
    if (index < 0) return;
    const wasTop = index === stack.length - 1;
    if (!wasTop && element.contains(stack[index + 1].opener)) stack[index + 1].opener = trap.opener;
    stack.splice(index, 1);
    document.removeEventListener("keydown", keydown);
    document.removeEventListener("focusin", focusin);
    if (original == null) element.removeAttribute("tabindex");
    if (wasTop && trap.opener?.isConnected) trap.opener.focus({ preventScroll: true });
  };
}

export function focusHeading(root) {
  const heading = root.matches?.("h1") ? root : root.querySelector("h1");
  if (!heading) return;
  heading.setAttribute("tabindex", "-1");
  heading.focus({ preventScroll: true });
}
