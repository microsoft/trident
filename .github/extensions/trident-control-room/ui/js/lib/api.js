// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/api.js @ 6c8ed97.
// Adapted: the tracker serves its API under the page's own capability path, so requests use
// relative `api/...` paths, and writes carry the CSRF value only the full view's page holds.

/**
 * Create the page's API client.
 * @param {object} [options]
 * @param {Document} [options.document] the page document, read once for the CSRF meta tag
 * @param {Function} [options.fetch] transport, `globalThis.fetch` by default
 * @returns {{reduced: boolean, get: (path: string) => Promise<{status: number, body: any}>,
 *   post: (path: string, json: object) => Promise<{status: number, body: any}>,
 *   openFull: () => Promise<{status: number, body: any}>}}
 *   `reduced` is true when the page has no CSRF value, i.e. it was opened with the reduced URL.
 *   A network failure resolves to `{status: 0, body: null}` so callers keep their last good state.
 */
export function createApi({ document = globalThis.document, fetch: transport = (...args) => globalThis.fetch(...args) } = {}) {
  const csrf = document?.querySelector('meta[name="tracker-csrf"]')?.getAttribute("content") ?? "";

  async function request(path, init) {
    try {
      const response = await transport(path, { cache: "no-store", ...init });
      const json = response.headers.get("content-type")?.startsWith("application/json");
      return { status: response.status, body: json ? await response.json() : null };
    } catch {
      return { status: 0, body: null };
    }
  }

  return {
    reduced: csrf === "",
    get: path => request(path),
    post: (path, json) => request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Tracker-CSRF": csrf },
      body: JSON.stringify(json),
    }),
    // The reduced page has no CSRF value; this one route accepts the X-Tracker-Open header
    // instead, and the server answers only whether it opened the browser, never the URL.
    openFull: () => request("api/open-full", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Tracker-Open": "1" },
      body: "{}",
    }),
  };
}
