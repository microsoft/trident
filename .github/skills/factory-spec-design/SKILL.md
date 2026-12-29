---
name: factory-spec-design
description: Formats and quality bar for the software factory's specification (spec.md) and design (design.md, including the task plan). Used by factory-architect to write them and by factory-quality to review them.
---

# Specification and design formats

## Specification (`spec.md`)

```markdown
# <Job title>

## Problem
What is wrong or missing today, with evidence (file and line, observed behaviour, issue link).

## Goals
## Non-goals
Things a reader might expect but that this change deliberately does not do.

## Requirements
- FR-1 ... functional requirements, each testable.
- NFR-1 ... non-functional: compatibility, performance, security, logging, documentation.
- TR-1 ... technical constraints: APIs or formats that must not change, layering rules.

## Acceptance criteria
- AC-1: <observable result>. Verify by: <test or observation at the boundary where it is visible>.

## Interfaces
Public types, functions, wire formats, CLI flags, files or documentation touched, before and after.

## Assumptions
## Open questions
Each with the default the factory will use if nobody answers.
```

Quality bar:

- Every acceptance criterion is observable and names how to verify it, without prescribing the
  implementation.
- Acceptance criterion ids are stable: `AC-1`, `AC-2`, ... in order. A revision never renumbers or
  reuses an id; a dropped criterion keeps its id and is marked dropped, and a new one takes the
  next free number. Reviews and tests refer to these ids.
- Requirements trace to the request; nothing is added that the request did not ask for, except
  what is needed to keep the codebase correct (for example updating documentation that would
  otherwise become wrong).
- When the request offers alternatives (for example "change the docs or change the behaviour"),
  the spec picks one and says why. Prefer the alternative that removes the impact the request
  describes. Choose one that leaves that impact in place (for example documenting a limitation
  instead of fixing it) only when the fix is disproportionate or risky, and say so explicitly.

## Design (`design.md`)

```markdown
# Design: <Job title>

## Current state
How the relevant code works today, with file and line references. Name the existing types,
helpers and patterns the change should reuse.

## Approach
The chosen solution and the alternatives rejected, with reasons.

## Changes
New or changed types, entities, functions and modules, and where each lives in the crate or
package structure. Refactors required first, and why.

## Test strategy
A table mapping each acceptance criterion to the tests that prove it (new or existing), at the
boundary where the behaviour is observable, marking which are reference tests for the test author
and naming the functions, types or commands they exercise. Note any criterion that needs a manual
or environment-dependent check.

## Task plan
| Id | Title | Territory (paths) | Depends on | Done when |
|---|---|---|---|---|
| 1 | ... | crates/foo/src/bar.rs, crates/foo/tests/ | - | AC-1 tests pass; ... |

## Risks
```

Quality bar:

- **Reuse before writing.** The design lists the existing facilities it reuses and justifies any
  new abstraction. Duplicating an existing helper is a design defect.
- **Proportional and narrow.** The design is the smallest one that meets the spec. Restructuring
  existing code needs a reason the change itself supplies (never testability alone). When a
  required test cannot reach the behaviour, extract only the decision into a small private function
  and test that, rather than adding callbacks, dispatch types or other test seams. New and moved
  items have the strictest visibility their callers need; widening, or keeping an unused public
  item for compatibility, needs a named consumer.
- **Placement follows the repository's architecture.** New code goes where the repository's
  layering and module rules say it belongs (see `.factory/repo.md`).
- **Tasks are small and verifiable.** Each task can be implemented and reviewed in one sitting,
  owns a clear territory, and has a concrete "done when". Territories of tasks that may run in
  parallel do not overlap. Tests belong to the same task as the code they test.
- **Every acceptance criterion is covered** by the test strategy.
- **Rework plans** after a failed test round add new task ids; completed task ids are never
  reused.

### Small jobs

For a small job the supervisor writes `spec.md` and a short `design.md` itself, with no architect
and no design review: the problem, the acceptance criteria, the change and its territory, the
tests (which of them are reference tests, and the names they target), the selector output when
there is a test catalog, and this escalation check:

```markdown
## Escalation check
- Changes a public or frozen interface: no
- Changes a schema or persisted data: no
- Changes a security boundary: no
- Non-test files touched: 2 (limit about 5)
Result: stays small
```

Any "yes", or more than about five non-test files, makes the job medium: the architect writes the
design and quality reviews it.
