# Tailor end-to-end fixture

The [Tailor workflow](../../../.github/workflows/tailor.yml) builds this real workspace with
Image Customizer. Images are built and checked, not booted.

## CI flow

The static binary is built once and shared as an artifact. A planning job runs the pure verbs,
validates/renders the offline `iso` input example, then generates a GitHub matrix for
`appliance` and `derived`.

The [CLI integration tests](../crates/tailor/tests/cli.rs) verify exact cell coverage without
duplicates, two independent groups, and equivalent packing with `--max-jobs 1`.
The workflow only generates and publishes the matrix:

| Matrix job | Real builds and assertions |
| --- | --- |
| `appliance` | `min` raw+zstd and `net` COSI; nonempty, runner-owned artifacts, removed raw original, zstd magic and frame integrity. |
| `base-os` + `derived` | Raw producer followed by its COSI consumer; both artifacts nonempty and runner-owned, consumer not older than producer. |

The uncapped matrix is published through `$GITHUB_OUTPUT`; two independent runners receive
`TAILOR_WORK_ORDER`, pass its value through `--work-order-inline`, preview it, then build it.
Each applies the scoped Ubuntu 26.04 lsblk AppArmor workaround. Cells stay serial within each job.
Workers use a custom scratch base and check per-cell reaping and runner ownership. The appliance
worker also checks incremental default build and sudo-free clean.

The optional VHDs on `appliance.net` and `optional-output` remain exactly selectable but are absent
from default inventory and real artifacts. `optional-output` has an unavailable `pull: never`
toolchain; the default build must never resolve it.

The aggregate `e2e (sample image builds)` status succeeds only when planning and every worker
succeed. This exercises GitHub's actual dynamic-matrix hand-off, not just local JSON conversion.
It does not prove ADO service-level fan-out.

The workspace additionally covers Azure Linux/MCR inputs, fragment overlays, parameter
interpolation, `$include`, inter-image base pairing, artifact compression and janitor ownership.
`iso` remains an offline input/pinning example; it is not selected for real builds.

## Verification helpers

`verify.py` performs the read-only artifact, ownership, compression, dependency-order,
skipped-output and scratch checks. The workflow supplies the binary, work order and scratch
path; real builds and clean operations stay in the workflow.

Run its standard-library tests from `tools/tailor` without an engine or network:

```text
python3 -m unittest discover -b -s e2e -p 'test_*.py'
```

These tests also run in `just check` and CI. To verify an existing completed job, run from
this E2E workspace:

```text
python3 verify.py --tailor /path/to/tailor --work-order-inline "$TAILOR_WORK_ORDER" --scratch /path/to/scratch
```

## Run locally

Inventory and preview need no engine:

```text
tailor matrix appliance derived --format github
tailor build appliance derived --plan
```

To run actual builds, use a dedicated image-build environment with a suitable engine:

```text
tailor build appliance derived
```

## Extend coverage

Keep real-build counts small. When adding an image or cell, update the CLI integration test's
expected coverage and each group's artifact assertions in `verify.py`. Preserve independent
groups if the test is intended to keep exercising multi-runner fan-out.
