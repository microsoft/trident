# CLI reference

Global options:

| Option | Meaning |
| --- | --- |
| `--manifest <PATH>` | Path to `tailor.yaml` (uses its parent as the search start), or a directory to search upward from. Default: current directory. |
| `--engine <docker\|podman\|auto>` | Container engine for this invocation. Overrides `runtime.engine`. See [Select a container engine](../how-to/select-a-container-engine.md). |
| `--host <ENDPOINT>` | Engine endpoint for this invocation (`unix://…` or `tcp://…`). Overrides `runtime.host` and `DOCKER_HOST` / `CONTAINER_HOST`. |
| `--log-dir <PATH>` | Persist each cell's full IC debug log to `<PATH>/<slug>.log`. |
| `--ic-log-level <panic\|fatal\|error\|warn\|info\|debug\|trace>` | Set IC's own log level, independent of `-v`/`-q` (default: `debug`; overrides `runtime.logLevel`). |
| `--strict` | Accepted, but currently unused; does **not** promote warnings to errors. |
| `-v`, `--verbose` | Increase verbosity; repeatable. |
| `-q`, `--quiet` | Decrease verbosity; repeatable. |
| `--timestamps <elapsed\|time\|off>` | Leading timestamp on status/log lines (default elapsed). |
| `--version` | Print version, including commit/build metadata. |

These options are global. `--engine`/`--host` take precedence over manifest and environment
engine settings; `--log-dir` takes precedence over `TAILOR_LOG_DIR`, then `runtime.logDir`.
Without a manifest, a standalone `image.yaml` in the search directory is used. Run
`tailor <command> --help` for the installed binary's command-specific flags.

## `tailor init <name> [base|simple|advanced]`

Scaffold a project. Omitted template is `base`.

| Template | Creates |
| --- | --- |
| `base` | `tailor.yaml` plus `<name>/image.yaml`. |
| `simple` | Standalone `./image.yaml`; no `tailor.yaml`; uses built-in default IC toolchain. |
| `advanced` | Like `base`, plus `variant` and `arch` axes, `by-variant/`, `by-arch/`, and `${efiArch}` interpolation. |

## `tailor add image <name>`

Add a member image to an existing workspace. Requires a `tailor.yaml` in the current directory or a parent. Creates `<name>/image.yaml` in the current directory and registers it in `tailor.yaml`.

## `tailor add axis [<image>] <axis>`

Append an axis to an image's `matrix:` and create `by-<axis>/`. The image argument is optional when the workspace has a single image. A placeholder value is inserted so the matrix stays non-empty.

## `tailor build [images...]`

Resolve and run Image Customizer for selected images. Default: all images.

Each positional may be an **image name** or a **cell slug**. A slug (e.g.
`gizmo_pro_arm64_stable_cosi`) builds exactly that cell of its owning image, so you don't have to
name the image and pass `--cell` — `tailor build <slug>` is shorthand for
`tailor build <image> --cell <slug>`. Run `tailor slugs` to list cells.

With `--cell`, name the owning image: an unqualified flag can fail on other workspace images.

| Flag | Meaning |
| --- | --- |
| `-s`, `--select AXIS=VALUE` | Constrain matrix axes. Repeatable. Comma-separated axis pairs are accepted, for example `-s variant=full,arch=amd64`. |
| `--cell SLUG` | Select exact cells by slug. Repeatable. |
| `-w`, `--work-order PATH` | Read YAML/JSON selection from a file relative to invocation CWD. |
| `--work-order-inline YAML_OR_JSON` | Read a YAML/JSON selection directly from the argument; blank values fail. |
| `--plan` | Print the dependency-complete offline schedule without writes; conflicts with `--dry-run`. |
| `--format text\|json` | Plan format (default text); explicit use requires `--plan`. |
| `--force` | Ignore incremental up-to-date checks. |
| `--arch ARCH` | Restrict build to architecture(s). Repeatable. |
| `--output-dir PATH` | Output directory. Default: `<workspace>/artifacts`. |
| `--build-dir-base PATH` | Override `runtime.buildDirBase`: per-cell scratch under this directory; rejects `/`, protected system dirs, `$HOME`, and ancestors of the current directory. A separate filesystem is not required. |
| `--dry-run` | Render each selected container/IC invocation without running it. |
| `--clones N` | Build N clones of each cell — distinct artifacts sharing all meaningful content but differing in incidental details (fresh UUIDs, timestamps), each published as `<slug>_clone<n>`. Default: `1`. |

Builds run sequentially. A hidden `--jobs` argument is accepted but has no scheduling effect; do
not use it to request parallel builds.

Order sources conflict with each other, positionals, `--cell`, `--select` and `--arch`.
Operational flags still apply. Work-order exact slugs are additive; ordinary CLI filters still
intersect. See [Work-order reference](work-order.md).

## `tailor convert <input> --to <format>`

Convert a single image file to another format via Image Customizer (`convert`) — no workspace or
config required. Writes the output beside the input by default (or to `-o`), owned by your user.

| Flag | Meaning |
| --- | --- |
| `--to FORMAT` | Target format (required): `vhd`, `vhd-fixed`, `vhdx`, `qcow2`, `raw`, `cosi`, `baremetal-image`. |
| `-o`, `--output PATH` | Output path. Default: the input's name with the target extension, beside the input. |
| `--container REF` | The Image Customizer image to run. Default: `mcr.microsoft.com/azurelinux/imagecustomizer:latest`. |
| `--arch ARCH` | `amd64` (default) or `arm64` — drives `--platform linux/<arch>`. |
| `--build-dir-base PATH` | Explicit host base for IC scratch; without it, IC uses container-internal `/tmp`. Host paths must pass the same safety guard as build scratch. |
| `--dry-run` | Render the container invocation without running it. |

See [Convert an image format](../how-to/convert-an-image-format.md).

## `tailor validate [images...]`

Render every selected cell without building. Catches tailor-owned config and merge errors. Accepts `-s/--select` and `--cell`.

## `tailor matrix [images...] [--format json|slugs|ado|github]`

Emit selected matrix cells. Default format is `json`.

JSON entries contain `image`, `slug`, `axes`, and `format`, plus `baseImage` when the cell binds to a
`baseImages:` catalogue slot.

| Flag | Meaning |
| --- | --- |
| `--format json` | JSON array of cell objects (default). |
| `--format slugs` | One cell slug per line — feeds `tailor build <slug>` directly. |
| `--format ado` | Dependency-safe jobs carrying scalar JSON `TAILOR_WORK_ORDER` values; grouped automatically. |
| `--format github` | GitHub Actions `{"include":[{"job":"…","TAILOR_WORK_ORDER":"…"}]}` matrix using the same grouped work orders. |
| `--ado VAR_NAME` | Emit the ADO matrix wrapped in a `##vso[task.setvariable]` logging command that sets `VAR_NAME` (e.g. `BUILD_MATRIX`). Implies `--format ado` and conflicts with `--format`. An empty selection exits non-zero. |
| `--max-jobs N` | Positive job-count cap: combines independent groups of interdependent images, never splitting a group; largest-first by scheduled-cell count. Requires `--ado` or `--format ado\|github`. See [Job grouping](work-order.md#job-grouping). |

JSON/slugs remain cell inventories. Migrate old per-cell ADO consumers to
[work orders](../how-to/build-work-orders.md).
GitHub output fails if the generated matrix exceeds 256 jobs; cap it with `--max-jobs`.
The command prints JSON only; publishing through `$GITHUB_OUTPUT` is the workflow's responsibility.

## `tailor slugs [images...]`

Print one selected cell slug per line. Equivalent to `tailor matrix --format slugs`.

## `tailor explain <image|slug>`

Print the **merge order** for each selected cell: the ordered list of applicable fragment files
(base first), each annotated with its *path* predicate and any `$include`d libraries. An inline
`match:` filters applicability but does not appear in the reason label or change precedence. Add
`--with-config` to also print the merged Image Customizer
config. Pass an image name to explain its selected cells, or a cell slug to explain that cell
directly. Accepts `-s/--select` and `--cell`; read-only and offline.

```text
$ tailor explain gizmo --cell gizmo_pro_arm64_stable_cosi
cell  gizmo_pro_arm64_stable_cosi   (arch=arm64, channel=stable, edition=pro)

merge order (top = base, bottom wins):
   1  image.yaml                      base
   2  by-edition/pro.yaml             edition=pro
   3  by-arch/arm64.yaml              arch=arm64
   4  by-channel/stable.yaml          channel=stable
   5  by-edition+arch/pro+arm64.yaml  edition=pro ∧ arch=arm64
```

## `tailor show <image> [field]`

Show dimensions and cell count for one image. Optional fields currently include `name`, `dir`, `outputs`, and `features`.

## `tailor list`

List images and toolchains.

## `tailor render [images...]`

Write merged IC config snapshots to `<image-dir>/.rendered/<slug>.yaml` for selected cells.
Offline; does not run IC. Accepts `-s/--select` and `--cell`.

## `tailor export [images...]`

Render each selected cell's merged Image Customizer config to a committed directory (one
`<slug>.yaml` per cell), so a pipeline can build the images **without tailor**. Offline and pure —
no base/toolchain resolution, no Docker.

Configure it once in `tailor.yaml` so the command is argument-free (ideal for a pre-commit hook or CI
gate):

```yaml
export:
  outputDir: rendered      # committed output dir (relative to the workspace root)
  # scope: configsOnly     # optional; defaults to configsOnly (the only scope today)
  # images: [gadget]       # optional; default = all images
```

| Flag | Meaning |
| --- | --- |
| `--check` | Verify the committed exports match freshly rendered configs; exit non-zero on any changed, missing, or extra (stale) file. Writes nothing. |
| `--output-dir DIR` | Output directory. Default: `export.outputDir` from `tailor.yaml`. |
| `-s`, `--select AXIS=VALUE` | Constrain matrix axes. Repeatable. |
| `--cell SLUG` | Select exact cells by slug. Repeatable. |

`tailor export` writes each `<slug>.yaml` and prunes any stale `*.yaml` in the output directory that no
selected cell produces. The config YAML carries no tools-dir, base, rpm-source, or signing arguments
(the pipeline must supply those). `${inputs.<name>}` producer paths are **not** resolved by export;
avoid exporting those configs unchanged to a pipeline without substituting concrete paths.

## `tailor resolve [images...]`

Inspect the selected images' inputs and print a YAML summary of resolved toolchain, named
tools-dir, and registry-base digests (plus an explicitly configured janitor image). Requires a
reachable container engine and may contact registries. Prints to stdout without building or
writing a file; local-only images without registry digests are omitted from the summary.

## `tailor clean [images...]`

Use the container janitor to remove selected cells' default, **uncompressed** artifacts from
`<workspace>/artifacts` (and the default `<slug>.ca_cert.pem` path for signed cells).
An explicit signing profile `publishCaCert` path is **not** removed. Accepts `-s/--select` and
`--cell`.
Requires a reachable engine. It does **not** remove build stamps, clones, compressed `.zst` outputs,
managed `.artifacts` directories, or outputs from `build --output-dir`; delete those separately.
To regenerate after cleaning, use `build --force` if the stamp still marks a cell up to date.

## `tailor bases list`

List every base-image catalogue slot with its arch, `source` (if any), on-disk presence, and path.
Read-only; requires a `baseImages:` catalogue in `tailor.yaml`.

## `tailor bases download [names...] [--force]`

Materialise base-image catalogue slots from their `source`. Default (no names): every slot that has a
`source` and whose file is missing. Naming a sourceless slot is an error; `--force` re-pulls present
files. Requires a `baseImages:` catalogue in `tailor.yaml`.

Pass `--notation-path <PATH>` and `--notation-cert <CRT>` together to verify downloaded
OCI artifacts with Notation and the supplied trusted CA. Tailor uses an isolated strict
policy, not the user's global policy. Omit both to skip signature verification; supplying
only one is an error. Existing files are still skipped unless `--force` is specified.

## `tailor bases verify [names...]`

Assert base-image slot files exist on disk, failing with the missing names and paths. Default scope is
every slot referenced by the workspace's images; pass names to check only those. The pipeline's "is the
feed download wired?" gate. See [Use a base-image catalogue](../how-to/use-a-base-image-catalogue.md).

## `tailor version`

Print version information. Same source as `tailor --version`.

## `tailor notice`

Print tailor's own MIT license, then the third-party software notices for every dependency compiled
into the binary — each crate's name, version, SPDX identifier, and full license text. The notice is
generated at build time from the resolved dependency set (`Cargo.lock`), so it always matches the
binary you are running. It writes to stdout only (it never creates files); redirect it to archive the
attributions:

```bash
tailor notice > THIRD-PARTY-NOTICES.txt
```

## Exit codes

Every command uses a small, stable exit-code taxonomy so scripts and CI can branch on the outcome:

| Code | Meaning |
| --- | --- |
| `0` | Success. |
| `1` | Build or operational failure (an Image Customizer run failed, an engine error, an I/O error). |
| `2` | Usage or configuration error — bad arguments, an unknown image, an invalid `tailor.yaml`/`image.yaml`, or a dependency cycle. Mirrors clap's own code for bad arguments. |
| `130` | Interrupted (Ctrl+C / SIGTERM): `128 + SIGINT`. The running container is torn down before exit. |

See [Handle exit codes in scripts](../how-to/handle-exit-codes.md).

## Color output

tailor colors its status output (the build status lines, `validate`'s `✓`, and `list`'s headings)
and preserves Image Customizer's colored logs. Color is a single process-wide decision, resolved in
this order:

| Condition | Effect |
| --- | --- |
| `NO_COLOR` is set (any value) | Force color **off**. |
| `CLICOLOR_FORCE` is set (any value) | Force color **on**, even when output is not a terminal. |
| neither is set | Color on only when stderr is a terminal. |

In CI, output is not a terminal, so set `CLICOLOR_FORCE=1` to keep tailor's (and IC's) colored logs —
for example in an Azure DevOps pipeline, which renders ANSI:

```bash
CLICOLOR_FORCE=1 tailor build
```
