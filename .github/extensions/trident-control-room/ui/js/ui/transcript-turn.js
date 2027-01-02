// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/transcript-turn.js @ 6c8ed97.

import { h } from "../lib/vdom.js";
import { tokens as formatTokens } from "../lib/format.js";
import { CodeBlock } from "./code-block.js";
import { Disclosure } from "./disclosure.js";
import { Duration } from "./duration.js";
import { Markdown } from "./markdown.js";
import { RoleAvatar } from "./role-avatar.js";
import { StatusBadge } from "./status-badge.js";
import { part, roleTone, root, text } from "./shared.js";

const previewLimit = 240;
const labels = { system: "System", prompt: "Prompt", message: "Assistant", notice: "Notice" };

function toolRow(entry, result, { finished, onCopied }) {
  const name = text(entry.tool ?? result?.tool) || "Tool";
  const summary = result?.summary ?? entry.summary;
  const output = typeof result?.output === "string" ? result.output : "";
  const snippet = output.slice(0, previewLimit);
  const args = entry.args == null ? undefined : JSON.stringify(entry.args, null, 2);
  const status = result ? result.ok === false ? "failed" : result.ok === true ? "delivered" : undefined :
    finished ? undefined : "running";
  const label = h("span", part("tool"), name,
    Number.isInteger(result?.exit_code) ? h("span", null, `Exit code ${result.exit_code}`) : null,
    Duration({ secs: Number.isFinite(result?.duration_ms) ? result.duration_ms / 1_000 : undefined }),
    status ? StatusBadge({ status, label: status === "delivered" ? "Succeeded" : undefined }) :
      h("span", null, result ? "Finished" : "No result recorded"));
  return h("section", { key: entry.n, ...part("entry") },
    args !== undefined || output ? Disclosure({ label }, args !== undefined ?
      [h("h3", null, "Arguments"), CodeBlock({ code: args, language: "json", onCopied })] : null,
    output ? [h("h3", null, "Output"), CodeBlock({ code: output, onCopied })] : null) : label,
    Markdown({ text: summary, headingBase: 3 }),
    output ? h("pre", part("output-preview"), snippet, output.length > snippet.length ? "\u2026" : null) : null,
    result?.truncated === true ? h("p", null, "The server truncated this output.") : null);
}

function entryRow({ entry, result }, props) {
  if (entry.kind === "tool_call") return toolRow(entry, result, props);
  if (entry.kind === "tool_result") return toolRow(entry, entry, props);
  const label = Object.hasOwn(labels, entry.kind) ? labels[entry.kind] : "Transcript entry";
  return h("section", { key: entry.n, ...part("entry") },
    h("h3", null, label), Markdown({ text: entry.text_md, headingBase: 4 }));
}

export function TranscriptTurn(props = {}) {
  const { role, roleLabel, model, modelReason, fallback, durationSecs, tokens, totals, entries = [],
    delta, viewport, empty } = props;
  const count = formatTokens(tokens);
  return h("article", root("transcript-turn", props, "", {
    vars: { "--turn-tone": `var(--role-${roleTone(role)}-fg, var(--panel-border))` },
  }), h("header", part("header"), roleLabel, RoleAvatar({ role, showName: true }), text(model),
    fallback ? h("span", { title: modelReason || undefined }, "Fallback model") : null,
    Duration({ secs: durationSecs }), count ? `${count} tokens` : null, totals),
  h("div", { ...part(viewport ? "viewport" : "entries"), ...viewport, role: "region",
    "aria-label": "Transcript entries", tabindex: viewport ? "0" : undefined },
  entries.map(row => entryRow(row, props)),
  delta ? h("section", { key: "delta", ...part("entry") }, h("h3", null, "Assistant drafting"),
    Markdown({ text: delta, headingBase: 4 })) : null,
  !entries.length && !delta ? empty : null));
}
