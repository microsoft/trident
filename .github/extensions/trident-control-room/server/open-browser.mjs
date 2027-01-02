// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { spawn } from "node:child_process";

/**
 * The platform command that hands a URL to the user's default browser.
 * @param {string} url the page to open
 * @returns {[string, string[]]} the program and its arguments
 */
function browserCommand(url) {
    if (process.platform === "win32") return ["rundll32.exe", ["url.dll,FileProtocolHandler", url]];
    if (process.platform === "darwin") return ["open", [url]];
    return ["xdg-open", [url]];
}

/**
 * Open `url` in the user's default browser. The URL carries the full-view token, so it is passed
 * as one argument with no shell (nothing in it is interpreted) and never logged.
 * @param {string} url the full-view URL
 * @returns {Promise<{opened: boolean}>} whether the opener started; failures are reported, not thrown
 */
export function openBrowser(url) {
    const [program, args] = browserCommand(url);
    return new Promise((resolve) => {
        try {
            const child = spawn(program, args, { detached: true, stdio: "ignore", shell: false, windowsHide: true });
            child.once("error", () => resolve({ opened: false }));
            child.once("spawn", () => {
                child.unref();
                resolve({ opened: true });
            });
        } catch {
            resolve({ opened: false });
        }
    });
}
