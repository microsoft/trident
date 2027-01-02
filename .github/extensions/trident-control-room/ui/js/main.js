// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/main.js @ 6c8ed97.
// Adapted: the tracker has no sign-in, stream, toasts, search or alert strip. It polls one
// snapshot endpoint and renders the same rail, top bar and app shell around its views.

import { createApi } from "./lib/api.js";
import { focusHeading } from "./lib/focus.js";
import { href, match, routes, start } from "./lib/router.js";
import { createStore } from "./lib/store.js";
import { getTheme, initTheme, setTheme } from "./lib/theme.js";
import { render } from "./lib/vdom.js";
import { AppShell } from "./ui/app-shell.js";
import { Banner } from "./ui/banner.js";
import { Button } from "./ui/button.js";
import { Rail } from "./ui/rail.js";
import { TopBar } from "./ui/top-bar.js";
import { AgentsView } from "./views/agents.js";
import { FactoriesView } from "./views/factories.js";
import { FactoryView } from "./views/factory.js";
import { OverviewView } from "./views/overview.js";
import { PlaceholderView } from "./views/placeholder.js";
import { createSessionView } from "./views/session.js";
import { refreshOptions, SettingsView } from "./views/settings.js";
import { SourcesView } from "./views/sources.js";
import { createNewSessionView } from "./views/tracker-new-session.js";

/** Default poll interval: the same cadence as the service's fastest source. */
const defaultPollMs = 3000;
const railKey = "tracker.rail";
const refreshKey = "tracker.refresh";
const reducedMessage = "This is the reduced view: session titles and transcripts are hidden and nothing can be changed.";

const browser = globalThis.window;
const root = document.documentElement;
initTheme(browser);
const api = createApi({ document });
const container = document.querySelector("#panel");

/** The saved refresh interval, or the default when none (or an unknown one) is saved. */
function savedRefresh() {
  let saved = null;
  try { saved = browser.localStorage.getItem(refreshKey); } catch { /* storage may be blocked in a webview */ }
  return refreshOptions.some(({ value }) => value === saved) ? Number(saved) : defaultPollMs;
}

const store = createStore({
  location: match(browser.location.hash) ?? match("#/agents"),
  snapshot: null,
  failed: false,
  now: Date.now(),
  theme: getTheme(browser),
  collapsed: root.getAttribute("data-rail") === "collapsed",
  drawerOpen: false,
  accountOpen: false,
  // Agents page state, kept across polls so a refresh does not reset filters or the drawer.
  filters: {},
  selected: null,
  detail: null,
  // Server-held settings ({allowTranscripts, version}), read with every poll.
  settings: null,
  settingsError: null,
  refreshMs: savedRefresh(),
  // The Settings page's current tab id; unset shows the first tab.
  settingsTab: null,
  // Result of the reduced banner's Open full view action, shown in the banner.
  openResult: null,
});

const actions = {
  collapse(collapsed) {
    const rail = collapsed ? "collapsed" : "expanded";
    root.setAttribute("data-rail", rail);
    try { browser.localStorage.setItem(railKey, rail); } catch { /* storage may be blocked in a webview */ }
    store.set({ collapsed });
  },
  theme(theme) {
    setTheme(theme, browser);
    store.set({ theme });
  },
  menu: drawerOpen => store.set({ drawerOpen, accountOpen: false }),
  closeMenu: () => store.set({ drawerOpen: false }),
  account: accountOpen => store.set({ accountOpen }),
  refresh: () => { void poll(); },
  filter: (name, value) => store.set(state => ({ filters: { ...state.filters, [name]: value } })),
  // A cloud row's detail is read on demand when its drawer opens; a late answer for a row that is
  // no longer selected is dropped. A rejected request or a 5xx marks the detail `failed` so the
  // drawer stops showing "Loading details…".
  select: selected => {
    store.set({ selected, detail: null });
    if (!store.get().snapshot?.sessions?.find(row => row.key === selected)?.cloud) return;
    const settle = detail => {
      if (store.get().selected === selected) store.set({ detail: { key: selected, ...detail } });
    };
    api.get(`api/sessions/${selected}`).then(({ status, body }) => {
      settle(status >= 500 ? { body: null, failed: true } : { body: status === 200 ? body?.detail ?? null : null });
    }, () => settle({ body: null, failed: true }));
  },
  settingsTab: settingsTab => store.set({ settingsTab }),
  async allowTranscripts(allowTranscripts) {
    const { status, body } = await api.post("api/settings", { allowTranscripts });
    if (status >= 200 && status < 300 && body) store.set({ settings: body, settingsError: null });
    else store.set({ settingsError: "The setting could not be changed." });
    void poll();
  },
  refreshInterval(refreshMs) {
    try { browser.localStorage.setItem(refreshKey, String(refreshMs)); } catch { /* storage may be blocked */ }
    store.set({ refreshMs });
    schedule();
  },
  async openFull() {
    const { status, body } = await api.openFull();
    store.set({ openResult: status === 200 && body?.opened === true ? "opened" : "failed" });
  },
};

// The Session view owns a transcript controller; it is created per visited key and stopped on
// leaving, so no transcript request outlives the page that asked for it. The New session page
// uses the same slot for its form and dialog state.
let session = null;

/** The repository slug for the breadcrumb, taken from the first row, as the rows carry it. */
function repoSlug(snapshot) {
  return snapshot?.sessions?.find(row => row?.repository?.slug)?.repository.slug ?? "Trident Control Room";
}

/** The factory page's routes; the rail highlights Factories on them. */
const factoryRoutes = new Set(["factory", "factory-tab"]);

function view(state) {
  const { route, params } = state.location;
  if (route.id === "agents") return AgentsView({ state, actions, reduced: api.reduced });
  if (route.id === "session" || route.id === "new-session") return session.render(state);
  if (route.id === "overview") return OverviewView({ state, actions });
  if (route.id === "factories") return FactoriesView({ state, actions });
  if (factoryRoutes.has(route.id)) return FactoryView({ state, actions });
  if (route.id === "sources") return SourcesView({ state, actions });
  if (route.id === "settings") return SettingsView({ state, actions, reduced: api.reduced });
  return PlaceholderView({ title: route.title, failed: state.failed, snapshot: state.snapshot, params });
}

function draw(state) {
  const { route } = state.location;
  const crumbs = [{ label: repoSlug(state.snapshot), href: href("agents") },
    ...(factoryRoutes.has(route.id) ? [{ label: "Factories", href: href("factories") }] : []), { label: route.title }];
  const current = ["session", "new-session"].includes(route.id) ? "agents" : factoryRoutes.has(route.id) ? "factories" : route.id;
  const rail = Rail({ current, collapsed: state.collapsed,
    drawerOpen: state.drawerOpen, onToggle: actions.collapse, onClose: actions.closeMenu });
  const topBar = TopBar({ crumbs, theme: state.theme, menuOpen: state.drawerOpen, accountOpen: state.accountOpen,
    onTheme: actions.theme, onMenu: actions.menu, onAccount: actions.account, onRefresh: actions.refresh });
  const alert = api.reduced ? ReducedBanner(state.openResult) : null;
  render(AppShell({ rail, topBar, alert }, view(state)), container);
}

/** The reduced view's banner, with the action that opens the full view in the user's browser. */
function ReducedBanner(openResult) {
  const result = openResult === "opened" ? " Opened the full view in your browser."
    : openResult === "failed" ? " The full view could not be opened; run standalone.mjs from the checkout instead." : "";
  return Banner({ severity: "info", message: reducedMessage + result,
    action: Button({ label: "Open full view in browser", size: "sm", onClick: () => { void actions.openFull(); } }) });
}

/** Fetch the snapshot and settings; a failure keeps the last good ones and only flags the page. */
async function poll() {
  const [{ status, body }, settings] = await Promise.all([api.get("api/snapshot"), api.get("api/settings")]);
  const read = settings.status >= 200 && settings.status < 300 && settings.body ? { settings: settings.body } : {};
  if (status >= 200 && status < 300 && body) store.set({ ...read, snapshot: body, failed: false, now: Date.now() });
  else store.set({ ...read, failed: true, now: Date.now() });
}

/** (Re)start polling at the chosen interval. */
let timer = null;
function schedule() {
  if (timer !== null) clearInterval(timer);
  timer = setInterval(poll, store.get().refreshMs);
}

store.subscribe(draw);
start((location) => {
  session?.stop();
  session = null;
  const next = location ?? { route: routes.find(({ id }) => id === "agents"), params: {} };
  if (next.route.id === "session") {
    session = createSessionView({ api, key: next.params.key, onChange: () => draw(store.get()) });
  }
  if (next.route.id === "new-session") {
    session = createNewSessionView({ api, onChange: () => draw(store.get()) });
  }
  store.set({ location: next, drawerOpen: false, selected: null, detail: null });
  draw(store.get());
  focusHeading(container);
}, browser);
draw(store.get());
void poll();
schedule();
