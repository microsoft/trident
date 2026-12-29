# Software factory configuration

This directory holds what the software factory knows about this repository. The factory is the set
of agents in `.github/agents/factory-*.agent.md`, which follow the skills in
`.github/skills/factory-*/`. Those files are generic; this directory makes them effective here.

Every factory agent reads this file, `repo.md`, its own file under `roles/` if one exists, and the
`knowledge/` files relevant to its work. Only the `factory-analyst` agent changes this directory,
at the end of each factory job, and its changes ride on that job's pull request.

## Layout

| Path | Content |
|---|---|
| `README.md` | This file: layout and publication policy. |
| `repo.md` | Build, test and validation commands; where conventions live; repository rules. |
| `roles/<role>.md` | Optional extra instructions for one role: `supervisor`, `architect`, `test-author`, `coder`, `quality`, `tester` or `analyst`. |
| `tests/catalog.yaml` | Test-impact catalog: the test suites, the code areas they cover and which suites a change in each area needs (format and selector: skill `factory-tests`). Optional. |
| `tests/suites/`, `tests/areas/` | One file per suite and per area, grouped in subdirectories; referenced by the rules in `tests/catalog.yaml`. |
| `tests/prepare-storm-e2e.sh` | Builds what a storm e2e suite needs (RPMs, binaries, recipe inputs, base installer ISO and optionally the regular test images) so each suite runs on its own; prints the test-image directory. |
| `tests/prepare-recipe-inputs.sh` | Stages the image-recipe inputs (RPMs, override directories, SSH key, RCP assets) that the image-building suites call before building. |
| `knowledge/<topic>.md` | Durable, verified knowledge that helps the factory work here: subsystem notes, test harness tips, slow or flaky checks, environment limits. |

Job working files are never kept here. They live in `.factory-work/<job>/`, which `.gitignore`
excludes.

## Publication policy

This is a public, open-source repository. The strict default policy in
`.github/agents/factory-analyst.agent.md` applies in full, with no relaxations: no secrets, no
internal or private information, no personal information, no local or machine-specific details,
no security-sensitive details, and nothing that cannot be redistributed. When in doubt, leave it
out.
