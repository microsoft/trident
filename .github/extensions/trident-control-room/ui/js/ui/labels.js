// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/labels.js @ 6c8ed97.

const labels = {
  "now_state": {"thinking":"Thinking","tool":"Using a tool","queued":"Queued","stalled":"Stalled","idle":"Idle"},
  "agent_state": {"thinking":"Thinking","tool":"Using a tool","waiting":"Waiting","stalled":"Stalled","finished":"Finished"},
  "board_column": {"needs_attention":"Needs attention","todo":"To do","building":"Building","checking":"Checking","in_review":"In review","merging":"Merging","done":"Done"},
  "stage_state": {"done":"Done","current":"In progress","pending":"Pending","failed":"Failed","skipped":"Skipped"},
  "inbox_kind": {"clarification":"Question","escalation":"Review escalation","approval":"Approval","tool_approval":"Tool approval","environment":"Environment","disk_low":"Low disk space","blocker":"Blocker","interface_change":"Interface change","live_run":"Live run"},
  "inbox_status": {"open":"Open","answered":"Answered","closed":"Closed"},
  "milestone_status": {"pending":"Pending","running":"Running","delivered":"Delivered","integrating":"Integrating","integrated":"Integrated","rework":"Needs rework","escalated":"Needs attention","dropped":"Dropped"},
  "trial_state": {"running":"Running","finished":"Finished","cancelled":"Cancelled","stopped":"Stopped"},
  "run_outcome": {"delivered":"Delivered","failed":"Failed","timeout":"Timed out","budget":"Budget exhausted"},
  "preflight_status": {"ok":"Ready","warning":"Warning","failed":"Failed","waived":"Waived"},
  "status_badge": {"running":"Running","needs_you":"Needs you","waiting":"Waiting","stalled":"Stalled","delivered":"Delivered","failed":"Failed","cancelled":"Cancelled","queued":"Queued"},
  "severity": {"info":"Information","notice":"Notice","warning":"Warning","error":"Error","critical":"Critical","success":"Success"}
};

export function label(kind, id) {
  const group = Object.hasOwn(labels, kind) ? labels[kind] : null;
  if (!group || !Object.hasOwn(group, id)) throw new RangeError(`Unknown label ${kind}:${id}`);
  return { short: group[id], long: group[id] };
}
