// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/views/settings.js @ 6c8ed97.
// Adapted: the same page header + Tabs structure, with the tracker's tabs (Appearance, Transcripts,
// Refresh, About) in place of Magrathea's; no form layout or account sections. The current tab is
// page state rather than a route parameter, because the tracker's router has no query string.

import { h } from "../lib/vdom.js";
import { Card } from "../ui/card.js";
import { Field } from "../ui/field.js";
import { InlineError } from "../ui/inline-error.js";
import { Page, Stack } from "../ui/layout.js";
import { PageHeader } from "../ui/page-header.js";
import { Select } from "../ui/select.js";
import { onChecked } from "../ui/shared.js";
import { Tabs } from "../ui/tabs.js";

/** The Settings tabs, in Magrathea's order: general settings first, About last. */
const tabs = [
  { id: "appearance", label: "Appearance" },
  { id: "transcripts", label: "Transcripts" },
  { id: "refresh", label: "Refresh" },
  { id: "about", label: "About" },
];

/** Theme choices, as Magrathea's General tab offers them. */
const themeOptions = [
  { value: "system", label: "Use system setting" },
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
];

/** Page refresh choices, in milliseconds; the first is the default. */
export const refreshOptions = [
  { value: "3000", label: "Every 3 seconds" },
  { value: "10000", label: "Every 10 seconds" },
  { value: "30000", label: "Every 30 seconds" },
  { value: "60000", label: "Every minute" },
];

/**
 * The Allow transcripts switch. It is server-held, so the reduced view (which may not change
 * server state) shows it disabled with a note.
 * @param {{settings: object|null, reduced: boolean, error: string|null, onChange: Function}} props
 * @returns {object} vnode
 */
function TranscriptSwitch({ settings, reduced, error, onChange }) {
  const id = "settings-allow-transcripts";
  const help = reduced ? "Change this in the full view."
    : "Lets the full view read a session's transcript after you choose Show transcript. Off by default, and off again whenever the Control Room restarts.";
  return Field({ id, label: "Allow transcripts", help, error },
    h("input", { id, type: "checkbox", class: "toggle", role: "switch",
      checked: settings?.allowTranscripts === true, disabled: reduced || !settings,
      onChange: onChecked(onChange) }));
}

/**
 * The About tab: the tracker's version, in a Version card as Magrathea's About tab shows it.
 * @param {object|null} settings the server's settings, null until read
 * @returns {object} vnode
 */
function about(settings) {
  return Stack({ gap: 5 }, settings
    ? Card({ title: "Version" }, h("p", { class: "tracker-settings-about" }, `Trident Control Room version ${settings.version}`))
    : InlineError({ message: "The Control Room's settings could not be read." }));
}

/**
 * The Settings page: a page header, then Tabs, then the current tab's rows, as Magrathea lays it out.
 * @param {{state: object, actions: object, reduced: boolean}} props `state.settings` is the
 *        server's `{allowTranscripts, version}` (null until read); `state.refreshMs` the page's poll
 *        interval; `state.settingsTab` the current tab id (Appearance when unset or unknown);
 *        `actions.settingsTab(id)` switches tabs
 * @returns {object} vnode
 */
export function SettingsView({ state, actions, reduced }) {
  const { settings = null, settingsError = null, theme, refreshMs } = state;
  const tab = tabs.some(({ id }) => id === state.settingsTab) ? state.settingsTab : tabs[0].id;
  const content = () => {
    if (tab === "appearance") {
      return Stack({ gap: 5 },
        Field({ id: "settings-theme", label: "Theme", help: "Applies to this browser only." },
          Select({ id: "settings-theme", options: themeOptions, value: theme, onChange: actions.theme })));
    }
    if (tab === "transcripts") {
      return Stack({ gap: 5 },
        TranscriptSwitch({ settings, reduced, error: settingsError, onChange: actions.allowTranscripts }));
    }
    if (tab === "refresh") {
      return Stack({ gap: 5 },
        Field({ id: "settings-refresh", label: "Refresh the page", help: "How often this page reads the Control Room. Applies to this browser only." },
          Select({ id: "settings-refresh", options: refreshOptions, value: String(refreshMs),
            onChange: value => actions.refreshInterval(Number(value)) })));
    }
    return about(settings);
  };
  const page = Page({ template: "T5" }, PageHeader({ title: "Settings" }),
    // Gap 6 and the form-width column (settings.css) match Magrathea's FormLayout around its Tabs.
    Stack({ gap: 6 },
      Tabs({ label: "Settings", current: tab, items: tabs, onChange: actions.settingsTab }),
      h("div", { role: "tabpanel", "aria-label": tabs.find(({ id }) => id === tab).label }, content())));
  return { ...page, props: { ...page.props, class: `${page.props.class} tracker-settings-page` } };
}