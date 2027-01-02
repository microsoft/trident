// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/store.js @ 6c8ed97.

export function createStore(initial) {
  let state = initial;
  const listeners = new Set();
  return {
    get: () => state,
    set(patch) {
      const update = typeof patch === "function" ? patch(state) : patch;
      if (update == null || !Reflect.ownKeys(update).some((key) =>
        Object.prototype.propertyIsEnumerable.call(update, key) &&
        (!Object.hasOwn(state, key) || !Object.is(state[key], update[key])))) return;
      state = { ...state, ...update };
      const current = state;
      for (const listener of [...listeners]) if (listeners.has(listener)) listener(current);
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}
