# Build work orders

Save a selection as `release.yaml`:

```yaml
schemaVersion: 1
images: [gizmo]
select: {arch: [amd64]}
```

```text
tailor build -w release.yaml --plan
tailor build -w release.yaml --plan --format json
tailor build -w release.yaml
```

The file path is relative to invocation CWD, even with `--manifest` elsewhere.
Pass an existing YAML/JSON value directly with `tailor build --work-order-inline "$TAILOR_WORK_ORDER"`.
In a shell, quote the variable expansion; in Python, pass the value as one argument-list item.
The file and inline sources are mutually exclusive.
Order sources conflict with positional images/slugs, `--cell`, `--select` and `--arch`.
Runtime flags (`--output-dir`, `--build-dir-base`, `--force`, `--clones`) stay on the CLI.
See the [schema reference](../reference/work-order.md) for all forms.

`--plan` shows requested/required cells, typed dependencies, serial order and outputs without
engine/registry access, locks, cache writes or signer preflight. It does not predict freshness,
duration or output bytes. It conflicts with the existing IC-invocation `--dry-run`.

## JSON plan output

The plan is not a work-order input. Its versioned fields are:

| Field | Meaning |
| --- | --- |
| `schemaVersion` | `1`. |
| `requested` | Exact requested cell slugs. |
| `cells` | Scheduled nodes: `image`, `slug`, and whether explicitly `requested`. |
| `edges` | Typed producer-to-consumer edges: `base`/`input` use `fromCell`/`toCell` (inputs add `input`); `dependsOn` uses `fromImage`/`toImage`. |
| `order` | Dependency-first scheduled cell slugs, before clone expansion. |
| `steps` | Numbered serial clone-expanded steps: `slug`, optional zero-based `cloneIndex`, final `output`, and configured `actions`. |

## Dependency-safe ADO jobs

```text
tailor matrix --format ado
tailor matrix --ado BUILD_MATRIX --max-jobs 4
```

Job output keeps each group of interdependent images in the same job automatically.
`--max-jobs` combines independent groups into at most N jobs, largest-first by scheduled-cell
count. Groups are never split, shared producers stay together, and cells run serially within
each job. See [Job grouping](../reference/work-order.md#job-grouping).
JSON/slugs remain cell inventories; the cap requires ADO or GitHub job output.
No generated-file mode or grouping opt-in is needed.

Legs carry scalar JSON `TAILOR_WORK_ORDER`, replacing old per-cell `image`, `slug`, `format`,
optional `baseImage`, and `axis_*` variables. This ADO integration remains
[experimental](../../COMPATIBILITY.md#experimental-ado-job-output) while deployment is finalized.
Migrate generation and consumption together. Both jobs need the same checkout revision and Tailor
version; install Tailor and configure suitable pools separately:

```yaml
jobs:
- job: Plan
  steps:
  - checkout: self
  - task: PythonScript@0
    name: emit
    inputs:
      scriptSource: inline
      script: |
        import subprocess
        subprocess.run(
            ["tailor", "matrix", "--ado", "BUILD_MATRIX", "--max-jobs", "4"],
            check=True,
        )

- job: Build
  dependsOn: Plan
  strategy:
    matrix: $[ dependencies.Plan.outputs['emit.BUILD_MATRIX'] ]
    maxParallel: 4
  steps:
  - checkout: self
  - task: PythonScript@0
    env:
      TAILOR_WORK_ORDER: $(TAILOR_WORK_ORDER)
    inputs:
      scriptSource: inline
      script: |
        import os
        import subprocess
        command = ["tailor", "build", "--work-order-inline", os.environ["TAILOR_WORK_ORDER"]]
        subprocess.run(command + ["--plan"], check=True)
        subprocess.run(command, check=True)
```

The cap limits generated jobs; ADO `maxParallel` limits simultaneous execution.
Values above are examples, not sizing recommendations. Isolate checkouts and writable paths
between jobs, including RPM farms and logs; different output directories alone are insufficient.

Across stages use `stageDependencies` with explicit dependencies. Python avoids JSON interpolation
and shell tracing of logging commands. Disable xtrace immediately before a logging-command-producing
invocation if using a shell wrapper. Matrix stdout is machine-readable; the roster goes to stderr.

## GitHub Actions jobs

```text
tailor matrix --format github --max-jobs 4
```

This uses exactly the same planner, cap and work-order contents as ADO. Its envelope is an
`include` array of `job` and `TAILOR_WORK_ORDER` string fields. More than 256 generated jobs
is an error; reduce the count with `--max-jobs`.

The workflow publishes the JSON through `$GITHUB_OUTPUT`; Tailor does not write that file itself.
For example, assuming the same Tailor version is installed in each job:

```yaml
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      matrix: ${{ steps.emit.outputs.matrix }}
    steps:
      - uses: actions/checkout@v7
      - id: emit
        shell: python3 {0}
        run: |
          import json
          import os
          import subprocess

          matrix = json.loads(subprocess.check_output(
              ["tailor", "matrix", "--format", "github", "--max-jobs", "4"],
              text=True,
          ))
          with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
              output.write("matrix=" + json.dumps(matrix, separators=(",", ":")) + "\n")
  build:
    needs: plan
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      max-parallel: 4
      matrix: ${{ fromJSON(needs.plan.outputs.matrix) }}
    env:
      TAILOR_WORK_ORDER: ${{ matrix.TAILOR_WORK_ORDER }}
    steps:
      - uses: actions/checkout@v7
      - shell: python3 {0}
        run: |
          import os
          import subprocess

          command = ["tailor", "build", "--work-order-inline", os.environ["TAILOR_WORK_ORDER"]]
          subprocess.run(command + ["--plan"], check=True)
          subprocess.run(command, check=True)
```

GitHub `max-parallel` limits concurrent jobs, not their number. Each generated job needs a
suitable engine/host configuration and isolated writable state, as with ADO.
