// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/stage-stepper.js @ 6c8ed97.
// Adapted: tracker factory stages are plain labels read from the job's status file, so the
// stepper shows them as given (no glossary terms) and has no durations: the status file records
// only the current stage, not when each stage started or finished.

import { h } from "../lib/vdom.js";
import { Icon } from "./icons.js";
import { LiveDot } from "./live-dot.js";
import { asList, part, root } from "./shared.js";

/** Colour phase of each tracker factory stage, as Magrathea groups its own stages. */
const phases = {
  intake: "understand", baseline: "understand", spec: "understand",
  design: "design", "design review": "design", "reference tests": "design", "reference review": "design",
  "task loop": "build", "integration test": "verify", acceptance: "verify",
  deliver: "deliver", retrospective: "deliver", "ready for review": "deliver",
};
const phaseRoles = { understand: "product", design: "design", build: "build", verify: "test", deliver: "lead" };
const stateTexts = { done: "Done", current: "Current", pending: "Not started" };

/**
 * One segment per stage, coloured by phase, and a "Stage: X · state" line for the current one.
 * @param {object} props `{stages: [{stage, state: "done"|"current"|"pending"}], status, statusLabel,
 *     lastAt, now}`; `status` is a Magrathea status-badge value for the live dot
 * @returns {object|null} vnode, or null without stages
 */
export function StageStepper(props = {}) {
  const { now, status = "running", statusLabel, lastAt } = props;
  const stages = asList(props.stages);
  if (!stages.length) return null;
  const current = stages.find(stage => stage.state === "current") ?? stages.findLast(stage => stage.state === "done");
  return h("div", root("stage-stepper", props),
    h("ol", { ...part("segments"), "aria-label": "Stages", tabindex: "0" }, stages.map((stage, index) => {
      const phase = Object.hasOwn(phases, stage.stage) ? phases[stage.stage] : "understand";
      return h("li", { key: stage.stage, "data-status": stage.state, "aria-current": stage.state === "current" ? "step" : undefined,
        "aria-label": `${index + 1} of ${stages.length}: ${stage.stage}, ${stateTexts[stage.state] ?? stage.state}`,
        title: stage.stage,
        vars: { "--stage-phase": `var(--phase-${phase})`, "--stage-phase-tint": `var(--role-${phaseRoles[phase]}-bg)` },
      }, h("span", part("label"), Icon({ name: stage.state === "done" ? "check" : undefined, size: 12 }), stage.stage));
    })), current ? h("div", part("current"), "Stage: ", current.stage,
      statusLabel ? [" · ", LiveDot({ status, heartbeatAt: lastAt, now }), " ", statusLabel] : null) : null);
}
