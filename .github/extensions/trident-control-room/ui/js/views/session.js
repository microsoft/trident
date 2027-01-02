// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/views/session.js @ 6c8ed97.
// Adapted: a tracker row instead of a factory session. Nothing of the transcript is read until
// the user selects Show transcript, and the controller stops when the page is left.

import { href } from "../lib/router.js";
import { createTranscript } from "../lib/tracker-transcript.js";
import { rowControls, rowStatus, sessionTabs } from "../lib/tracker-model.js";
import { h } from "../lib/vdom.js";
import { Banner } from "../ui/banner.js";
import { Button } from "../ui/button.js";
import { Card } from "../ui/card.js";
import { EmptyState } from "../ui/empty-state.js";
import { Cluster, Page, Stack } from "../ui/layout.js";
import { Link } from "../ui/link.js";
import { PageHeader } from "../ui/page-header.js";
import { RelativeTime } from "../ui/relative-time.js";
import { StatusBadge } from "../ui/status-badge.js";
import { Tabs } from "../ui/tabs.js";
import { TranscriptTurn } from "../ui/transcript-turn.js";
import { RowFacts, badgeFor, originOf, titleOf } from "./agents.js";

const notice = "Shown because you selected Show transcript for this panel. "
  + "Read locally from events.jsonl; not cached, logged or sent.";
const offMessage = "Transcripts are off. Turn on Allow transcripts in Settings.";
const tabLabels = { transcript: "Transcript", details: "Details", sources: "Sources" };

/** The text of a transcript event, when its data carries any. */
const eventText = entry => {
  const data = entry?.data ?? {};
  const value = data.content ?? data.message ?? data.text;
  return typeof value === "string" ? value : "";
};

/** Map a tracker event to Magrathea's transcript entry shape. */
function toEntry(entry, index) {
  const type = typeof entry?.type === "string" ? entry.type : "event";
  const text = eventText(entry);
  const kind = type.startsWith("user.") ? "prompt" : type.startsWith("assistant.") && text ? "message" : "notice";
  const when = typeof entry?.timestamp === "string" ? ` · ${entry.timestamp}` : "";
  return { entry: { n: Number.isInteger(entry?.seq) ? entry.seq : index, kind,
    text_md: kind === "notice" ? `\`${type}\`${when}${text ? `\n\n${text}` : ""}` : text } };
}

function SourcesList({ row, sources, now }) {
  const seen = row.sources ?? [];
  if (!seen.length) return EmptyState({ message: "No source has reported this session." });
  return h("dl", { class: "tracker-facts" }, seen.map(source => {
    const known = sources.find(({ id }) => id === source.id);
    return [h("dt", { key: `${source.id}-t` }, known?.label ?? source.id),
      h("dd", { key: `${source.id}-d` }, source.stale ? "stale" : "ok", " · ",
        source.fetchedAt ? RelativeTime({ at: source.fetchedAt, now }) : "not read yet")];
  }));
}

/**
 * Create the Session page for one row key.
 * @param {object} options
 * @param {{get: Function, post: Function}} options.api page API
 * @param {string} options.key row key from the route
 * @param {Function} options.onChange called when the transcript changes, to redraw
 * @returns {{render: (state: object) => object, stop: () => void}}
 */
export function createSessionView({ api, key, onChange }) {
  const transcript = createTranscript({ api, key, onChange });
  let tab = "details";
  const select = next => { tab = next; onChange(); };

  return {
    stop: () => transcript.stop(),
    render(state) {
      const { snapshot, now } = state;
      const sources = snapshot?.sources ?? [];
      const row = snapshot?.sessions?.find(candidate => candidate.key === key);
      if (!row) {
        return Page({ template: "T3" }, PageHeader({ title: "Session" }),
          snapshot ? EmptyState({ message: "This session is not in the current snapshot.",
            action: Link({ label: "Back to Agents", href: href("agents") }) }) : null);
      }
      // Allow transcripts was turned off while this transcript was open: the row's capability is now
      // unavailable, so close it (no Hide, no "off" banner) and let the page fall back to Details.
      // hide() resets the state synchronously, before its request, so the read below sees it closed.
      if (transcript.state.shown && !sessionTabs(row, true).includes("transcript")) void transcript.hide();
      const { shown, entries, error } = transcript.state;
      const tabs = sessionTabs(row, shown);
      const current = tabs.includes(tab) ? tab : tabs[0];
      const controls = rowControls(row);
      const canShow = !shown && (controls.has("show-transcript") || controls.has("hide-transcript"));
      const actions = Cluster({ gap: 2 },
        canShow ? Button({ label: "Show transcript", variant: "primary",
          onClick: async () => { await transcript.show(); if (transcript.state.shown) select("transcript"); } }) : null,
        shown ? Button({ label: "Hide", onClick: () => { void transcript.hide(); } }) : null,
        controls.has("open-in-cloud")
          ? Link({ label: "Open on GitHub", href: row.cloud.htmlUrl, variant: "button", external: true }) : null);
      const meta = [originOf(row), row.branch, rowStatus(row, now)].filter(Boolean).join(" · ");
      let body;
      if (current === "transcript") {
        body = Stack({ gap: 3 }, Banner({ severity: "info", message: notice }),
          TranscriptTurn({ roleLabel: "Session", finished: true,
            entries: entries.map(toEntry), empty: EmptyState({ message: "No transcript entries yet." }) }));
      } else if (current === "sources") {
        body = Card({ title: "Sources" }, SourcesList({ row, sources, now }));
      } else {
        body = Card({ title: "Details" }, RowFacts({ row, sources, now }));
      }
      return Page({ template: "T3" },
        PageHeader({ title: titleOf(row), overline: StatusBadge({ status: badgeFor(row), label: rowStatus(row, now) }),
          subtitleContent: meta, actions }),
        error === "off" ? Banner({ severity: "warning", message: offMessage }) : null,
        error === "failed" ? Banner({ severity: "error", message: "The transcript could not be read." }) : null,
        Tabs({ label: "Session", current, items: tabs.map(id => ({ id, label: tabLabels[id] })), onChange: select }),
        body);
    },
  };
}
