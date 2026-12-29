---
name: factory-review
description: Review and test-adequacy rubric for the software factory. Used by factory-quality for design, reference test and code reviews, by factory-test-author when writing reference tests, and by factory-tester for integration verification. Covers severity, verdict rules, convergence, test skepticism and mutation probes.
---

# Review and test rubric

## What to check, in priority order

1. **Correctness.** Does the change do what the task and the acceptance criteria require,
   including error paths and edge cases named in the spec?
2. **Design adherence.** Does it follow `design.md`: the planned types, placement, reuse and
   territory? Unplanned structure needs a reason.
3. **Tests.** Do the tests prove the behaviour, or merely run the code? (See below.)
4. **Repository conventions.** The repository's own agent and contribution guidance (see
   `.factory/repo.md`): error handling, logging, module layout, naming, documentation.
5. **Code quality.** Reuse, proportionality, visibility and documentation, checked as described
   below, plus dead code and unclear names.

## Code-quality checks

Do these on every code review, from the diff itself, not from the coder's summary:

- **Duplication.** For each new helper or block of logic, search the codebase for an existing
  facility that does the same job. A second implementation of existing behaviour is blocking:
  name the existing facility and require the change to reuse or extend it.
- **Proportionality.** Compare the diff with what the design planned. Restructuring of existing
  code the design did not ask for (extracted functions, new closures or generics, reshaped
  control flow), including restructuring done only for testability, is major: require it reverted
  or justified in the design. A diff far larger than the problem warrants is major even when
  each piece looks reasonable; say which parts are not needed.
- **Visibility.** List every item the diff adds or widens to `pub`, `pub(crate)` or a
  re-export, and search for its users. Visibility wider than its actual users need is major,
  unless the item is a documented public interface or has a consumer outside the repository.
  This includes keeping an item public "for compatibility" when nothing outside the repository
  uses it.
- **Documentation.** List every new module, type, function, method and constant. A missing doc
  comment, or one that only restates the name, is major. Logic a reader would not expect (an
  ordering requirement, a race being avoided, a security check) without an explaining comment is
  major. These apply even if the repository's review etiquette tells human reviewers not to ask
  for documentation: that etiquette is about comment noise on pull requests, not about what the
  factory delivers.

Follow the repository's own review guidance on what not to comment on. Do not ask for changes
that are matters of taste.

## Severity and verdicts

| Severity | Meaning | Blocks approval |
|---|---|---|
| blocking | Wrong behaviour, missing required behaviour, a test that cannot fail, a design or territory violation, a convention the repository marks as mandatory. | Yes |
| major | A real defect or risk that should be fixed in this change but is not wrong behaviour. | Yes in rounds 1-2; in round 3 the supervisor decides. |
| minor | An improvement worth noting. | No |

- **Scope.** Every blocking and major finding names what it breaks, in the outcome's `breaks`
  field: an acceptance criterion id from `spec.md` (`AC-2`); `regression`, existing behaviour
  that worked on the base revision; `introduced`, a new defect in new code that no criterion
  covers; `design`, a departure from `design.md` or the repository's architecture; or
  `convention:<rule>`, a repository standard, naming the rule. A finding that breaks none of these
  is minor. Hardening of behaviour the
  change did not touch (pre-existing weaknesses in adjacent code, extra validation the spec does
  not ask for) is minor and becomes a suggested follow-up, even when it is a genuine
  improvement. Growing the change to absorb it costs review rounds and risks new regressions.
- `approve` when there are no blocking or major findings. Say so explicitly; minor findings may
  accompany an approval.
- `request_changes` otherwise. Every finding names the place, the problem with evidence, and the
  required fix.
- Review the exact current state of the working tree, not an earlier one.

## Convergence

- Round 2 or later: first re-check each earlier finding and say whether it is fixed.
- Do not raise new findings about code that was already reviewed and did not change, unless it is
  a real defect you missed; say that you missed it.
- Do not re-raise a concern the supervisor already ruled on (see the decision log in
  `status.md`).

## Test skepticism

Assume a new test is weak until shown otherwise:

- Does every test the design's test strategy assigns to this task exist? A planned test that is
  missing is a blocking finding, unless the supervisor recorded a decision to drop it.
- Would the test fail if the behaviour it claims to cover were broken? Check that the assertions
  test the outcome, not just that the code ran.
- Does it exercise the real code path, or a mock that bypasses it?
- Are the inputs representative of the spec's edge cases (empty, malformed, boundary values,
  errors)?
- Is it deterministic (no timing, ordering or environment dependence)?
- Does it run the code? A test that reads source text (for example, checks that one call appears
  before another in the file) is not behavioural evidence. Ask for a seam that lets a real test
  drive the behaviour, such as injecting the probed value or the file root. If no reasonable
  seam exists, the source check may stay, but the validation must say that the behaviour itself
  was not exercised.

**Mutation probe.** For each important behaviour, make a small deliberate break in the
implementation (invert a condition, drop a branch, return early), run only the relevant tests, and
confirm at least one fails. Before the first probe, snapshot each file you will touch (for
example copy it or record its hash, `sha256sum`); the task's changes are usually uncommitted, so
compare against that snapshot, not `HEAD`. Afterwards restore each file to its snapshot exactly
and confirm the hashes match, removing any file a probe created. Report each probe: what you
changed, which tests ran, and whether they caught it. A surviving mutation in behaviour the task
covers is a blocking finding: name the test that should have caught it.

Do mutation probes in the working tree only if you restore it before finishing. Never leave a
probe in place.

## Integration verification (tester)

- Run the repository's full validation once per round (see `.factory/repo.md`), plus any tests the
  design's test strategy lists.
- For each acceptance criterion record the evidence that proves it, or `unverified` with the
  reason.
- Classify each failure: `code` (the change is wrong), `regression` (existing behaviour broke),
  `test` (a test is wrong), `environment` (the check could not run here), or `pre-existing`
  (fails on the base branch too; prove it by running it there).
- A `fail` verdict lists concrete rework items, each tied to a criterion or failure.
