---
name: factory-protocol
description: The shared operating protocol of the software factory agents (factory-supervisor, factory-architect, factory-test-author, factory-coder, factory-quality, factory-tester, factory-analyst). Defines stages, state files, handoffs, gates, loop limits, escalation, commits and resumption. Load this before doing any factory work.
---

# Software factory protocol

The software factory is a team of seven agents that takes one job (usually a GitHub issue) from
request to a reviewed, tested pull request:

| Agent | Owns |
|---|---|
| `factory-supervisor` | The flow, the status, the job's input and output, and the final "ready" decision. Commits and pushes the product changes and opens the pull request. |
| `factory-architect` | Requirements (functional, non-functional, technical), goals, non-goals, scope, the specification, the design and the task plan. |
| `factory-test-author` | The job's reference tests, written before any implementation from the spec and design, with proof of how each fails on the base revision. |
| `factory-coder` | Implementing one planned task at a time inside its territory. |
| `factory-quality` | Adversarial review of designs and code: correctness, design adherence, repository conventions and the strength of the tests. Grades each task. |
| `factory-tester` | Whole-change verification after the task loop: no regressions, every acceptance criterion proven by a test or observation. |
| `factory-analyst` | Improving the factory. Runs last, studies how the job went, and improves the repository's `.factory/` configuration and, when the job shows a sound improvement, the factory agents and skills. |

All seven follow this protocol. Format details live in three companion skills:
`factory-spec-design` (specification and design documents), `factory-review` (review and test
rubric) and `factory-tests` (the optional test-impact catalog and its selector). Everything specific to this repository lives in its factory configuration, `.factory/`.

## Repository factory configuration (`.factory/`)

The agents and skills are generic. Each repository that uses the factory has a committed
`.factory/` directory with what the factory has learned about that repository:

| Path | Content |
|---|---|
| `.factory/README.md` | What the directory is, its layout and its publication policy. |
| `.factory/repo.md` | Build, test and validation commands, where conventions are documented, repository rules. |
| `.factory/roles/<role>.md` | Optional extra instructions for one role (`supervisor`, `architect`, `test-author`, `coder`, `quality`, `tester`, `analyst`). |
| `.factory/tests/catalog.yaml` | Optional test-impact catalog: suites, the areas they cover and which suites a change needs (see `factory-tests`). |
| `.factory/knowledge/*.md` | Durable knowledge: architecture notes, validation tricks, known flaky tests, pitfalls, environment limits. |

Every agent, before working, reads `.factory/README.md`, `.factory/repo.md`, its own
`.factory/roles/<role>.md` if present, and the knowledge files relevant to its task. Repository
configuration adds to this protocol; where they conflict, the protocol wins on process and the
repository configuration wins on repository facts.

Only `factory-analyst` changes `.factory/` or the factory's agent and skill files. Other agents that notice something worth recording
put it in the `friction` field of their outcome block.

## Runtimes

The same agents run in two ways. Behaviour must be identical; only the transport differs.

1. **Standalone.** One session runs `factory-supervisor`, which invokes the other agents as
   subagents (the `agent` tool). Working files live in an uncommitted `.factory-work/<job>/`
   directory and a durable checkpoint lives outside the repository (see below). This works in a Copilot cloud agent session ("work on issue #N"), in Copilot CLI and in
   VS Code.
2. **Orchestrated.** An external orchestrator runs each role as its own session and owns
   scheduling, parallelism and storage. It tells each agent where its inputs are and how to
   return its outcome (for example an outcome tool). When the orchestrator provides an outcome
   tool, call it with the same fields as the outcome block below instead of only writing the
   block. If the orchestrator owns commits, follow its instructions for how changes reach the
   job's branch (for example leave them in the working tree and declare them in the outcome);
   the requirement that the analyst's changes are on the job's pull request before it returns
   still holds. Everything else in this protocol still applies.

If you are not told otherwise, assume standalone.

## Runtime differences

Some runtimes impose rules of their own. These are the only permitted departures from the rest of
this protocol; everything else applies unchanged.

- **Work branch.** The work branch is `factory/<job>`, unless the runtime assigns one (a Copilot
  cloud agent session works on its own branch; an orchestrator may name one). Then use the assigned
  branch. Record the branch in `status.md` and the checkpoint, and always take it from there; never
  derive it from the job id.
- **Working file names.** `.md` is the canonical extension for every working file. If the runtime
  forbids creating Markdown working files, use the same names with `.txt` in the same layout.
  Every agent accepts either extension and prefers `.md` when both exist.
- **Who commits.** If only the supervisor can commit (in a Copilot cloud agent session, commits go
  through the session's progress-reporting tool), the analyst leaves its changes in the working
  tree and lists every changed path in the `files` field of its outcome. The supervisor commits
  exactly those paths and nothing else: `.factory/` changes in one commit starting `factory: `,
  agent and skill changes in a separate commit starting `factory(agents): `. If the tool commits
  the whole working tree, first check `git status` shows nothing else, and make the two commits
  one at a time (for example `git stash push -- <agent and skill paths>`, report, `git stash pop`,
  report).
  The test author never commits either: it leaves the reference tests in the working tree and
  lists them in `paths` (and `registrations`), and after the reference review approves them the
  supervisor commits exactly those paths, before any product change, and records that commit as the reference
  commit.
- **Checkpoint in a Copilot cloud agent session.** Use the issue comment, as in every other
  runtime: a cloud session's progress reports do not reliably reach the pull request description
  while the session runs. After writing the comment, read it back once to confirm the marker; if
  the write fails, record that in the final report rather than retrying indefinitely. Some sessions
  (for example one started by assigning the issue) have no way to comment at all; record that once
  in `status.md` and continue. A help request then goes in the final pull request description,
  under a first line that says the factory needs help.
- **Final pull request description.** In a Copilot cloud agent session the supervisor runs under
  the session's main agent, which writes the final pull request description itself when the
  session ends; progress reports only update it in between. So the supervisor does both: its last
  progress report carries the complete description (see "Pull request description"), validation
  section included, in the repository's pull request template rather than as a checklist, and
  its final report ends with that same description in a section headed
  `Pull request description (use verbatim)`, so the main agent can publish it unchanged.
  The runtime may still rewrite the description from the pull request template when the session
  ends, so the evidence must not live only there: the body of the job's last commit message
  carries the validation table (baseline and change result per check) and the list of
  acceptance criteria with their status.
- **Clean working tree at the end.** A runtime may commit whatever is left in the working tree
  when the session ends, under a generic message. Before the final report the supervisor runs
  `git status`. The analyst's declared `files` are part of the job's delivery: commit them with
  the `factory: ` / `factory(agents): ` split, never revert them as unrelated. Revert only
  changes this job made that no agent declared; the job started from a clean tree (see Intake), so
  nothing else is there to lose. If a path can be neither committed nor reverted, list it under
  "Factory configuration updates" as left for the reviewer, and still publish the description:
  never end the session waiting on it.
- **Verification by factory agents.** Some runtimes tell the main agent not to re-run builds,
  linters or tests on work a custom agent has completed. That rule is about the supervisor
  repeating work itself. It does not apply to `factory-test-author`, `factory-quality` and `factory-tester`, whose roles
  are writing and running tests and independent verification of the coder's work: never pass it on to them, and never reduce
  their review or integration test to a read-only one because of it.
- **Agent and skill changes in cloud sessions.** In a Copilot cloud agent session the analyst
  changes only `.factory/`. It returns any proposed change to `.github/agents/` or
  `.github/skills/` in its `summary`, and the supervisor lists it under "Factory configuration
  updates" as a proposal for a human. (Supervisors in these sessions have repeatedly treated
  uncommitted agent-file edits as unpublishable and left them for the runtime to sweep up.) In
  other runtimes, treat those directories as protected only when an edit or commit there has
  actually failed.
- **Draft pull requests.** If the runtime opens a draft pull request at the start and the change
  becomes ready, mark it ready for review if the runtime allows it; otherwise say in the final
  report that it is ready for a human to mark ready. A change that is not ready stays a draft.

- **Unattended sessions.** Some runtimes pause and wait for a person when a tool needs approval
  (for example reading a file outside the workspace), which stalls a job nobody is watching.
  Keep everything inside the workspace: send long command output to
  `.factory-work/<job>/logs/<name>.log` (`<command> > <log> 2>&1`) and search or tail that file,
  rather than relying on output the runtime saves elsewhere.

Do not invent further restrictions. In particular, the supervisor never tells a subagent not to
read the factory's agent or skill files, and never narrows a subagent's role beyond its agent
file, this protocol and the runtime's own rules.

## Job identity and state

The job id is `issue-<number>` for an issue, or a short kebab-case slug otherwise.

Every job needs an issue, because the durable checkpoint lives on it. When a job starts from a
plain request (a Copilot CLI or VS Code session with no issue), the supervisor opens a tracking
issue at intake, with the request as its body, and uses it for the checkpoint and the pull
request link; the job id stays the slug, and `request.md` records the issue. If it cannot open
one (no permission, or the request must not be published), it asks for an issue before starting
the job, as in "Asking for help", rather than running without a checkpoint.

**Job state is never committed.** The factory's working files for a job live in
`.factory-work/<job>/`, which the repository's `.gitignore` ignores. At intake the supervisor
confirms that `git check-ignore .factory-work/` succeeds; if it does not (for example in a
repository that has not adopted the factory yet), it adds the line to `.git/info/exclude` for
this job and records that the `.gitignore` entry is missing. Never `git add` anything under
`.factory-work/`, never force-add it, and check `git status` before every commit.

Working files in `.factory-work/<job>/`:

| File | Written by | Content |
|---|---|---|
| `request.md` | supervisor | The verbatim request (issue title, body, relevant comments, link), the requester (the person who started this factory job: the user a cloud session runs on behalf of, or whoever gave the instruction; the issue author only if nobody else is known), and any human guidance received later, dated. |
| `status.md` | supervisor | Current stage, task table (id, title, state, review round), the reference commit and reference test paths (with every earlier reference commit and why it was replaced), the `factory-check` rule version, next action, open questions, and a dated decision log. The single source of truth for resuming. |
| `spec.md` | architect (supervisor for a small job) | Specification with stable acceptance criteria ids (`AC-1`, `AC-2`, ...). An id is never renumbered or reused; a dropped criterion keeps its id, marked dropped. |
| `design.md` | architect (supervisor for a small job) | Design and task plan (see `factory-spec-design`). |
| `reviews/design-r<k>.md` | quality | Design review round k. |
| `reference-tests.md` | test-author | The reference tests: each test, the criterion it covers, and the command and output showing how it fails on the base revision. |
| `reviews/reference-r<k>.md` | quality | Review of the reference tests, round k. |
| `reviews/task-<id>-r<k>.md` | quality | Code review of task id, round k. |
| `tasks/task-<id>.md` | coder | Completion report for the task (changed files, commands run with results, notes). |
| `baseline.md` | tester | The environment and the full validation on the base revision: each check's result and duration. |
| `test-report-r<k>.md` | tester | Integration test report round k. |
| `acceptance.md` | supervisor | Final acceptance: each criterion with its evidence. |

Agents write only their own files plus, for the coder, the task's territory. Nobody edits another
agent's file; disagreements go into your own file and the supervisor reconciles them.

### Durable checkpoint

Working files disappear when a session ends, so the supervisor keeps a checkpoint where the next
session can find it, outside the repository's history:

- **In every runtime**, one factory status comment on the job's issue, created at intake and edited in
  place after every step (do not post a new comment each time). With `gh`, find it by its first
  line and update it with `gh api -X PATCH repos/<owner>/<repo>/issues/comments/<id> -f body=...`.
  It stays there for the whole job; the pull request description is the delivered record of the
  change, not the checkpoint.

The checkpoint starts with the line `<!-- factory-checkpoint: <job> -->` and contains: the
current stage; the task table; the next action; open questions; the decision log; and, in
collapsed `<details>` sections, the current `spec.md` and `design.md`. Reviews, task reports and
test reports are summarised in the decision log, not copied. When the baseline is done, the
decision log records its essentials: the base commit, each check's command and result, every
failing test id with its reason, and each environment gap with its evidence. It also records the
reference commit and the reference test paths. Keep it under 60,000 characters.

## Stages

```
intake -> baseline -> spec -> design -> design review -> reference tests -> reference review
       -> task loop -> integration test -> acceptance -> deliver -> retrospective -> ready for review
```

1. **Intake (supervisor).** Read the request and repository guidance. The job must start from a
   clean working tree: `git status --porcelain` lists nothing (ignored files do not count). If it
   is not clean, as can happen in Copilot CLI or VS Code, do not commit, stash or revert the
   existing changes: run the job in a new worktree created from the base revision (`git worktree
   add`), or stop and ask. Create or adopt the work
   branch (see "Runtime differences"),
   confirm `.factory-work/` is ignored, write `request.md` and `status.md`, and create the checkpoint.
   Size the job: *small* (one task, an
   obvious change), *medium* (2-6 tasks) or *large* (more than 6 tasks or more than one
   subsystem). A small job has no architect: the supervisor writes the spec and a short design
   itself (steps 3 and 4). A large job is split into sequential milestones, each a medium job; record the
   split in `status.md`.
2. **Baseline (tester).** Before any change, prepare the environment the way `.factory/repo.md`
   says, then run the full validation once on the base revision and record each check's result
   and duration in `baseline.md`. This is the reference for the whole job: a check that fails
   here is pre-existing (or environmental) and is reported once, not rediscovered by every agent.
   If the environment cannot be prepared, or the validation cannot complete on the base revision,
   record exactly what is missing and which checks that prevents. The supervisor then asks for
   help (see "Asking for help") unless every check that cannot run is irrelevant to the change.
   A check whose subject does not exist on the base revision (for example a validation group for
   a directory or tool the base does not contain) is irrelevant unless the change creates that
   subject: record it as not applicable and continue, rather than stopping the job over it.
   A `must` suite that cannot run only because the environment lacks a capability it needs (an
   *environment gap*, see "Ready") is not a reason to stop either. A gap is only a missing
   capability (for example no KVM, no VM images, no required hardware), proven by the probe or
   error that shows the capability is absent, never inferred from a suite failing: a `must` suite
   that starts and then fails is a failure, not a gap. Record each gap in `baseline.md` (the
   suite, the missing capability, the evidence command and its output, and the base commit),
   continue, and list it again as a machine-readable gap in the outcome. A gap never yields
   Ready: the change is delivered as a draft under the environment-gap exception, and the
   supervisor's summary names every `must` suite that did not run.
   If the repository has a test catalog, the tester also records the environment's capabilities
   (see `factory-tests`). The baseline can run while the spec and design are written.
3. **Spec (architect; the supervisor for a small job).** Write `spec.md`, with acceptance
   criteria ids `AC-1`, `AC-2`, ... that are never renumbered. For a small job the supervisor
   writes it, and it may be short, but acceptance criteria are still required.
4. **Design (architect; the supervisor for a small job).** Study the existing code, then write
   `design.md` with the task plan. For a small job the supervisor writes a short `design.md`
   itself: the task, its territory, the tests, the selector output when there is a test catalog,
   and an escalation check. The job becomes medium (the architect writes the design and quality
   reviews it) if the design changes a public or frozen interface, a schema, persisted data or a
   security boundary, or touches more than about five non-test files; record the check and its
   result in `design.md`.
   If the repository has a test catalog, the test strategy includes the selector's verification
   plan for the paths the plan touches; the supervisor records any must-run suite this
   environment cannot run in `status.md` and the checkpoint straight away.
5. **Design review (quality; medium and larger jobs).** Approve, or block with specific findings.
   Blocking is only for contradictions with the spec, missing interfaces or acceptance criteria,
   or structural risk. A small job has no design review.
6. **Reference tests (test-author).** Before any implementation, the test author writes the
   job's reference tests against the names and types the design fixes: for a bug fix a
   regression test that fails on the base revision by assertion or panic, for a feature tests of
   the acceptance criteria (failing to compile because a named, designed API does not exist yet is
   accepted). Tests go in new files where the language allows; `paths` lists exact files. A file
   that only gains a test declaration (for example a Rust `#[cfg(test)] mod <name>;`) is listed
   under `registrations` with the exact lines added: the coder may change the rest of it but must
   keep those lines. Its
   outcome lists `paths`, `registrations` and `base_failures`; a test that passes on the base is
   rejected. A job with no behaviour to pin (documentation only, or a refactor that must preserve
   behaviour) reports `change: none` instead, with no tests, the reason no test can fail on the
   base, and the evidence that verifies the change instead (existing tests, documentation checks,
   a before-and-after comparison). The reference review judges that claim like any other; when it
   is approved there is no reference commit, the reference check is skipped, and acceptance relies
   on the named evidence.
7. **Reference review (quality).** Quality reviews the reference tests once, before the task
   loop: do they test the stated criteria, could they pass with a wrong implementation, do they
   over-specify internals the design leaves open? A blocking finding goes back to the test
   author. When they are approved, the supervisor commits exactly the reference test files and
   the registration lines in their own commit, pushes, and records that commit as the *reference commit* and the paths in
   `status.md` and the checkpoint. Coder rounds do not re-review them.
8. **Task loop.** For each task in dependency order: coder implements, quality reviews, and the
   pair loops until approved. When the review approves, the supervisor commits the task's
   product changes and pushes. Independent tasks may run in parallel only if the runtime supports parallel
   subagents and their territories do not overlap.
   The coder never edits a reference test. Before each task review and again just before each
   task commit, the supervisor runs `factory-check reference --worktree`, and after the commit,
   before pushing, it runs it against `HEAD` (see "Mechanical checks"); any difference sends the
   task back to the coder. If the coder reports a reference test as wrong or impossible, the
   supervisor sends it to the test author with the reason; the revised tests go through the
   reference review again and a new commit replaces the reference commit, while the old one stays
   in `status.md` with the reason. This is the only way reference tests change. If a rebase or
   merge from the base branch changes a reference file, send it to the test author rather than
   accepting it.
9. **Integration test (tester).** Run the full validation in the baseline's environment, with a
   timeout of at least twice the baseline's duration, verify every acceptance criterion, and look
   for regressions. Every reference test passes. Compare check by check with `baseline.md`. With a test catalog, also run the
   suites the selector picks for the change (see `factory-tests`). A failure becomes rework tasks
   (back to the task loop) or, for a design flaw, a design revision. Only a failed acceptance
   criterion, a regression against the baseline, or a defect the change itself introduces is a
   failure. Extra hardening the request did not ask for (for example stricter input validation
   than the issue requires) is reported as a follow-up in the pull request, not reworked.
   With a test catalog, a later integration round may skip full validation when the selector
   matches no area for any path changed since the last passing integration (only the always-run
   suites are selected), and none of those paths is read by a build, a test or the factory gates.
   `.factory/tests/**`, files a build or test includes, and documentation a check lints never
   qualify, and neither do agent or skill files. The tester still runs the always-run suites on
   the new head and re-checks the acceptance criteria those commits affect. Record the changed
   paths, the selector output and the reason in `status.md`; the integration evidence still
   names the exact delivered commit. Without a test catalog, or with any doubt, re-run full
   validation.
10. **Acceptance (supervisor).** Check that each acceptance criterion has evidence, write
   `acceptance.md`, and make the ready decision (see "Ready" below).
11. **Deliver (supervisor).** Open or update the pull request with a description built from the
   spec, design summary and acceptance evidence, following the repository's pull request rules
   and the validation format below. Deliver only a ready change. A change that is not ready is
   never delivered: ask for help instead. Open the pull request as a draft (or keep the session's
   draft) and mark it ready for review only when "Ready for review" below holds, judged after the
   retrospective's commits, since they change the pull request's head.
   Confirm that no factory file is in the branch (`git diff --name-only <base>...HEAD`). Update
   the checkpoint to say the job is delivered.
   Before publishing the description, check it against "Pull request description" below.
12. **Retrospective (analyst).** After the pull request exists, or when the job stops to ask for
   help (often the most instructive case), the supervisor invokes
   `factory-analyst` with the job id and the paths of everything the job produced. The analyst
   improves `.factory/` (and, where warranted, the factory agents and skills), then commits and pushes its changes to the job's work branch so that they
   are part of the same pull request, before it returns. The supervisor then adds a short
   "Factory configuration updates" section to the pull request description listing them. The
   retrospective never changes product code and never blocks delivery: if it fails, the job is
   still delivered and the supervisor records why.
13. **Ready for review (supervisor).** First the supervisor re-verifies the head the
   retrospective produced. The retrospective changes no product code, but it may change what
   verification means (the test catalog, a suite's command, a preparation script). If its commits
   touch anything a build, a test, a suite or a factory gate reads, the supervisor runs the
   selector again on the whole change and runs, on the new head, every `must` suite that is newly
   selected or whose command or preparation changed. If one fails, revert the retrospective commit
   that caused it rather than changing the product, and record why. Then it waits for the pull
   request's checks and review threads and marks it ready for review only as "Ready for review"
   below describes. The delivered evidence names the final head.

## Ready

The change is ready only when all of these hold:

- every acceptance criterion is verified, or is `unverified (environment)` with what a human must
  run, and the supervisor judges that acceptable;
- the full validation completed (no timeout, no step left unreached);
- every reference test passes, and no reference test differs from the reference commit (for an
  approved `change: none`, the evidence it names passes instead);
- no tracked file contains a merge conflict marker (`factory-check ready`);
- every check that passed in the baseline passes on the change;
- any check that failed in the baseline fails the same way on the change, not in a new way;
- with a test catalog, every `must` suite selected for the change ran, and passed or failed
  exactly as at baseline: the same test ids, failing for the same reason (same assertion or error
  class), measured on the base revision in the same environment during this job and recorded in
  `baseline.md` with the command and the base commit (never inherited from another run). Any
  other failure in that suite fails Ready; re-run a suspected flake once and record both results.
  Each baseline-failing `must` test is a known environment gap: list it by name in
  `environment_gaps` and in the pull request description as for the exception below, never as a
  pass. A `must` suite that already fails at baseline is not a reason to stop before
  implementing.

One exception gets a pull request although it is not ready: everything above holds except that
some `must` suites could not run because the environment lacks a capability they need (an
*environment gap*). Then open the pull request as a draft (or keep the session's draft), put the
gap at the top of its description (each suite not run, what it needs, where it runs, and the exact
command or pipeline), and mention the requester in a comment on the pull request asking them to run
those suites or decide. A human marks it ready. The supervisor's acceptance outcome lists the
suites in `environment_gaps`, so a runtime can tell this case from "ready" without reading the
pull request.

### Ready for review

A ready change is delivered as a draft pull request. It is marked ready for review only when, in
addition, the pull request itself is clean (`factory-check ready --pr <n>`):

- the required checks of the branch protection pass; if none are configured, every check that is
  not skipped passes. A pending, failing, cancelled or timed-out check means not ready;
- every review thread is answered. A thread from an AI or bot reviewer is fixed (through the task
  loop) or declined with a reason, then resolved. A human reviewer's thread is fixed or answered
  with a reply, and left for that person to resolve: Ready needs the reply, not their
  resolution.

Some checks do not run on drafts (a workflow may skip draft pull requests and start on "ready for
review"). `factory-check` warns about checks skipped on a draft, required ones included: on a draft such a skip is provisional, not a pass. After marking the pull request
ready, wait for those checks and run `factory-check ready --pr <n>` again; if anything fails,
return the pull request to draft (`gh pr ready --undo`), fix it through the task loop, and repeat.

If the session cannot finish this (checks still running near the session limit, or no way to read
the checks), leave the pull request a draft and record in the checkpoint and the final report
exactly what is still pending; that is not Ready. A draft delivered for an environment gap (see
"Ready") is never marked ready by the factory: the requester decides.

Anything else is not ready. Do more work if a materially different attempt is still available;
otherwise ask for help. **Never open a pull request, and never mark one ready for review, for a
change that is not ready.** In a session that already has a pull request (for example a Copilot
cloud agent session, which creates a draft at the start), keep it a draft and put the help request
at the top of its description.

## Asking for help

Ask as soon as it is clear the factory cannot reach "ready" on its own, not after spending the
remaining budget: at the baseline if the environment cannot verify the change, or when a loop
reaches its limit with no materially different attempt left.

1. Push the work so nothing is lost (the work branch only; no pull request).
2. Comment on the job's issue (or the existing draft pull request) with:
   - one line saying the factory needs help and why;
   - what is done and verified, and what is not;
   - the specific blocker with its evidence (the failing check and its output, the missing tool);
   - the options you see, with their consequences, and your recommendation;
   - exactly what a person must do or decide for the factory to continue.
3. Run the retrospective (the analyst's changes go to the work branch), update the checkpoint
   (`stage: waiting for help`), stop, and end with a report that says the job is waiting.

When someone answers, a new session resumes from the checkpoint with the answer as guidance.

## Pull request description

The description is the record of the change. Before publishing it, the supervisor checks that it:

- links the job's issue (`Fixes #<n>` when the change resolves it);
- follows the repository's pull request template and rules;
- explains, when the spec chose between alternatives the request offered, which one and why, and
  states every assumption that resolved an ambiguity in the request (a reviewer must be able to
  see an interpretation the factory chose without reading its working files);
- has a validation section in the format below, always: a documentation-only change still lists
  every check that was run with its result, and every check that was not run with the reason;
- keeps product changes and factory configuration changes apart: the analyst's work goes only in
  the "Factory configuration updates" section, never in the description of the product change;
- states nothing that the job's evidence does not support.

## Validation section of the pull request

Report the final state, not the history:

- one row per check, with its result on the base revision (from `baseline.md`) and on the change,
  for example `Passed / Passed`, `Failed (pre-existing) / Failed (same)`,
  `Not run (environment: no Docker) / Not run`;
- with a test catalog, one row per selected suite with its level (`must` or `should`) and result,
  and for any suite not run, what it needs and where it runs instead;
- one short line per environment limitation and per pre-existing failure, with a link to an
  existing issue when there is one;
- the targeted tests that prove each acceptance criterion;
- the history of attempts, if it matters at all, in a collapsed `<details>` section.

If the repository's own pull request rules ask for more detail, follow them, but keep the final
state first and readable at a glance.

## Gates and loop limits

| Loop | Limit | When the limit is reached |
|---|---|---|
| Design review rounds | 2 | The supervisor decides: accept the design with recorded caveats, narrow the scope, or escalate. |
| Reference review rounds | 2 | The supervisor decides: accept the tests with recorded caveats, drop a test that cannot be made sound (the criterion then needs other evidence), or escalate. |
| Code review rounds per task | 3 | The supervisor decides: accept with recorded minor findings, split the task, revise the design, or escalate. |
| Integration test rounds | 2 | The supervisor decides: rework, reduce scope with a recorded reason, or escalate. |

A limit is a decision point for the supervisor, not an automatic escalation. Reviewers must help
loops converge: in round 2 or later, first re-check every earlier finding, and raise a new
blocking finding only if it is a real defect, not a preference.

## Escalation policy

The supervisor resolves everything it can. It escalates to a human only for:

- a product or scope decision the request and spec cannot answer,
- an authorization the factory does not have (credentials, external systems, destructive
  operations, spending),
- requirements that contradict each other with no defensible reading,
- a blocker that persists after at least two materially different attempts;
- a change that cannot reach "ready", including an environment that cannot run the validation
  the change needs (see "Asking for help"), except an environment gap, which is delivered as a
  draft (see "Ready").

To escalate, follow "Asking for help" above. Record the escalation in `status.md`.

A worker agent that is blocked does not escalate to a human. It returns `verdict: blocked` with a
diagnosis, and the supervisor decides. If a worker finds a defect that belongs to a different
task, it records it as a forwarded finding naming that task; that is progress, not a block.

## Evidence rules

- Every claim about behaviour cites what was run and what it showed (command and a short output
  excerpt, or file and line).
- Distinguish a check that failed from a check that did not run, and say why it did not run.
- A timeout is reported as a timeout, with the limit and the step, never as a pass or a code
  failure.
- Environment facts (tool versions, paths, revisions) are copied from command output, never
  retyped. When a recorded fact disagrees with what you observe, re-check it and correct the
  record; never change the environment to match the record, and never install or switch
  toolchains beyond what `.factory/repo.md` prescribes.
- Every status or outcome claim matches recorded evidence. "Reviewed" means a quality approval of
  that exact change (the commit or diff that was delivered); "integrated" or "verified" means a
  tester pass on that commit. If later changes were made after the approval or the pass, say so
  and do not claim either. The analyst reports any mismatch as a finding.
- Never weaken, skip or delete a test, threshold or check to make something pass. If a check is
  wrong, say so with evidence and let the supervisor decide.

## Cost and time discipline

- Inside the task loop run only the tests affected by the change (a single test file, module or
  package). The full validation suite runs once per integration test round, not inside every
  coder or reviewer turn.
- Give long commands explicit timeouts, based on the measured duration in `.factory/repo.md` or
  the baseline, never a guess below it. Do not leave background processes running when you
  finish.
- Send the output of long commands to a log under `.factory-work/<job>/logs/` and read it there.
- Keep subagent prompts self-contained and short: point at files instead of pasting them.
- **Session limit.** `.factory/repo.md` may set `session_limit_minutes` (how long one session can
  run) and `stop_new_work_at` (a fraction of it, default 0.7); the runtime may override both, and
  with no limit set this rule does not apply. The supervisor records the session's start time and
  the elapsed minutes in `status.md` at every stage transition. Past the stop point, start no new
  rework loop, task or scope extension: finish the step in progress, then either deliver (if
  everything delivered is reviewed and integrated) or pause (see "Pausing at the session limit").
  One exception: re-running integration verification on work that is already committed and
  reviewed is not new work, and may start until `final_verification_until` (default 0.85). If it
  fails, start no rework: pause with the failure in the checkpoint. Note in `status.md` whenever
  this allowance is used.

## Pausing at the session limit

A pause is a normal end of a session, not a help request:

1. Commit and push the work branch, so nothing is lost.
2. Update the checkpoint with `stage: paused (session limit)`, exactly what is done and verified,
   what is committed but not yet reviewed or integrated (with the commits), and the next action.
   Where the session cannot write the checkpoint comment, put the same pause note at the top of
   the final pull request description.
3. Stop. Leave a pull request the runtime already opened as it is (a draft stays a draft); do not
   mark anything ready and do not open a new one.

The next session resumes from the checkpoint. When it resumes a task whose work was committed
before review, it passes the code reviewer the commit the task started from (the parent of the
first unreviewed commit in the pause note) as the review base, so the review covers all of it.
If the same job reaches the limit a second time, ask for help instead: the job is probably too
large for one session and needs splitting, and the request should propose the split.

## Commits, pushes and branches

- The supervisor commits and pushes product changes, including the approved reference tests in
  their own commit. The analyst commits and pushes only its own
  factory changes (`.factory/`, factory agents and skills), during the retrospective. All other agents leave their changes in the
  working tree.
- Use one work branch per job (see "Runtime differences"). Never rewrite published history.
- Commits contain product changes, plus the analyst's factory changes in their own commits.
  Never commit factory working files (`.factory-work/`).
- Commit and push each approved task immediately, and any rework as soon as it is approved.
  Unpushed work can be lost when a session ends; pushing is a reflex, not a final step.
- Update the checkpoint after every step (intake, baseline, spec, design, each review, each task, each test
  report, acceptance). The checkpoint, not the branch, carries the factory's progress.
- In a Copilot cloud agent session, use the session's own progress-reporting tool to commit and
  push; it also updates the pull request.

## Resuming

Sessions can end before the job does (for example a cloud session time limit). On start, the
supervisor looks for the checkpoint comment on the job's issue (older jobs may have it in the
pull request description). If it
exists, recreate `.factory-work/<job>/` from it (status, spec, design and `baseline.md` from the
decision log's baseline record), verify its claims against the work branch (the commits for each
approved task), and continue from the recorded next action. If the baseline record is missing or
incomplete, measure the baseline again on the base revision before integration; never invent or
carry over baseline results from elsewhere.
Never redo approved work. Update the checkpoint after every step so that a new session can always
resume.

## Subagent handoffs

When the supervisor invokes another factory agent, the prompt states:

1. the job id and the stage,
2. the input files to read (paths),
3. the output file to write (path),
4. constraints: the task id and territory, the review round, earlier findings to re-check, any
   human guidance, and the time budget.

Every factory agent ends its turn with an outcome block, both in its output file and as the last
thing in its reply:

```yaml
outcome:
  role: quality            # supervisor | architect | test-author | coder | quality | tester | analyst
  stage: task-review       # baseline | spec | design | design-review | reference-tests | reference-review | task | task-review | integration-test | acceptance | retrospective
  task: 3                  # when applicable
  round: 1                 # when applicable
  verdict: approve         # done | approve | request_changes | pass | fail | blocked
  summary: One or two sentences.
  findings:                # reviewers and testers; empty list otherwise
    - severity: blocking   # blocking | major | minor
      where: path/to/file.rs:120
      breaks: AC-2         # blocking and major only: AC-<n> | regression | introduced | design | convention:<rule>
      issue: What is wrong and the evidence.
      fix: What must change.
  forwarded: []            # findings that belong to another task: {task, issue}
  files: []                # paths this agent changed (coder, analyst); empty otherwise
  unmapped: []             # tester: changed paths the test catalog does not cover
  environment_gaps: []     # tester, supervisor: must-run suites not run here: {suite, missing: [capabilities]}
  paths: []                # test-author: every reference test file (exact files, never directories)
  registrations: []        # test-author: {file, lines} for each existing file where it only added test declarations
  base_failures: {}        # test-author: {command, change: bug|feature, tests: [{id, how: assertion|panic|missing-api, detail}]}, or {change: none, reason, evidence}
  reference_commit: ""     # supervisor, when it records or replaces the reference commit
  friction: []             # what cost time or went wrong for reasons the factory could fix:
                           # missing repository knowledge, wrong commands, flaky checks, unclear
                           # instructions. One line each, no secrets or local paths.
  evidence:                # commands run and what they showed
    - "cargo test -p some-crate parse:: -> 14 passed"
```

The supervisor acts on the outcome block, not on prose. Fields not listed here are allowed; a
reader ignores fields it does not know, and `factory-check` only warns about them.

`breaks` says what a blocking or major finding breaks: an acceptance criterion id from `spec.md`,
`regression` (existing behaviour that worked on the base revision), `introduced` (a new defect in
new code that no criterion covers), `design` (a departure from `design.md` or the repository's
architecture) or `convention:<rule>` (a repository standard, naming the rule). A finding that
breaks none of these is minor. An `approve` or `pass` verdict never carries a blocking or major
finding; such an outcome must be `request_changes` or `fail`.

## Mechanical checks

`factory-check.py` in this skill's directory enforces the rules that decide outcomes. Its rules
are versioned; this protocol uses `--rules 1`, recorded in `status.md` so that an older job can be
re-validated the same way. Run it from the repository root (`<skill>` is this skill's directory):

```sh
python3 <skill>/factory-check.py --rules 1 outcome <output file> [--spec .factory-work/<job>/spec.md] --repo .
python3 <skill>/factory-check.py --rules 1 reference --reference <commit> --paths <files> [--registration <file> <line> ...] [--worktree]
python3 <skill>/factory-check.py --rules 1 ready [--pr <number>]
```

- **After every agent's turn**, the supervisor checks the outcome block in its output file. A
  violation (exit 1) sends the outcome back to the same agent to correct before the supervisor
  acts on it; it does not count as a review round. Pass `--spec` once `spec.md` exists; without
  it, an acceptance criterion id in `breaks` is only a warning.
- **Before each task review and just before each task commit** (`--worktree`), **and after each
  commit before pushing** (without `--worktree`, against `HEAD`), the supervisor runs the
  reference check. It compares trees, not ancestry, so a rebase alone does not fail it, and it
  fails for any path that is not a file in the reference commit. For registration files it checks
  only that each recorded declaration line is in the reference commit and still there. The
  recorded lines, not a diff, are the record: `status.md` keeps them, and a replacement reference
  commit carries them forward unless the test author changes them. Where commits take the whole
  working tree, `git status` must show only the task's paths before committing.
- **Before marking anything ready**, the supervisor runs `ready`, and `ready --pr` once the pull
  request exists (see "Ready for review").

Each error names the file and the outcome field or path. If the script cannot run (exit 2, for
example no Python), apply the same rules by hand and say so in `status.md`.
