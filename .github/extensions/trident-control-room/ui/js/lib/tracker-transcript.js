// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// The Session page's transcript controller. Nothing is read until show(); hide() and stop()
// end polling, and a timer that fires after either one neither reads nor reschedules.

/**
 * Create a transcript controller for one session.
 * @param {object} options
 * @param {{get: Function, post: Function}} options.api page API returning `{status, body}`
 * @param {string} options.key session row key
 * @param {number} [options.intervalMs] poll interval
 * @param {Function} [options.schedule] timer scheduler, `setTimeout` by default
 * @param {Function} [options.cancel] timer canceller, `clearTimeout` by default
 * @param {Function} [options.onChange] called after every state change
 * @returns {{state: {shown: boolean, entries: object[], next: number, error: string|null},
 *   show: () => Promise<void>, hide: () => Promise<void>, stop: () => void}}
 */
export function createTranscript({ api, key, intervalMs = 3000, schedule = setTimeout, cancel = clearTimeout,
  onChange = () => {} }) {
  const path = `api/sessions/${encodeURIComponent(key)}/transcript`;
  const state = { shown: false, entries: [], next: 0, error: null };
  let timer = null;
  // Each show() starts a new generation; a read from an older one is discarded.
  let generation = 0;

  const halt = () => {
    generation += 1;
    if (timer !== null) cancel(timer);
    timer = null;
  };

  async function read(token) {
    if (!state.shown || token !== generation) return;
    timer = null;
    let response;
    try {
      response = await api.get(`${path}?after=${state.next}`);
    } catch {
      response = { status: 0 };
    }
    if (!state.shown || token !== generation) return;
    if (response.status === 403) {
      state.error = "off";
      onChange(state);
      return;
    }
    if (response.status >= 200 && response.status < 300) {
      state.error = null;
      const entries = Array.isArray(response.body?.entries) ? response.body.entries : [];
      state.entries = [...state.entries, ...entries];
      if (Number.isInteger(response.body?.next)) state.next = response.body.next;
    } else {
      state.error = "failed";
    }
    onChange(state);
    timer = schedule(() => { void read(token); }, intervalMs);
  }

  return {
    state,
    async show() {
      halt();
      const token = generation;
      const response = await api.post(path, { show: true });
      if (token !== generation) return;
      if (!(response.status >= 200 && response.status < 300)) {
        state.error = response.status === 403 ? "off" : "failed";
        onChange(state);
        return;
      }
      Object.assign(state, { shown: true, entries: [], next: 0, error: null });
      onChange(state);
      await read(token);
    },
    async hide() {
      halt();
      Object.assign(state, { shown: false, entries: [], next: 0, error: null });
      onChange(state);
      await api.post(path, { show: false });
    },
    stop() {
      halt();
    },
  };
}
