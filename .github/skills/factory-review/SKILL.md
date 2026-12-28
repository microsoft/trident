---
name: factory-review
description: Review and test-adequacy rubric for the software factory. Used by factory-quality for design and code reviews and by factory-tester for integration verification. Covers severity, verdict rules, convergence, test skepticism and mutation probes.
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
5. **Maintainability.** Duplication, dead code, unclear names, missing documentation of
   non-obvious decisions.

Follow the repository's own review guidance on what not to comment on. Do not ask for changes
that are matters of taste.

## Severity and verdicts

| Severity | Meaning | Blocks approval |
|---|---|---|
| blocking | Wrong behaviour, missing required behaviour, a test that cannot fail, a design or territory violation, a convention the repository marks as mandatory. | Yes |
| major | A real defect or risk that should be fixed in this change but is not wrong behaviour. | Yes in rounds 1-2; in round 3 the supervisor decides. |
| minor | An improvement worth noting. | No |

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

- Would the test fail if the behaviour it claims to cover were broken? Check that the assertions
  test the outcome, not just that the code ran.
- Does it exercise the real code path, or a mock that bypasses it?
- Are the inputs representative of the spec's edge cases (empty, malformed, boundary values,
  errors)?
- Is it deterministic (no timing, ordering or environment dependence)?

**Mutation probe.** For each important behaviour, make a small deliberate break in the
implementation (invert a condition, drop a branch, return early), run only the relevant tests, and
confirm at least one fails. Then restore the code exactly (`git diff` must be empty for that file
afterwards). Report each probe: what you changed, which tests ran, and whether they caught it. A
surviving mutation in behaviour the task covers is a blocking finding: name the test that should
have caught it.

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
