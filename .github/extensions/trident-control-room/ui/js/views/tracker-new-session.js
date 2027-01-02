// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// The New session page: a form that opens a confirmation dialog (Magrathea's ConfirmDialog on a
// daisyUI modal), and one card per creation request with its status, Stop and Remove worktree.
// Nothing is posted until the dialog's confirm action, which is the only place that sets
// `confirmed: true`; the server refuses a create body without it.

import { trapFocus } from "../lib/focus.js";
import { href } from "../lib/router.js";
import { h } from "../lib/vdom.js";
import { Banner } from "../ui/banner.js";
import { Button } from "../ui/button.js";
import { Card } from "../ui/card.js";
import { EmptyState } from "../ui/empty-state.js";
import { Field } from "../ui/field.js";
import { InlineError } from "../ui/inline-error.js";
import { Cluster, Page, Stack } from "../ui/layout.js";
import { Link } from "../ui/link.js";
import { PageHeader } from "../ui/page-header.js";
import { RelativeTime } from "../ui/relative-time.js";
import { StatusBadge } from "../ui/status-badge.js";
import { TextInput } from "../ui/text-input.js";

const backendLabel = "Copilot CLI (agency)";
const sidebarWarning = "This session won't appear in the app sidebar: "
  + "no app worktree folder was found for this repository.";

/** Card label and StatusBadge status per request status (spec: Interfaces). */
const statuses = {
  confirmed: { label: "confirmed", badge: "delivered" },
  unknown: { label: "unknown, check the session list", badge: "stalled" },
  pending: { label: "waiting for the session", badge: "waiting" },
  failed: { label: "launch failed", badge: "failed" },
};

/** The message of a failed reply, falling back to the HTTP status when the body has none. */
const failure = ({ status, body }) => typeof body?.message === "string" && body.message
  ? body.message : `The request failed (HTTP ${status}).`;
const ok = ({ status }) => status >= 200 && status < 300;

/**
 * Create the New session page controller.
 * @param {object} options
 * @param {{reduced: boolean, post: Function}} options.api page API
 * @param {Function} options.onChange called when local state changes, to redraw
 * @param {() => string} [options.newId] request id generator; one id per dialog opening, so a
 *   repeated confirm in the same dialog is deduplicated by the server
 * @returns {{render: (state: object) => object, stop: () => void}}
 */
export function createNewSessionView({ api, onChange, newId = () => crypto.randomUUID() }) {
  const form = { prompt: "", baseBranch: "main", name: "" };
  let missing = {};
  let dialog = null; // {requestId, busy, error} while the dialog is open
  const busy = {}; // request id -> "stop" | "remove"
  const errors = {}; // request id -> message of the last failed action
  let unavailable = null; // the server's reason creation is off, from the last render
  let stopped = false;
  const redraw = () => { if (!stopped) onChange(); };

  const setValue = name => value => { form[name] = value; redraw(); };

  function open(event) {
    event?.preventDefault();
    // Enter in a field submits even when the button is only aria-disabled.
    if (unavailable) return;
    missing = Object.fromEntries(Object.entries(form).filter(([, value]) => !value.trim())
      .map(([name]) => [name, "Required."]));
    if (!Object.keys(missing).length) dialog = { requestId: newId(), busy: false, error: null };
    redraw();
  }

  const close = () => { dialog = null; redraw(); };

  async function confirm() {
    if (!dialog || dialog.busy) return;
    const current = dialog;
    current.busy = true;
    current.error = null;
    redraw();
    const reply = await api.post("api/session-requests", {
      requestId: current.requestId, ...form, confirmed: true });
    current.busy = false;
    if (dialog !== current) return;
    if (ok(reply)) {
      dialog = null;
      form.prompt = "";
    } else {
      current.error = failure(reply);
    }
    redraw();
  }

  async function act(id, action) {
    busy[id] = action;
    delete errors[id];
    redraw();
    const reply = await api.post(`api/session-requests/${encodeURIComponent(id)}/${action}`, {});
    delete busy[id];
    if (!ok(reply)) errors[id] = failure(reply);
    redraw();
  }

  function ConfirmDialog() {
    return h("div", { class: "modal modal-open" }, h("div", { class: "modal-box", role: "dialog",
      "aria-modal": "true", "aria-labelledby": "new-session-dialog-title",
      ref: node => trapFocus(node, { onEscape: close }) },
    h("h2", { id: "new-session-dialog-title", class: "text-lg" }, "Create this session?"),
    h("ul", null, h("li", null, `Name: ${form.name}`), h("li", null, `Base branch: ${form.baseBranch}`),
      h("li", null, `Backend: ${backendLabel}`), h("li", null, "Uses AI credits"),
      h("li", null, "Runs without interaction, about 3 minutes")),
    InlineError({ message: dialog.error }),
    h("div", { class: "modal-action" },
      Button({ label: "Cancel", onClick: close, disabled: dialog.busy }),
      Button({ label: "Create session", variant: "primary", loading: dialog.busy, onClick: confirm }))));
  }

  function RequestCard(request, now) {
    const status = statuses[request.status] ?? statuses.unknown;
    const actions = [
      request.running ? Button({ label: "Stop", loading: busy[request.id] === "stop",
        onClick: () => act(request.id, "stop") }) : null,
      request.worktreeRemoved ? null : Button({ label: "Remove worktree",
        loading: busy[request.id] === "remove-worktree", onClick: () => act(request.id, "remove-worktree") }),
    ];
    return Card({ key: request.id, title: request.name, subtitle: request.branch, actions: Cluster({ gap: 2 }, actions) },
      Cluster({ gap: 2 }, StatusBadge({ status: status.badge, label: status.label }),
        RelativeTime({ at: request.createdAt, now }),
        request.status === "confirmed" ? Link({ label: "Open session",
          href: href("session", { key: request.expectedSessionId }) }) : null),
      h("div", null, request.worktreeRemoved ? "Worktree removed" : request.worktreePath),
      InlineError({ message: errors[request.id] }));
  }

  return {
    stop: () => { stopped = true; },
    render(state) {
      const header = PageHeader({ title: "New session" });
      if (api.reduced) {
        return Page({ template: "T5" }, header, EmptyState({ message: "Creating sessions needs the full view." }));
      }
      const { snapshot, now } = state;
      const creation = snapshot?.creation;
      unavailable = creation?.available === false ? creation.reason || "Session creation is unavailable." : null;
      const requests = snapshot?.requests ?? [];
      const fields = h("form", { onSubmit: open, novalidate: true }, Stack({ gap: 4 },
        Field({ id: "new-session-prompt", label: "Prompt", error: missing.prompt },
          h("textarea", { id: "new-session-prompt", class: "textarea", rows: 5, value: form.prompt,
            onInput: event => setValue("prompt")(event.currentTarget.value) })),
        Field({ id: "new-session-base", label: "Base branch", error: missing.baseBranch },
          TextInput({ id: "new-session-base", value: form.baseBranch, onInput: setValue("baseBranch") })),
        Field({ id: "new-session-name", label: "Name", error: missing.name,
          help: "Used for the branch and worktree folder" },
        TextInput({ id: "new-session-name", value: form.name, onInput: setValue("name") })),
        h("div", null, `Backend: ${backendLabel}`),
        creation?.worktreeFolder ? h("div", null, `Worktree folder: ${creation.worktreeFolder}`) : null,
        creation?.sidebar === false ? Banner({ severity: "warning", message: sidebarWarning }) : null,
        Button({ label: "Create session\u2026", variant: "primary", type: "submit", disabledReason: unavailable ?? undefined,
          disabled: Boolean(unavailable) })));
      return Page({ template: "T5" }, header, fields,
        h("h2", null, "Requests"),
        requests.length ? Stack({ gap: 3 }, requests.map(request => RequestCard(request, now)))
          : EmptyState({ message: "No session requests yet." }),
        dialog ? ConfirmDialog() : null);
    },
  };
}
