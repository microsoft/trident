---
name: factory-protocol
description: The shared operating protocol of the software factory agents (factory-supervisor, factory-architect, factory-coder, factory-quality, factory-tester). Defines stages, state files, handoffs, gates, loop limits, escalation, commits and resumption. Load this before doing any factory work.
---

# Software factory protocol

The software factory is a team of six agents that takes one job (usually a GitHub issue) from
request to a reviewed, tested pull request:

| Agent | Owns |
|---|---|
| `factory-supervisor` | The flow, the status, the job's input and output, and the final "ready" decision. Commits and pushes the product changes and opens the pull request. |
| `factory-architect` | Requirements (functional, non-functional, technical), goals, non-goals, scope, the specification, the design and the task plan. |
| `factory-coder` | Implementing one planned task at a time inside its territory. |
| `factory-quality` | Adversarial review of designs and code: correctness, design adherence, repository conventions and the strength of the tests. Grades each task. |
| `factory-tester` | Whole-change verification after the task loop: no regressions, every acceptance criterion proven by a test or observation. |
| `factory-analyst` | Improving the factory. Runs last, studies how the job went, and improves the repository's `.factory/` configuration and, when the job shows a sound improvement, the factory agents and skills. |

All six follow this protocol. Format details live in three companion skills:
`factory-spec-design` (specification and design documents), `factory-review` (review and test
rubric) and `factory-tests` (the optional test-impact catalog and its selector). Everything specific to this repository lives in its factory configuration, `.factory/`.

## Repository factory configuration (`.factory/`)

The agents and skills are generic. Each repository that uses the factory has a committed
`.factory/` directory with what the factory has learned about that repository:

| Path | Content |
|---|---|
| `.factory/README.md` | What the directory is, its layout and its publication policy. |
| `.factory/repo.md` | Build, test and validation commands, where conventions are documented, repository rules. |
| `.factory/roles/<role>.md` | Optional extra instructions for one role (`supervisor`, `architect`, `coder`, `quality`, `tester`, `analyst`). |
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
  repeating work itself. It does not apply to `factory-quality` and `factory-tester`, whose role
  is independent verification of the coder's work: never pass it on to them, and never reduce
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
| `status.md` | supervisor | Current stage, task table (id, title, state, review round), next action, open questions, and a dated decision log. The single source of truth for resuming. |
| `spec.md` | architect | Specification with stable acceptance criteria ids (`AC-1`...). |
| `design.md` | architect | Design and task plan (see `factory-spec-design`). |
| `reviews/design-r<k>.md` | quality | Design review round k. |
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
failing test id with its reason, and each environment gap with its evidence. Keep it under 60,000 characters.

## Stages

```
intake -> baseline -> spec -> design -> design review -> task loop -> integration test -> acceptance -> deliver -> retrospective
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
   subsystem). A large job is split into sequential milestones, each a medium job; record the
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
3. **Spec (architect).** Write `spec.md`. For a small job the spec and design may be one short
   document, but acceptance criteria are still required.
4. **Design (architect).** Study the existing code, then write `design.md` with the task plan.
   If the repository has a test catalog, the test strategy includes the selector's verification
   plan for the paths the plan touches; the supervisor records any must-run suite this
   environment cannot run in `status.md` and the checkpoint straight away.
5. **Design review (quality).** Approve, or block with specific findings. Blocking is only for
   contradictions with the spec, missing interfaces or acceptance criteria, or structural risk.
6. **Task loop.** For each task in dependency order: coder implements, quality reviews, and the
   pair loops until approved. When the review approves, the supervisor commits the task's
   product changes and pushes. Independent tasks may run in parallel only if the runtime supports parallel
   subagents and their territories do not overlap.
7. **Integration test (tester).** Run the full validation in the baseline's environment, with a
   timeout of at least twice the baseline's duration, verify every acceptance criterion, and look
   for regressions. Compare check by check with `baseline.md`. With a test catalog, also run the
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
8. **Acceptance (supervisor).** Check that each acceptance criterion has evidence, write
   `acceptance.md`, and make the ready decision (see "Ready" below).
9. **Deliver (supervisor).** Open or update the pull request with a description built from the
   spec, design summary and acceptance evidence, following the repository's pull request rules
   and the validation format below. Deliver only a ready change. A change that is not ready is
   never delivered: ask for help instead.
   Confirm that no factory file is in the branch (`git diff --name-only <base>...HEAD`). Update
   the checkpoint to say the job is delivered.
   Before publishing the description, check it against "Pull request description" below.
10. **Retrospective (analyst).** After the pull request exists, or when the job stops to ask for
   help (often the most instructive case), the supervisor invokes
   `factory-analyst` with the job id and the paths of everything the job produced. The analyst
   improves `.factory/` (and, where warranted, the factory agents and skills), then commits and pushes its changes to the job's work branch so that they
   are part of the same pull request, before it returns. The supervisor then adds a short
   "Factory configuration updates" section to the pull request description listing them. The
   retrospective never changes product code and never blocks delivery: if it fails, the job is
   still delivered and the supervisor records why.

## Ready

The change is ready only when all of these hold:

- every acceptance criterion is verified, or is `unverified (environment)` with what a human must
  run, and the supervisor judges that acceptable;
- the full validation completed (no timeout, no step left unreached);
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

- The supervisor commits and pushes product changes. The analyst commits and pushes only its own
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
  role: quality            # supervisor | architect | coder | quality | tester | analyst
  stage: task-review       # baseline | spec | design | design-review | task | task-review | integration-test | acceptance | retrospective
  task: 3                  # when applicable
  round: 1                 # when applicable
  verdict: approve         # done | approve | request_changes | pass | fail | blocked
  summary: One or two sentences.
  findings:                # reviewers and testers; empty list otherwise
    - severity: blocking   # blocking | major | minor
      where: path/to/file.rs:120
      issue: What is wrong and the evidence.
      fix: What must change.
  forwarded: []            # findings that belong to another task: {task, issue}
  files: []                # paths this agent changed (coder, analyst); empty otherwise
  unmapped: []             # tester: changed paths the test catalog does not cover
  environment_gaps: []     # tester, supervisor: must-run suites not run here: {suite, missing: [capabilities]}
  friction: []             # what cost time or went wrong for reasons the factory could fix:
                           # missing repository knowledge, wrong commands, flaky checks, unclear
                           # instructions. One line each, no secrets or local paths.
  evidence:                # commands run and what they showed
    - "cargo test -p some-crate parse:: -> 14 passed"
```

The supervisor acts on the outcome block, not on prose.
