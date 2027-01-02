// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/markdown.js @ 6c8ed97.

import { highlight } from "./highlight.js";
import { h } from "./vdom.js";

const maxDepth = 8;
const maxPaddedTableCells = 65_536;
const fencePattern = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const headingPattern = /^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)/;
const rulePattern = /^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$/;
const underlinePattern = /^ {0,3}(=+|-+)[ \t]*$/;
const quotePattern = /^ {0,3}>[ \t]?/;
const listPattern = /^( {0,3})([-+*]|\d{1,9}[.)])(?:([ \t]+)(.*)|$)/;
const escapable = /^[!-/:-@[-`{-~]$/;

function pair(open, close, pairs, stack, index, token) {
  if (token === open) stack.push(index);
  else if (token === close && stack.length) pairs.set(stack.pop(), index);
}

function codeIndex(text) {
  const runs = new Map();
  const code = new Map();
  for (const { 0: token, index } of text.matchAll(/\\[^\r\n]|`+/g)) {
    if (token[0] !== "`") continue;
    if (runs.has(token.length)) code.set(runs.get(token.length), index);
    runs.set(token.length, index);
  }
  return code;
}

function linkEnd(text, pairs, start) {
  const end = pairs.get(start);
  return end === undefined || text[end + 1] !== "(" ? undefined : pairs.get(end + 1);
}

function isTag(text, index, angles) {
  return angles.has(index) && /^[/!?a-zA-Z]$/.test(text[index + 1] ?? "");
}

function inlineIndex(text, links) {
  const pairs = new Map();
  const brackets = [];
  const parens = [];
  const code = codeIndex(text);
  let angle = -1;
  const angles = new Map();
  let skip = 0;
  for (const match of text.matchAll(/\\[^\r\n]|`+|[\[\]()<>\n]/g)) {
    const { 0: token, index } = match;
    const first = token[0];
    if (index < skip || first === "\\") continue;
    pair("[", "]", pairs, brackets, index, token);
    pair("(", ")", pairs, parens, index, token);
    if (first === "`") {
      if (code.has(index)) skip = code.get(index) + token.length;
    } else if (token === "<") angle = index;
    else if (token === ">" && angle >= 0) {
      angles.set(angle, index);
      angle = -1;
    } else if (token === "\n") angle = -1;
  }
  return { pairs, code, angles, emphasis: emphasisIndex(text, links, { pairs, code, angles }) };
}

// Code, links and tags bind tighter than emphasis, so delimiters inside them cannot pair outside.
function emphasisIndex(text, links, { pairs, code, angles }) {
  const markers = { "*": [], "_": [] };
  const emphasis = new Map();
  let skip = 0;
  for (const match of text.matchAll(/\\[^\r\n]|`+|\*+|_+|!?\[|</g)) {
    const { 0: token, index } = match;
    const first = token[0];
    if (index < skip || first === "\\") continue;
    if (first === "`") {
      if (code.has(index)) skip = code.get(index) + token.length;
    } else if (token === "<") {
      if (isTag(text, index, angles)) skip = angles.get(index) + 1;
    } else if (token.endsWith("[")) {
      if (links || first === "!") skip = (linkEnd(text, pairs, index + token.length - 1) ?? index) + 1;
    } else {
      if (token.length > 32) continue;
      const before = text[index - 1] ?? " ";
      const after = text[index + token.length] ?? " ";
      const punct = /[\p{P}\p{S}]/u;
      const left = !/\s/.test(after) && (!punct.test(after) || /\s/.test(before) || punct.test(before));
      const right = !/\s/.test(before) && (!punct.test(before) || /\s/.test(after) || punct.test(after));
      const stack = markers[first];
      let used = 0;
      if (right && (first === "*" || !left || punct.test(after))) {
        while (used < token.length && stack.length) {
          const last = stack.at(-1);
          if ((left || last.right) && (last.width + token.length) % 3 === 0 &&
              (last.width % 3 !== 0 || token.length % 3 !== 0)) break;
          const width = Math.min(last.left, token.length - used) >= 2 ? 2 : 1;
          last.left -= width;
          emphasis.set(last.index + last.left, { close: index + used, width });
          used += width;
          if (last.left === 0) stack.pop();
        }
      }
      if (used < token.length && left && (first === "*" || !right || punct.test(before))) {
        stack.push({ index: index + used, left: token.length - used, width: token.length, right });
      }
    }
  }
  return emphasis;
}

function linkTarget(destination) {
  const match = /^(?:<([^<>\r\n]*)>|([^\s]+?))(?:[ \t]+(?:"[^"\r\n]*"|'[^'\r\n]*'|\([^)\r\n]*\)))?$/.exec(destination.trim());
  return allowedUrl(match?.[1] ?? match?.[2] ?? "");
}

function allowedUrl(url) {
  if (!/^(?:https?:\/\/|mailto:|#)/.test(url) || /[\s\\\u0000-\u001f\u007f<>]/.test(url)) return null;
  if (url.startsWith("#")) return url;
  try {
    const parsed = new URL(url);
    return (parsed.protocol === "mailto:" ? parsed.pathname : parsed.hostname) ? url : null;
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
    return null;
  }
}

function inline(text, depth = 0, links = true) {
  if (depth >= maxDepth) return [text];
  const { pairs, code, angles, emphasis } = inlineIndex(text, links);
  const out = [];
  let plain = 0;
  function emit(start, end, node) {
    if (start > plain) out.push(text.slice(plain, start));
    if (Array.isArray(node)) {
      for (const child of node) out.push(child);
    } else out.push(node);
    plain = end;
    return end;
  }
  for (let i = 0; i < text.length;) {
    const marker = text[i];
    const next = text[i + 1];
    if (marker === "\\" && next && escapable.test(next)) {
      i = emit(i, i + 2, next);
    } else if (marker === "`") {
      let end = i + 1;
      while (text[end] === marker) end++;
      const width = end - i;
      const close = code.get(i);
      if (close === undefined) i = end;
      else {
        let value = text.slice(end, close).replace(/\n/g, " ");
        if (value.startsWith(" ") && value.endsWith(" ") && /\S/.test(value)) value = value.slice(1, -1);
        i = emit(i, close + width, h("code", {}, value));
      }
    } else if (emphasis.has(i)) {
      const { close, width } = emphasis.get(i);
      const body = inline(text.slice(i + width, close), depth + 1, links);
      i = emit(i, close + width, h(width === 1 ? "em" : "strong", {}, body));
    } else if (marker === "[" || (marker === "!" && next === "[")) {
      const image = marker === "!";
      const start = i + Number(image);
      const end = pairs.get(start);
      const close = linkEnd(text, pairs, start);
      if (close === undefined || (!links && !image)) i = start + 1;
      else {
        const label = text.slice(start + 1, end);
        const body = image ? [label.replace(/\\(.)/g, "$1")] : inline(label, depth + 1, false);
        const url = links ? linkTarget(text.slice(end + 2, close)) : null;
        i = emit(i, close + 1, url ? h("a", { href: url }, body) : body);
      }
    } else if (marker === "<" && isTag(text, i, angles)) {
      const close = angles.get(i);
      const content = text.slice(i + 1, close);
      const url = links ? allowedUrl(content) : null;
      i = url ? emit(i, close + 1, h("a", { href: url }, content)) : close + 1;
    } else i++;
  }
  if (plain < text.length) out.push(text.slice(plain));
  return out;
}

function tableCells(line) {
  const text = line.trim();
  const code = codeIndex(text);
  const cells = [];
  let start = 0;
  let pipes = 0;
  for (let i = 0; i < text.length; i++) {
    if (text[i] === "\\") i++;
    else if (text[i] === "`") {
      let end = i + 1;
      while (text[end] === "`") end++;
      i = (code.get(i) ?? i) + end - i - 1;
    } else if (text[i] === "|") {
      if (i !== 0) cells.push(text.slice(start, i).trim());
      start = i + 1;
      pipes++;
    }
  }
  if (start < text.length) cells.push(text.slice(start).trim());
  return pipes ? cells : null;
}

function tableHeader(header, delimiter) {
  if (!header?.includes("|") || !delimiter?.includes("-")) return null;
  const columns = tableCells(header);
  const dividers = tableCells(delimiter);
  if (!columns?.length || columns.length !== dividers?.length || !dividers.every((cell) => /^:?-+:?$/.test(cell))) return null;
  return columns;
}

function fence(line) {
  const match = fencePattern.exec(line);
  return match && !(match[1][0] === "`" && match[2].includes("`")) ? match : null;
}

function listItem(line) {
  const match = listPattern.exec(line);
  if (!match) return null;
  const [, indent, marker, spaces = "", content = ""] = match;
  const padding = spaces.length > 4 ? 1 : spaces.length || 1;
  return { indent: indent.length, width: indent.length + marker.length + padding,
    content: (spaces.length > 4 ? spaces.slice(1) : "") + content,
    number: /^\d/.test(marker) ? Number(marker.slice(0, -1)) : null,
    marker: marker.at(-1) };
}

function startsBlock(line) {
  return fence(line) || headingPattern.test(line) || rulePattern.test(line) || quotePattern.test(line) || listItem(line);
}

function headingText(source = "") {
  const text = source.trimEnd();
  if (!text.endsWith("#")) return text.trimStart();
  let at = text.length - 1;
  while (text[at] === "#") at--;
  return /[ \t]/.test(text[at] ?? " ") ? text.slice(0, at + 1).trim() : text.trimStart();
}

function list(lines, from, headingBase, depth) {
  const first = listItem(lines[from]);
  const items = [];
  let i = from;
  while (i < lines.length) {
    const item = listItem(lines[i]);
    if (!item || item.indent !== first.indent || item.marker !== first.marker || rulePattern.test(lines[i])) break;
    const task = /^\[([ xX])\](?:\s+|$)/.exec(item.content);
    const body = [task ? item.content.slice(task[0].length) : item.content];
    const fenced = fence(body[0]);
    i++;
    let blank = false;
    for (; i < lines.length; i++) {
      const line = lines[i];
      if (!line.trim()) {
        body.push("");
        blank = true;
      } else if (line.slice(0, item.width) === " ".repeat(item.width)) {
        body.push(line.slice(item.width));
        blank = false;
      } else if (!blank && !startsBlock(line) && !fenced) body.push(line.trimStart());
      else break;
    }
    const marker = task ? h("input", {
      type: "checkbox", checked: task[1] !== " ", disabled: true, "aria-label": task[1] === " " ? "Incomplete" : "Complete",
    }) : null;
    const content = blocks(body, headingBase, depth + 1);
    items.push(marker ? h("li", { "data-task": "" }, marker, h("div", null, content)) : h("li", null, content));
  }
  return [h(first.number == null ? "ul" : "ol", first.number == null || first.number === 1 ? {} : { start: first.number }, items), i];
}

function blocks(lines, headingBase, depth) {
  if (depth >= maxDepth) return [h("p", {}, lines.join("\n"))];
  const nodes = [];
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }
    const opening = fence(line);
    const heading = headingPattern.exec(line);
    if (opening) {
      const indent = line.length - line.trimStart().length;
      const marker = opening[1];
      const language = opening[2].trim().split(/\s+/, 1)[0];
      const content = [];
      const close = new RegExp(`^ {0,3}${marker[0]}{${marker.length},}[ \\t]*$`);
      while (++i < lines.length && !close.test(lines[i])) {
        const source = lines[i];
        content.push(source.slice(Math.min(indent, source.length - source.trimStart().length)));
      }
      i++;
      nodes.push(h("pre", {}, h("code", {}, highlight(content.join("\n"), language))));
    } else if (heading) {
      const level = Math.min(6, headingBase + heading[1].length - 1);
      nodes.push(h(`h${level}`, {}, inline(headingText(heading[2]))));
      i++;
    } else if (rulePattern.test(line)) {
      nodes.push(h("hr", {}));
      i++;
    } else if (quotePattern.test(line)) {
      const quoted = [];
      while (i < lines.length && quotePattern.test(lines[i])) quoted.push(lines[i++].replace(quotePattern, ""));
      nodes.push(h("blockquote", {}, blocks(quoted, headingBase, depth + 1)));
    } else if (listItem(line)) {
      const [node, end] = list(lines, i, headingBase, depth);
      nodes.push(node);
      i = end;
    } else {
      const columns = tableHeader(line, lines[i + 1]);
      if (columns) {
        i += 2;
        const rows = [];
        let padding = 0;
        while (i < lines.length && !startsBlock(lines[i])) {
          const cells = tableCells(lines[i]);
          if (!cells) break;
          // Keep short rows from expanding small input into an unbounded number of cells.
          padding += Math.max(0, columns.length - cells.length);
          if (padding > maxPaddedTableCells) break;
          rows.push(h("tr", {}, columns.map((_, index) => h("td", {}, inline(cells[index] ?? "")))));
          i++;
        }
        nodes.push(h("table", {}, h("thead", {}, h("tr", {},
          columns.map((cell) => h("th", { scope: "col" }, inline(cell))))), h("tbody", {}, rows)));
      } else {
        const paragraph = [line.trim()];
        let underline = null;
        while (++i < lines.length && lines[i].trim()) {
          underline = underlinePattern.exec(lines[i]);
          if (underline || startsBlock(lines[i]) || tableHeader(lines[i], lines[i + 1])) break;
          paragraph.push(lines[i].trim());
        }
        if (underline) i++;
        const level = underline && Math.min(6, headingBase + Number(underline[1][0] === "-"));
        nodes.push(h(underline ? `h${level}` : "p", {}, inline(paragraph.join("\n"))));
      }
    }
  }
  return nodes;
}

export function renderMarkdown(text, { headingBase = 2 } = {}) {
  if (typeof text !== "string" || !text.trim()) return null;
  const base = Number.isInteger(headingBase) ? Math.max(1, Math.min(6, headingBase)) : 2;
  return h("div", { class: "c-markdown" }, blocks(text.replace(/\r\n?/g, "\n").split("\n"), base, 0));
}
