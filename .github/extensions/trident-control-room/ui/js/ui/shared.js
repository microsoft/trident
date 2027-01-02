// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/shared.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { label, term } from "./glossary.js";

export const text = value => typeof value === "string" || Number.isFinite(value) ? value : "";
export const root = (id, props, classes = "", attrs = {}) => ({
  key: props.key, class: classes ? `c-${id} ${classes}` : `c-${id}`,
  "data-preview-state": props["data-preview-state"], ...attrs,
});
export const blocked = props => Boolean(props.disabled || props.loading || props.readOnly);
export const inputAttrs = props => ({
  id: props.id, required: props.required, "aria-label": props["aria-label"], "aria-describedby": props["aria-describedby"],
  "aria-invalid": props.error ? "true" : undefined, disabled: props.disabled || props.loading,
  "aria-busy": props.loading ? "true" : undefined, title: props.disabledReason,
});
export const onValue = callback => event => callback?.(event.currentTarget.value);
export const onChecked = callback => event => callback?.(event.currentTarget.checked);
export const asList = value => Array.isArray(value) ? value : [];
export const optional = (tag, value, props = null) => value != null && value !== "" ? h(tag, props, value) : null;
export const part = name => ({ "data-part": name });

const measurements = new WeakMap();

export function measureLayout(element, read) {
  const document = element.ownerDocument;
  let reads = measurements.get(document);
  if (!reads) {
    reads = new Map();
    measurements.set(document, reads);
    // Read layout for the whole render before changing any of it.
    queueMicrotask(() => {
      measurements.delete(document);
      const writes = [...reads].map(([node, next]) => node.isConnected ? next() : undefined);
      for (const write of writes) write?.();
    });
  }
  reads.set(element, read);
}

export function word(kind, id, vocabulary = false) {
  try {
    const result = (vocabulary ? term : label)(kind, id);
    return { text: result.short, title: result.long };
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    return { text: "Unknown", title: text(id) };
  }
}

export function moveFocus(event, selector, { vertical = false, select } = {}) {
  const back = vertical ? "ArrowUp" : "ArrowLeft";
  const forward = vertical ? "ArrowDown" : "ArrowRight";
  if (![back, forward, "Home", "End"].includes(event.key)) return;
  const choices = Array.from(event.currentTarget.querySelectorAll(selector))
    .filter(node => !node.disabled && node.getAttribute("aria-disabled") !== "true");
  if (!choices.length) return;
  const index = choices.indexOf(event.target);
  const next = event.key === "Home" ? 0 : event.key === "End" ? choices.length - 1 :
    (index + (event.key === back ? (index < 0 ? 0 : -1) : 1) + choices.length) % choices.length;
  event.preventDefault();
  choices[next].focus();
  select?.(choices[next]);
}

export async function copy(event, value, callback, select = event.currentTarget) {
  const element = event.currentTarget;
  const browser = element.ownerDocument.defaultView;
  try {
    await browser.navigator.clipboard.writeText(value);
  } catch {
    if (typeof select === "function") {
      select();
    } else {
      const range = element.ownerDocument.createRange?.();
      const selection = browser.getSelection?.();
      if (range && selection && select) {
        range.selectNodeContents(select);
        selection.removeAllRanges();
        selection.addRange(range);
      }
    }
    if (callback) callback(false, value);
    else element.dispatchEvent(new browser.Event("panel-copy-error", { bubbles: true }));
    return;
  }
  callback?.(true, value);
}

export const statusIcons = {
  running: "play", needs_you: "warning", waiting: "clock", stalled: "warning",
  delivered: "check", failed: "close", cancelled: "minus", queued: "clock",
};
export function statusColors(status) {
  const tone = status !== "queued" && Object.hasOwn(statusIcons, status) ? status.replace("_", "-") : "cancelled";
  return { "--status-fg": `var(--status-${tone}-fg)`, "--status-bg": `var(--status-${tone}-bg)` };
}
export const severityIcons = {
  info: "info", notice: "info", warning: "warning", error: "close", critical: "warning", success: "check",
};
export const roleTone = role => ({
  router: "lead", supervisor: "lead", director: "lead", product_manager: "product",
  architect: "design", chief_architect: "design", milestone_planner: "planning",
  coder: "build", solo: "build", quality_coordinator: "review", design_reviewer: "review",
  ui_reviewer: "review", test_coordinator: "test", integration_tester: "test",
  verifier: "test", scenario_judge: "test",
})[role] ?? "neutral";
