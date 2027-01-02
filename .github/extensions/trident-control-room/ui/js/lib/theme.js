// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/theme.js @ 6c8ed97.
// Adapted: tracker storage keys.

const themeKey = "tracker.theme";
const railKey = "tracker.rail";
const choices = new Set(["system", "light", "dark"]);

function read(browser, key) {
  try {
    return browser.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function getTheme(browser = globalThis.window) {
  const value = read(browser, themeKey);
  return choices.has(value) ? value : "system";
}

function apply(document, value) {
  document.documentElement.toggleAttribute("data-theme", value !== "system");
  if (value !== "system") document.documentElement.setAttribute("data-theme", value);
}

export function setTheme(value, browser = globalThis.window) {
  if (!choices.has(value)) throw new RangeError("Unknown theme choice.");
  apply(browser.document, value);
  try {
    browser.localStorage.setItem(themeKey, value);
  } catch {
    // The choice still applies to the current page when storage is unavailable.
  }
}

export function initTheme(browser = globalThis.window) {
  apply(browser.document, getTheme(browser));
  browser.document.documentElement.setAttribute("data-rail",
    read(browser, railKey) === "collapsed" ? "collapsed" : "expanded");
}
