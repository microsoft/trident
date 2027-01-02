// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/highlight.js @ 6c8ed97.

import { h } from "./vdom.js";

const aliases = {
  bash: "shell", sh: "shell", zsh: "shell", rs: "rust", javascript: "js", jsx: "js",
  typescript: "ts", tsx: "ts", py: "python", golang: "go", patch: "diff", yml: "yaml",
  xml: "html",
};
const cComments = String.raw`//[^\r\n]*|/\*[\s\S]*?(?:\*/|$)`;
const hashComments = String.raw`#[^\r\n]*`;
const strings = String.raw`"(?:\\[\s\S]|[^"\\\r\n])*"?|'(?:\\[\s\S]|[^'\\\r\n])*'?`;
const templates = strings + String.raw`|` + "`(?:\\\\[\\s\\S]|[^`\\\\])*`?";
const common = {
  string: strings,
  number: String.raw`\b(?:0[xX][a-fA-F0-9_]+|0[bB][01_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)\b`,
  operator: String.raw`[=+*/%<>!&|^~?:-]+`,
  name: String.raw`[A-Za-z_$][\w$]*`,
};
const js = "async await break case catch class const continue debugger default delete do else export extends false finally for function if import in instanceof let new null of return static super switch this throw true try typeof undefined var void while with yield";
const grammars = {
  rust: [{ comment: cComments, string: String.raw`"(?:\\[\s\S]|[^"\\\r\n])*"?|'(?:\\.|[^'\\\r\n])'` },
    "as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod move mut pub ref return self Self static struct super trait true type unsafe use where while"],
  js: [{ comment: cComments, string: templates }, js],
  ts: [{ comment: cComments, string: templates }, `${js} any abstract boolean declare enum implements infer interface keyof namespace never number private protected public readonly satisfies string symbol type unknown`],
  json: [{ key: String.raw`"(?:\\[\s\S]|[^"\\\r\n])*"(?=[ \t]*:)` }, "true false null"],
  toml: [{ comment: hashComments, meta: String.raw`^[ \t]*\[{1,2}[^\r\n\]]+\]{1,2}` }, "true false"],
  python: [{ comment: hashComments, string: String.raw`"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|${strings}` },
    "and as assert async await break class continue def del elif else except False finally for from global if import in is lambda None nonlocal not or pass raise return True try while with yield"],
  go: [{ comment: cComments, string: templates },
    "break case chan const continue default defer else fallthrough for func go goto if import interface map package range return select struct switch type var true false nil"],
  shell: [{ comment: hashComments, string: templates, meta: String.raw`\$(?:\{[^\r\n}]*\}?|[\w@#?*!-]+)` },
    "case do done elif else esac export fi for function if in local read readonly return set then trap unset until while"],
  css: [{ comment: String.raw`/\*[\s\S]*?(?:\*/|$)`, keyword: String.raw`@[\w-]+|!important`,
    name: String.raw`(?:[.#-][\w-]+|[a-zA-Z_][\w-]*)`, number: String.raw`\b\d+(?:\.\d+)?(?:[a-zA-Z]+|%)?` }, ""],
  html: [{ comment: String.raw`<!--[\s\S]*?(?:-->|$)`, meta: String.raw`<![A-Za-z][^>\r\n]*>?`,
    keyword: String.raw`</?[A-Za-z][\w:-]*`, operator: String.raw`/?[>]|=` }, ""],
  yaml: [{ comment: hashComments, meta: String.raw`^(?:---|\.\.\.)(?=\s|$)|[&*!][\w-]+` },
    "true false null yes no on off"],
  sql: [{ comment: String.raw`--[^\r\n]*|/\*[\s\S]*?(?:\*/|$)`,
    string: String.raw`'(?:''|[^'\r\n])*'?|"(?:\"\"|[^"\r\n])*"?` },
    "add all alter and as asc begin between by case create cross delete desc distinct drop else end exists false from group having in index inner insert into is join left limit not null offset on or order outer primary references right select set table then true union update values when where with"],
};

const compiled = new Map(Object.entries(grammars).map(([language, [specific, keywords]]) => {
  const { name, ...rest } = specific;
  const patterns = { ...rest, ...Object.fromEntries(Object.entries(common).filter(([key]) =>
    key !== "name" && !(key in rest))), name: name ?? common.name };
  return [language, {
    pattern: Object.entries(patterns).map(([key, pattern]) => `(?<${key}>${pattern})`).join("|"),
    keywords: new Set(keywords.split(" ")),
  }];
}));

function token(kind, text) {
  return h("span", { "data-token": kind }, text);
}

function diff(code) {
  const result = [];
  for (const match of code.matchAll(/[^\r\n]+|\r\n|\r|\n/g)) {
    const line = match[0];
    const kind = /^(?:@@|diff |index |--- |\+\+\+ |\\ )/.test(line) ? "meta"
      : line.startsWith("+") ? "added" : line.startsWith("-") ? "removed" : null;
    result.push(kind ? token(kind, line) : line);
  }
  return result;
}

export function highlight(code, language) {
  if (typeof code !== "string" || !code) return [];
  const label = typeof language === "string" ? language.trim().toLowerCase() : "";
  const lang = Object.hasOwn(aliases, label) ? aliases[label] : label;
  if (lang === "diff") return diff(code);
  const grammar = compiled.get(lang);
  if (!grammar) return [code];
  const result = [];
  let offset = 0;
  for (const { 0: value, index, groups } of code.matchAll(new RegExp(grammar.pattern, "gm"))) {
    if (index > offset) result.push(code.slice(offset, index));
    let kind = Object.keys(groups).find((key) => groups[key] !== undefined);
    if (kind === "key") kind = "name";
    if (kind === "name" && grammar.keywords.has(lang === "sql" ? value.toLowerCase() : value)) kind = "keyword";
    result.push(token(kind, value));
    offset = index + value.length;
  }
  if (offset < code.length) result.push(code.slice(offset));
  return result;
}
