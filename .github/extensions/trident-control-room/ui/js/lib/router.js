// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/router.js @ 6c8ed97.

// The tracker's hash router: the same href/match/start shape as Magrathea's, with the tracker's
// routes. Views are imported statically by main.js, so a route only names its id and title.

const entry = (id, path, title, template) => ({ id, path, title, template });

/** Every tracker route; "products" is reachable but not on the rail. */
export const routes = [
  entry("overview", "/", "Overview", "T2"),
  entry("agents", "/agents", "Agents", "T6"),
  entry("session", "/sessions/:key", "Session", "T3"),
  entry("factories", "/factories", "Factories", "T1"),
  entry("factory", "/factories/:key", "Factory", "T3"),
  entry("factory-tab", "/factories/:key/:tab", "Factory", "T3"),
  entry("sources", "/sources", "Sources", "T1"),
  entry("settings", "/settings", "Settings", "T5"),
  entry("products", "/products", "Products", "T1"),
  entry("new-session", "/new-session", "New session", "T5"),
];

/**
 * The hash for a route.
 * @param {string} id route id
 * @param {Record<string, string>} [params] path parameters
 * @returns {string}
 */
export function href(id, params = {}) {
  const route = routes.find(route => route.id === id);
  if (!route) throw new RangeError("Unknown tracker route.");
  const path = route.path.split("/").map(part => {
    if (!part.startsWith(":")) return part;
    const value = params[part.slice(1)];
    if (typeof value !== "string" || value === "") throw new RangeError("Invalid route parameter.");
    return encodeURIComponent(value);
  }).join("/");
  return `#${path || "/"}`;
}

/**
 * Match a location hash to a route.
 * @param {string} hash e.g. "#/sessions/abc"
 * @returns {{route: object, params: Record<string, string>} | null}
 */
export function match(hash) {
  if (typeof hash !== "string") return null;
  const source = hash === "" || hash === "#" ? "/" : hash.replace(/^#/, "").split("?")[0];
  if (!source.startsWith("/")) return null;
  let values;
  try {
    values = source.split("/").map(decodeURIComponent);
  } catch (error) {
    if (!(error instanceof URIError)) throw error;
    return null;
  }
  for (const route of routes) {
    const parts = route.path.split("/");
    if (route.path === "/" ? source !== "/" : parts.length !== values.length) continue;
    const params = {};
    const matched = parts.every((part, index) => {
      if (!part.startsWith(":")) return part === values[index];
      if (!values[index]) return false;
      params[part.slice(1)] = values[index];
      return true;
    });
    if (matched) return { route, params };
  }
  return null;
}

/**
 * Call onRoute with the current match now and on every hash change.
 * @param {Function} onRoute receives the match, or null for an unknown hash
 * @returns {Function} stops listening
 */
export function start(onRoute, browser = globalThis.window) {
  const notify = () => onRoute(match(browser.location.hash));
  browser.addEventListener("hashchange", notify);
  notify();
  return () => browser.removeEventListener("hashchange", notify);
}