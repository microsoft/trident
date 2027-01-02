// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

/**
 * The tracker's server-held settings. They live in memory only, so every new server starts
 * with the defaults (transcripts off).
 */

/** The tracker's version, shown on the Settings page's About card. */
export const TRACKER_VERSION = "0.8.0";

/**
 * Create the settings store.
 * @param {{allowTranscripts?: boolean}} [initial] starting values; transcripts are off by default
 * @returns {{get: () => {allowTranscripts: boolean, version: string},
 *   update: (patch: {allowTranscripts?: boolean}) => {allowTranscripts: boolean, version: string},
 *   onChange: (listener: Function) => void}} the store; `update` ignores unknown or non-boolean fields
 */
export function createSettings({ allowTranscripts = false } = {}) {
    const values = { allowTranscripts: allowTranscripts === true };
    const listeners = [];
    const get = () => ({ allowTranscripts: values.allowTranscripts, version: TRACKER_VERSION });
    return {
        get,
        update(patch) {
            const before = values.allowTranscripts;
            if (typeof patch?.allowTranscripts === "boolean") values.allowTranscripts = patch.allowTranscripts;
            if (before !== values.allowTranscripts) for (const listener of listeners) listener(get());
            return get();
        },
        onChange(listener) {
            listeners.push(listener);
        },
    };
}
