// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import assert from "node:assert/strict";
import { test } from "node:test";

import { OverviewView } from "../../ui/js/views/overview.js";

const now = Date.parse("2026-01-01T12:00:00Z");
const lastActivityAt = "2026-01-01T11:50:00Z";
const runningTitles = ["Factory one", "Factory two", "Factory three"];
const decisionTitle = "Review storage plan";
const staleTitle = "Stale decision";

/** Render the same running workload with zero or one fresh input request. */
function render({ withDecision = false } = {}) {
  const running = runningTitles.map((title, id) => ({
    key: `local:w${id}`, title, state: "working", lastActivityAt,
  }));
  const factories = running.map(row => ({
    key: `session:${row.key}`, sessionKey: row.key, state: "working",
  }));
  const waiting = withDecision ? [{
    key: "local:n1", title: decisionTitle, state: "needs-input", lastActivityAt,
  }] : [];
  const sessions = [...running, ...waiting,
    { key: "local:stale", title: staleTitle, state: "needs-input", stale: true, lastActivityAt }];
  return OverviewView({ state: { now, snapshot: { sessions, factories, sources: [] } }, actions: {} });
}

/** Find the rendered elements that match a predicate, including the supplied root. */
function elements(node, matches) {
  if (!node || typeof node !== "object") return [];
  return [...(matches(node) ? [node] : []), ...(node.children ?? []).flatMap(child => elements(child, matches))];
}

const text = node => typeof node === "string" ? node : (node?.children ?? []).map(text).join("");
const hasClass = (node, name) => node.props?.class?.split(/\s+/).includes(name);
const hasHeading = (node, title) => elements(node, child => child.type === "h2" && text(child) === title).length > 0;
const runningSplits = view => elements(view, node => hasClass(node, "c-split") && hasHeading(node, "Running now"));
const grids = view => elements(view, node => hasClass(node, "c-grid"));
const cards = view => elements(view, node => hasClass(node, "c-card"));

/** Read navigable titles from the cards in a layout region. */
function cardTitles(region) {
  return cards(region).flatMap(card => elements(card, node => node.type === "a").map(text)).sort();
}

test("AC-1: no fresh input shows a compact notice and a full-width running grid", () => {
  const view = render();
  assert.equal(runningSplits(view).length, 0, "Running now must not be constrained to a split column");

  const notice = elements(view, node => node.type === "p" && text(node) === "Nothing needs your input");
  assert.equal(notice.length, 1, "Expected one paragraph containing only the no-input notice");
  assert.equal(hasHeading(view, "Needs input"), false, "The notice replaces the empty input section");
  assert.equal(text(view).includes(staleTitle), false);

  assert.ok(hasHeading(view, "Running now"));
  const runningGrid = grids(view).find(grid => cards(grid).length > 0);
  assert.ok(runningGrid, "Running cards must be enclosed in a responsive grid");
  assert.deepEqual(cardTitles(runningGrid), [...runningTitles].sort());
  const columns = runningGrid.props.vars;
  assert.equal(columns["--grid-columns-sm"], 1);
  assert.equal(columns["--grid-columns-md"], 2);
  assert.ok([2, 3].includes(columns["--grid-columns-lg"]), "Expected 2–3 cards per row at 1440 px");
});

test("AC-2: one fresh input request is enough to retain the main/aside layout", () => {
  const view = render({ withDecision: true });
  const splits = runningSplits(view);
  assert.equal(splits.length, 1, "Running now must share a split with even one fresh decision");
  const [split] = splits;
  assert.equal(split.props["data-variant"], "main-aside");
  assert.equal(split.children.length, 2);
  const [main, aside] = split.children;
  assert.ok(hasHeading(main, "Needs input"));
  assert.deepEqual(cardTitles(main), [decisionTitle]);
  assert.ok(hasHeading(aside, "Running now"));
  assert.deepEqual(cardTitles(aside), [...runningTitles].sort());
  assert.equal(grids(aside).some(grid => cards(grid).length > 0), false, "Running cards remain stacked in the aside");
  assert.equal(text(view).includes("Nothing needs your input"), false);

  assert.equal(runningSplits(render()).length, 0, "Removing the only fresh decision must leave the split");
});
