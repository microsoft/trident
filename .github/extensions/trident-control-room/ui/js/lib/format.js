// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/format.js @ 6c8ed97.

const integer = new Intl.NumberFormat("en", { maximumFractionDigits: 0 });
const compact = new Intl.NumberFormat("en", { maximumFractionDigits: 1, notation: "compact" });
const local = new Intl.DateTimeFormat("en", {
  year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit",
});
const units = [[86400, "d"], [3600, "h"], [60, "min"], [1, "s"]];
const validNumber = (value) => Number.isFinite(value) && value >= 0;

function date(at) {
  if (typeof at !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/i.test(at)) return null;
  const value = new Date(at);
  if (!Number.isFinite(value.getTime())) return null;
  const year = Number(at.slice(0, 4));
  const month = Number(at.slice(5, 7));
  const day = Number(at.slice(8, 10));
  const check = new Date(0);
  check.setUTCFullYear(year, month - 1, day);
  return check.getUTCDate() === day && check.getUTCMonth() === month - 1 &&
    Number(at.slice(11, 13)) < 24 ? value : null;
}

export function duration(secs) {
  if (!validNumber(secs)) return "";
  let remaining = Math.floor(secs);
  const parts = [];
  for (const [size, unit] of units) {
    if (remaining < size) continue;
    parts.push(`${integer.format(Math.floor(remaining / size))} ${unit}`);
    remaining %= size;
    if (parts.length === 2 || (size === 3600 && remaining < 60) || (size === 86400 && remaining < 3600)) break;
  }
  return parts.join(" ") || "0 s";
}

export function relativeTime(at, now = Date.now()) {
  const value = date(at);
  if (!value || !Number.isFinite(now)) return "";
  const seconds = Math.floor((now - value.getTime()) / 1000);
  if (seconds < 60) return "just now";
  const [size, unit] = units.find(([size]) => seconds >= size);
  return `${integer.format(Math.floor(seconds / size))} ${unit} ago`;
}

export function absoluteTime(at) {
  const value = date(at);
  if (!value) return "";
  const offset = -value.getTimezoneOffset();
  const two = (n) => String(n).padStart(2, "0");
  return `${local.format(value)} UTC${offset < 0 ? "-" : "+"}${two(Math.floor(Math.abs(offset) / 60))}:${two(Math.abs(offset) % 60)}`;
}

export function count(n) {
  return validNumber(n) ? integer.format(n || 0) : "";
}

export function tokens(n) {
  return validNumber(n) ? compact.format(n || 0).toLowerCase() : "";
}

export function shortHash(hash) {
  return typeof hash === "string" && /^[a-f\d]{7,64}$/i.test(hash) && !/\s/.test(hash) ? hash.slice(0, 8) : "";
}
