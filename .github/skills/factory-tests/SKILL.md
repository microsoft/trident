---
name: factory-tests
description: The software factory's test-impact catalog and selector. Maps the paths a change touches to the test suites that verify those behaviours, beyond the standard unit tests, and says which of them can run in the current environment. Used by factory-architect (verification plan), factory-tester (baseline and integration test), factory-quality and factory-analyst (catalog upkeep).
---

# Test-impact catalog

Large repositories have more tests than any one environment can run: unit tests, functional
tests, end-to-end scenarios that need virtual machines, images, KVM, cloud resources or hardware.
Running everything is often impossible; running only the unit tests misses what a change really
risks. The catalog records which suites verify which behaviours, so the factory runs the ones that
matter for each change and is explicit about the ones it could not run.

The catalog is optional. A repository without `.factory/tests/catalog.yaml` uses the protocol as
before: the full validation in `.factory/repo.md`.

## Files

| Path | What |
|---|---|
| `.factory/tests/catalog.yaml` | The repository's catalog (maintained by `factory-analyst`). |
| `.factory/tests/suites/**/<id>.yaml`, `.factory/tests/areas/**/<id>.yaml` | One suite or area per file, used when the catalog file omits `suites` or `areas`. |
| `catalog.schema.json` (this skill) | Its JSON Schema. `schema_version` must match. |
| `select.py` (this skill) | Checks the catalog, probes the environment, and selects suites. Python 3 standard library plus PyYAML. |

The catalog has four parts:

Versioning: readers must reject an unknown `schema_version`. Additive optional fields keep the
version; anything an older reader would misread bumps it, including layout changes such as moving
items to other files (an older reader would not find them).

The capability tokens are a stable contract: runtimes declare which ones they provide. Add new
tokens to the schema when needed, but never rename or remove one.

- **suites**: each test suite, how to run it (`run`) or where it runs (`pipeline`), what it needs
  from the environment (`requires`, a closed list of capability tokens such as `rust`, `docker`,
  `kvm`, `vm-image`, `azure`, `hardware`, `pipeline-only`), its typical duration and the
  behaviours it verifies;
- **areas**: groups of paths (globs; `*` within one path segment, `**` across segments) and the
  product behaviours they implement;
- **rules**: for changes in some areas, the suites that `must` pass and those that `should` run,
  with the reason;
- **always** and **ignore**: suites every change runs, and paths that need nothing more.

Large catalogs can keep `suites` and `areas` out of `catalog.yaml`. When either key is absent, the
selector reads it from the directory of the same name beside the catalog: one item per
`<id>.yaml` file, in any subdirectory (subdirectories are only for grouping and carry no
meaning). The file name is the id, so the file has no `id` key; otherwise it is a single mapping
that follows the schema's `suite` or `area` definition. A list may not be defined in both places. To find what covers a path, read
the rules in `catalog.yaml` and only the area and suite files they name.

## Using the selector

Run it from the repository root. `<skill>` is this skill's directory, `.github/skills/factory-tests`.

```sh
python3 <skill>/select.py probe                       # capabilities of this environment
python3 <skill>/select.py select --paths <planned paths> --format markdown   # at design
python3 <skill>/select.py select --base <base revision> --format markdown    # at integration
python3 <skill>/select.py check                       # after editing the catalog
```

`select` probes the environment unless `--capabilities a,b,c` is given. `vm-image`, `hardware`
and `pipeline-only` cannot be detected, so `probe` never reports them. `vm-image` means the
images a suite needs can be built or obtained here: where a suite's run commands build its own
images, the environment has `vm-image` when it has the capabilities those builds need. Before
the final selection, build or obtain the images (running the suites does this), then select again
with `vm-image` in `--capabilities`; record a gap only for images that cannot be built or
obtained, with the error that shows it.

The output lists every selected suite with its level (`must` or `should`), whether it can run
here and what is missing, the reasons, the changed paths no area covers (`unmapped`),
and the must-run suites this environment cannot run (`blocking_gaps`).

If the script cannot run (for example PyYAML is missing), apply the rules by hand from the
catalog and say so in your report.

## Rules for the factory

- **Baseline (tester).** Run `probe` and record the capabilities in `baseline.md`. If the
  environment can build the images some suites need, say so and how, and include `vm-image` in
  the capabilities you select with; do not record a must suite as a gap just because its images
  do not exist yet. Run on the base any `must`
  suite the change is likely to select; for each one that fails there, record the failing test ids,
  the reason, the command and the base commit, so integration can compare against it.
- **Design (architect).** Run `select --paths` with the files the task plan will touch. Put the
  result in the design's test strategy as the verification plan. The supervisor records any
  blocking gap in `status.md` and the checkpoint at once, so a human learns early.
- **Integration test (tester).** Run `select --base <base>` on the real change. Run every `must`
  suite that can run here, then `should` suites as the time budget allows, longest-value first.
  Never drop a `must` suite: one that cannot run here is reported as `Not run (environment:
  <missing capabilities>)` with where it runs instead (`pipeline`), and listed in the
  `environment_gaps` field of your outcome. A `must` suite that fails at baseline may fail on the
  change only with the same test ids for the same reason, measured on the base in this
  environment during this job and recorded in `baseline.md` with the command and base commit;
  list each such test by name in `environment_gaps`, never as a pass. Any other failure fails the
  suite; re-run a suspected flake once and record both results. You may add suites the selector
  did not pick, with a reason. Report `unmapped` paths in the `unmapped` field of your outcome.
- **Review (quality).** Check that the tester ran what the selection required, and that the
  selection itself looks right for the change; a missing rule is a finding for the analyst
  (`friction`), not a reason to block.
- **Catalog upkeep (analyst).** Add areas or rules for reported `unmapped` paths, fix rules that
  picked the wrong suites, update durations, and remove what no longer exists. Run `check` and
  keep it passing; commit catalog changes with the rest of `.factory/`. Judge "no longer exists"
  against the repository's default branch, not only the job's base: if the job's base is older
  than the catalog, `check` can report paths or packages that the default branch still has.
  Record that as drift in the retrospective instead of editing the catalog.
