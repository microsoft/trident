// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/overlay.js @ 6c8ed97.

import { trapFocus } from "../lib/focus.js";

export const overlayFocus = node => trapFocus(node, {
  onEscape: () => node.querySelector("[data-overlay-close]")?.click(),
});
