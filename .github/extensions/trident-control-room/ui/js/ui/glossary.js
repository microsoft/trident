// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/ui/glossary.js @ 6c8ed97.

export { label } from "./labels.js";

const panelDefinitions = Object.freeze({
  task: { short: "Task", long: "One piece of work a factory builds and checks" },
  stage: { short: "Stage", long: "One step a factory goes through to deliver a change" },
  role: { short: "Role", long: "The job an agent performs, such as coder or reviewer" },
});

export function definition(noun) {
  return Object.hasOwn(panelDefinitions, noun) ? panelDefinitions[noun] : term("entity", noun);
}

export function roleIds() {
  return Object.keys(terms.role);
}

// Keep this table in JSON syntax so the Rust vocabulary test can read it without Node.
const terms = {
  "entity": {
    "product": {"short": "Product", "long": "What is being built: one codebase or app"},
    "factory": {"short": "Factory", "long": "One request turned into a reviewed, tested change"},
    "program": {"short": "Program", "long": "A large request split into milestones, each built by its own factory"},
    "milestone": {"short": "Milestone", "long": "One part of a program, built by a child factory"}
  },
  "size": {
    "small": {"short": "Small", "long": "Small"},
    "full": {"short": "Full", "long": "Full"},
    "mega": {"short": "Large (program)", "long": "Large (program)"}
  },
  "role": {
    "router": {"short": "Request router", "long": "Request router"},
    "supervisor": {"short": "Lead", "long": "Lead"},
    "product_manager": {"short": "Product manager", "long": "Product manager"},
    "architect": {"short": "Architect", "long": "Architect"},
    "chief_architect": {"short": "Chief architect", "long": "Chief architect"},
    "director": {"short": "Program lead", "long": "Program lead"},
    "milestone_planner": {"short": "Milestone planner", "long": "Milestone planner"},
    "coder": {"short": "Coder", "long": "Coder"},
    "quality_coordinator": {"short": "Quality reviewer", "long": "Quality reviewer"},
    "design_reviewer": {"short": "Design reviewer", "long": "Design reviewer"},
    "test_coordinator": {"short": "Test lead", "long": "Test lead"},
    "integration_tester": {"short": "Integration tester", "long": "Integration tester"},
    "verifier": {"short": "Check author", "long": "Check author"},
    "scenario_judge": {"short": "Scenario judge", "long": "Scenario judge"},
    "ui_reviewer": {"short": "Interface reviewer", "long": "Interface reviewer"},
    "solo": {"short": "Solo agent", "long": "Solo agent"}
  },
  "stage": {
    "preflight": {"short": "Getting ready", "long": "Checking the environment"},
    "intake": {"short": "Understanding", "long": "Understanding the request"},
    "spec": {"short": "Spec", "long": "Writing the spec"},
    "design": {"short": "Design", "long": "Designing the change"},
    "architecture": {"short": "Architecture", "long": "Designing the program"},
    "milestone_plan": {"short": "Planning", "long": "Planning milestones"},
    "approval": {"short": "Approval", "long": "Waiting for your approval"},
    "task_loop": {"short": "Building", "long": "Building the tasks"},
    "execution": {"short": "Building", "long": "Building the milestones"},
    "test": {"short": "Testing", "long": "Running the full test suite"},
    "integration_test": {"short": "Integration", "long": "Testing the milestones together"},
    "ui_walkthrough": {"short": "Walkthrough", "long": "Trying out the interface"},
    "acceptance": {"short": "Final check", "long": "Checking the result against the request"},
    "delivered": {"short": "Delivered", "long": "Delivered to the branch"}
  },
  "status": {
    "queued": {"short": "Queued", "long": "Waiting to start"},
    "running": {"short": "Running", "long": "Work is in progress"},
    "waiting_for_human": {"short": "Needs you", "long": "Waiting for your response"},
    "paused": {"short": "Waiting", "long": "Waiting"},
    "stalled": {"short": "Stalled", "long": "Work has stopped making progress"},
    "delivered": {"short": "Delivered", "long": "Delivered to the branch"},
    "failed": {"short": "Failed", "long": "The factory could not deliver the change"},
    "cancelled": {"short": "Cancelled", "long": "Work was cancelled"}
  },
  "pause_reason": {
    "disk_hard": {"short": "Low disk space", "long": "There is not enough disk space to continue"},
    "environment": {"short": "Environment issue", "long": "The environment needs attention before work can continue"},
    "operator": {"short": "Paused by an operator", "long": "An operator paused the factory"},
    "quota": {"short": "Quota reached", "long": "Work reached its quota"}
  },
  "task_status": {
    "pending": {"short": "Pending", "long": "The task has not started"},
    "blocked": {"short": "Blocked", "long": "The task is waiting for a prerequisite"},
    "coding": {"short": "Coding", "long": "Implementing the task"},
    "checking": {"short": "Checking", "long": "Running the task checks"},
    "reviewing": {"short": "Reviewing", "long": "Reviewing the task changes"},
    "approved": {"short": "Approved", "long": "The task passed review"},
    "integrating": {"short": "Integrating", "long": "Integrating the task changes"},
    "integrated": {"short": "Integrated", "long": "The task changes were integrated"},
    "escalated": {"short": "Escalated", "long": "The task needs your attention"},
    "failed": {"short": "Failed", "long": "The task could not be completed"},
    "skipped": {"short": "Skipped", "long": "The task was skipped"}
  },
  "severity": {
    "info": {"short": "Info", "long": "Information"},
    "notice": {"short": "Notice", "long": "Notice"},
    "warning": {"short": "Warning", "long": "Warning"},
    "error": {"short": "Error", "long": "Error"},
    "critical": {"short": "Critical", "long": "Critical issue"}
  },
  "finding_priority": {
    "p0": {"short": "P0", "long": "Priority 0 finding"},
    "p1": {"short": "P1", "long": "Priority 1 finding"},
    "p2": {"short": "P2", "long": "Priority 2 finding"}
  },
  "model_family": {
    "claude": {"short": "Claude", "long": "Claude"},
    "gpt": {"short": "GPT", "long": "GPT"},
    "gemini": {"short": "Gemini", "long": "Gemini"},
    "grok": {"short": "Grok", "long": "Grok"},
    "mai": {"short": "MAI", "long": "MAI"},
    "other": {"short": "Other", "long": "Other model family"}
  }
};

export function term(kind, id) {
  if (!Object.hasOwn(terms, kind) || !Object.hasOwn(terms[kind], id)) {
    throw new RangeError(`Unknown glossary term: ${kind}/${id}`);
  }
  const {short, long} = terms[kind][id];
  return {short, long};
}
