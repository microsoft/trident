# `image.yaml` reference

An image definition lives in an `image.yaml`. The top level belongs to tailor. The `config:` value is opaque Image Customizer YAML: tailor merges it structurally and passes it to IC.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `name` | string | yes | Image id used by CLI and slugs. Use `[A-Za-z0-9.-]+`; `_` is reserved as the slug separator. |
| `skip` | bool | no | Default `false`. When `true`, the image is excluded from **bulk** selection — any command run with no image named (`build`, `matrix`, `slugs`, `validate`, `render`, `export`, `clean`, …), so a pipeline that runs those over all images never picks it up. Build it by naming it explicitly (`tailor build <name>`); `tailor list` marks it `(skip)`. Useful for an experimental config that isn't ready to build in CI. **Also valid in a `by-<axis>/<value>.yaml` fragment** — there it drops every cell that picks that value from bulk selection, unless the run pins that value (`-s <axis>=<value>`) or names the cell (`--cell <slug>`); a non-pinning selector like `-s arch=amd64` does *not* resurrect it. Fragment `skip` merges last-wins (a more-specific fragment may set `skip: false`). |
| `toolchain` | string or `{name, container, version?, tag?, pull?}` | no | Workspace toolchain name or inline toolchain. Defaults to workspace default or built-in `latest`; `pull` defaults to `missing`. |
| `toolsDir` | `{source}` | no | Tailor-managed IC `--tools-dir`. `source` is a `toolsDirSources` name or inline `{container, tag?, pull?}`. Always bound writable as a per-cell copy under `runtime.buildDirBase` (which defaults to `<output>/.tailor/build`). |
| `matrix` | ordered map `axis: [values]` | no | User-defined axes; their cartesian product is the candidate cells. Omit for one cell. Declaration order controls slug order and fragment precedence — order axes widest → most-specific (so `arch` is first). |
| `selectors` | `{ include?, exclude? }` | no | Which cells of the `matrix:` product to build. Lists of **selectors** (sub-cubes); `include` is an allowlist, `exclude` a denylist. Requires `matrix:`; omitted ⇒ the full product. |
| `outputs` | list of `{format, skip?, cosiCompressionLevel?, compression?}` | no | Defaults from workspace or built-in `cosi`. One artifact per cell × output; `skip: true` makes that output opt-in. |
| `base` | one of `path`, `oci`, `azureLinux`, `ref`, `image` | conditional | Exactly one base resolves per cell. `ref: <name>` references a `baseImages:` slot; `image: <name>` bases on another workspace image's output (see [Inter-image dependencies](#inter-image-dependencies)). |
| `features` | string list | no | Enables matching `by-feature/<name>.yaml` fragments. Does not multiply cells. |
| `imports` | namespace-to-path map | no | Explicit image-relative typed-value libraries. |
| `variants` | named value declarations | no | Typed constants or explicit axis tables, selected at use sites. |
| `params` | scalar map | no | Values interpolated into `config:` strings with `${name}`. Params may reference other params. |
| `rpmSources` | path list | no | Each path is a directory of RPMs or a `.repo` file; passed as IC `--rpm-source`. |
| `operation` | `customize` or `convert` | no | Default: `customize`. |
| `outputArtifacts` | `managed`, `scratch`, or `strip` | no | Policy for unsigned cells using IC's `output-artifacts` preview flag. Overrides `defaults.outputArtifacts`; see [Staging extracted artifacts](#staging-extracted-artifacts). |
| `signing` | `true` or profile id | no | Opt in to the signed-image pipeline. `true` ⇒ the workspace `signing.default` profile; a string ⇒ that named profile; omitted ⇒ unsigned. See [Sign an image](../how-to/sign-an-image.md). |
| `extraDependencies` | path list | no | Extra files/directories to hash for incremental checks; use for IC-config-referenced assets. |
| `dependsOn` | string list | no | Order-only build dependencies on other workspace images. See [Inter-image dependencies](#inter-image-dependencies). |
| `inputs` | list of `{name, image, output?, cell?}` | no | Named producer artifacts embedded in `config:` via `${inputs.<name>}`. See [Embedding an artifact with `inputs:`](#embedding-an-artifact-with-inputs). |
| `extraParams` | list of `{param, value?}` | no | Extra Image Customizer command-line flags, appended verbatim after every flag tailor manages. For experimental/non-standard IC builds. See [Extra params](#extra-params). |
| `config` | mapping | conditional | Inline IC config for `customize`. Path-string configs are not supported; `convert` does not use a config. |

Top-level keys are checked: an unknown tailor field is an error. Tailor does not validate the
Image Customizer schema *inside* `config:`; use IC for that check.

## Interpolation and local inputs

`params` values may be strings, numbers, or booleans. `${axis}` and `${param}` expand in **string
values** of `config:` (not mapping keys); parameters may reference other parameters. Unknown names,
unterminated expressions, and parameter cycles are errors. For example:

```yaml
matrix:
  arch: [amd64, arm64]
params:
  hostLabel: "node-${arch}"
config:
  os:
    hostname: "${hostLabel}"
```

`base.oci.platform: "linux/${arch}"` also expands per cell. Relative `base.path`,
`rpmSources`, and `extraDependencies` paths resolve from the image directory (for an inline
workspace image, the workspace root). `extraDependencies` tracks IC-referenced scripts or files for
incremental builds; `rpmSources` accepts RPM directories or `.repo` files and is passed as
`--rpm-source`. Neither changes the IC config.

### Unique build identifiers with `${slug}`

Use **`${slug}` as the preferred identifier for a particular image build** and for unique
auxiliary output filenames. It is the full cell slug from `tailor matrix`: image name, axis
values, resolved architecture and output format, for example `gizmo_small_arm64_cosi`.
Different formats get different slugs even when their other axes match.

`${slug}` expands in `config:` string values, directly or through `params`:

```yaml
params:
  manifestPath: "../../artifacts/${slug}.spdx.json"
config:
  previewFeatures: [package-manifest]
  os:
    packages:
      manifest:
        mode: create
  output:
    packageManifest:
      path: "${manifestPath}"
```

The package-manifest fields require a supporting IC version. This produces separate manifest
paths for COSI and VHD builds instead of both writing the same filename.

`slug` is reserved: do not declare an axis or parameter with that name. It is unavailable in
`base:` because base resolution precedes the final slug. Mapping keys are not interpolated.
The slug has no artifact extension, compression suffix, clone suffix or run identifier;
isolate concurrent/repeated builds separately.

## Tools dir

Use `toolsDir:` when the image needs an external package-manager userspace for IC operations. The
`source` is either a name from workspace `toolsDirSources:` or an inline container source. The
tools-dir is always bound **writable** as a per-cell disposable copy under `runtime.buildDirBase`
(IC rewrites `resolv.conf` inside the tools chroot during package operations, so a read-only bind
cannot work). `runtime.buildDirBase` defaults to `<output>/.tailor/build`, so no configuration is
needed; set it to override the location. Inline sources
accept the same `pull: always | missing | never` policy as workspace `toolsDirSources`; local-only
images without a `RepoDigest` run by local image `Id` (not portable across machines). The inline IC
`config.previewFeatures` list must include `tools-dir`.

```yaml
toolsDir:
  source: base

config:
  previewFeatures:
    - tools-dir
```

```yaml
toolsDir:
  source:
    container: quay.io/fedora/fedora
    tag: "42"
    pull: missing

config:
  previewFeatures:
    - tools-dir
```

tailor exports the source container to `runtime.imageCacheDir/tools-dirs/<digest>` and passes the
translated `/host/...` path to customize passes only. It never emits `--tools-dir /`, and convert or
inject-files passes do not receive the flag.

## Staging extracted artifacts

For an **unsigned** cell whose IC `config.previewFeatures` contains `output-artifacts`, tailor
handles `config.output.artifacts` using `outputArtifacts` (or workspace
`defaults.outputArtifacts`). The default is `managed`:

```yaml
outputArtifacts: managed
config:
  previewFeatures: [output-artifacts]
  output:
    artifacts:
      items: [ukis]
      path: ./extracted
```

| Policy | What happens to the IC `output.artifacts` block |
| --- | --- |
| `managed` (default) | Rewrite its `path` to `<output-dir>/<slug>.artifacts`, keep and chown the extracted files. |
| `scratch` | Rewrite its `path` to tailor-owned scratch beside the image definition; reclaim after the run. |
| `strip` | Remove the block and its `output-artifacts` preview flag before calling IC. |

The declared `path` is replaced for `managed` and `scratch`. Without the IC preview flag, tailor
does not apply this policy. Signing has its own extraction/re-injection flow; see
[Sign an image](../how-to/sign-an-image.md). `tailor render` and `export` write the *authored*
config, not the temporary working copy used during execution.

## Extra params

`extraParams:` passes extra flags straight through to Image Customizer, for experimental or
non-standard IC builds that expose options tailor does not model. Each entry is a `param` flag with
an optional `value`, joined with a single `=`:

```yaml
extraParams:
  - param: --experimental-thing   # → argv token: --experimental-thing=fast
    value: fast
  - param: --debug-stage          # → bare flag: --debug-stage
```

The flags are appended **verbatim, after every flag tailor manages**, to the `customize`/`convert`
invocation (and to the signed-build `customize` pass). They are part of the incremental fingerprint,
so changing a `param` or `value` rebuilds the affected cells.

`extraParams` is **mergeable like `rpmSources`**: it is concatenated across the base document and
every matched fragment, base → most-specific, so a `by-<axis>/<value>.yaml` fragment can add a flag
for just its cells.

A flag tailor already emits itself (`--config-file`, `--build-dir`, `--output-image-file`,
`--output-image-format`, `--rpm-source`, `--tools-dir`, `--image`, `--image-file`,
`--image-cache-dir`, `--cosi-compression-level`, and the `--log-*` flags) is **rejected** — tailor
owns those, and a duplicate would fight its own argument. Use the modelled field instead.

## Matrix

`matrix:` declares the axes; their cartesian product (in declaration order) is the candidate cells.
The optional `selectors:` block chooses which of those cells to actually build.

```yaml
matrix:                   # axes only — order widest → most-specific (arch first)
  arch: [amd64, arm64]
  edition: [lite, pro]
  channel: [stable, edge]

selectors:                # omit entirely ⇒ build the full product
  include:                # allowlist: keep cells matched by any selector (full product if absent)
    - { arch: amd64 }                        # every amd64 cell
    - { arch: arm64, edition: lite }         # plus the lite arm64 cells (channel expands)
  exclude:                # denylist: then drop cells matched by any selector (exclude wins)
    - { edition: pro, channel: [stable, edge] }   # a value may be a list
```

A **selector** is a partial assignment over the axes: each axis is pinned to a value or a **list** of
values, and **omitted axes match every value**. The final cell set is the union of the `include`
selectors (or the full product when `include` is empty), minus the union of the `exclude` selectors.

Axes are closed: every selector and `by-<axis>/<value>.yaml` fragment path must use declared axis
names and values. Selecting zero cells from a non-empty matrix is an error.

## Architectures

`arch` is the one **reserved** axis. Its values are closed to `amd64` and `arm64`, and the cell's
arch drives `--platform linux/<arch>`, per-arch base selection, the slug, and `${arch}`. Each cell
has exactly one arch, resolved in this order:

1. the `arch` matrix axis, one cell per value (`matrix.arch: [amd64, arm64]`);
2. else the **base image's own arch** — a `baseImages:` slot's `arch`, a local `path` base's `arch`,
   or an `oci.platform`'s arch component;
3. else **`amd64`**.

There is no `architectures:` field — neither per-image nor a workspace default. Declare a non-default
arch with the axis, or let the base image's own arch supply it. The default is fixed at `amd64` and
never the host arch, so a workspace builds the same set everywhere. See
[Target architectures](../explanation/target-architectures.md)
and [Cross-arch building](../how-to/cross-arch-building.md).

## Typed values

Use one baseline with named values for meaningful family decisions. `value` accepts any YAML
value; `axes` plus `values` selects an exact nested table entry in the declared axis order.
The two forms are exclusive. Names and import aliases match `[A-Za-z_][A-Za-z0-9_-]*`;
`::` and `#` are reference syntax, not name characters.

```yaml
imports:
  platform: ../common/platform-values.yaml
variants:
  layout:
    axes: [scenario]
    values:
      base: {size: 10G, outputs: [{format: qcow2}]}
      update: {size: 5G, outputs: [{format: cosi}]}
base: {$select: platform::base}
outputs: {$select: layout#/outputs}
rpmSources: {$select: platform::rpms}
config:
  storage:
    disks:
      - partitionTableType: gpt
        maxSize: {$select: layout#/size}
```

Libraries contain `imports` and `variants` with the same declaration syntax. A selected library
value resolves local names and imports in its defining library, never the caller's namespace.
Import paths are relative to the declaring file. `$include` retains image-relative filenames,
including nested includes; ordinary base/asset paths and shell strings are not automatically rebased.

`$select` replaces exactly one YAML value without stringification. In direct list-item position,
a selected list splices one level, preserving order and duplicates. Ordinary nested lists stay nested.
`#/field` projects a JSON-pointer field before expansion; unused fields/axis rows/import files stay
lazy. Empty lists, null values and missing names are distinct. There is no fallback or inferred file.

Only `config`, `base`, `outputs` and `rpmSources` support references. They expand per cell before
their existing merge/typed decoding boundaries, including matched external-fragment contributions.
External fragments share the image's value namespace. Matrix, selectors, identity and signing stay
static. `${...}` string interpolation remains a separate later pass.

`$include` and `$select` share canonical file/pointer cycle detection. Errors name the cell, use site,
defining file and reference chain. Expansion is bounded to 64 nested steps and 100,000 visited nodes.
`tailor explain` reports the selected record/field and use site. Rendered config/base/RPM inputs retain
their existing fingerprint paths; external assets still require `extraDependencies` declarations.
Declaring an entire library there intentionally hashes all its bytes, including unselected values.

## Fragments

Per-cell deltas live in `by-*/` files. Their **path** supplies a condition; an optional inline
`match:` adds another condition (it does not replace the path predicate):

| Path | Applies when | Kind |
| --- | --- | --- |
| `by-arch/amd64.yaml` | `arch == amd64` | single axis, single value |
| `by-mode/dev+test.yaml` | `mode ∈ {dev, test}` | single axis, **disjunction** |
| `by-boot+verity/uki+root.yaml` | `boot == uki` **and** `verity == root` | multi-axis **conjunction** |
| `by-feature/<name>.yaml` | the feature is enabled | feature flag |

`+` joins axes in the directory and values in the file. A directory naming **one** axis lets the file list
several values (a disjunction, in the axis's declared value order); a directory naming **several** axes
takes exactly one value per axis, positionally, with the axes in matrix-declared order. `image.yaml` is the
base (applies to every cell).

### Inline `match:`

Inside a `by-*/*.yaml` fragment, a leaf mapping tests axis values (equality for a string,
membership for a list); multiple keys in one leaf are ANDed. The special `feature` key tests the
image's `features:` list (a list value matches **any** named feature). Combine leaves with
`all: [<predicate>, ...]`, `any: [<predicate>, ...]`, and `not: <predicate>`; nesting is supported.
Missing axes and disabled features do not match their leaf.

```yaml
# by-arch/amd64.yaml
match:
  all:
    - any:
        - channel: stable
        - feature: diagnostics
    - not:
        variant: minimal
config:
  os:
    hostname:
      $set: diagnostic-amd64
```

This applies only to `amd64` cells (the path), with a non-`minimal` variant and either
`channel=stable` or the `diagnostics` feature. Inline `match:` is **not** a top-level
`image.yaml` field, nor a substitute for declaring axes/features. It changes which cells receive
this fragment, **not** its sort order: even complex matches retain their path-based precedence.
`tailor explain <image> --cell <slug>` lists only fragments that actually apply; its reason label
describes the path predicate. See [Field-specific merging](directives.md#field-specific-merging)
for which top-level fields a fragment may contribute.

Apply order is merge precedence; **conflicting plain scalars error** rather than silently
overriding. Fragments are sorted by **arity** (multi-axis composites after single-axis and feature
fragments), then **axis-declaration order** (features follow matrix axes at the same arity), then
**breadth** (broader disjunctions first). See [Merge model](../explanation/merge-model.md).

## Base sources

```yaml
base:
  path: ./bases/gizmo-amd64.img
```

```yaml
base:
  oci:
    uri: "registry.example/gizmo/base:edge"
    platform: "linux/${arch}"
```

```yaml
base:
  azureLinux:
    version: "3.0"
    variant: minimal-os
```

```yaml
base:
  ref: baremetal          # a named slot in tailor.yaml `baseImages:`
```

For an `oci` or `azureLinux` base, tailor resolves a registry digest for the run and passes IC
`--image oci:<repo>@sha256:…`. A tag may resolve to different bytes on a later run. Image
Customizer downloads OCI inputs behind a **preview feature**, and tailor never edits your IC
`config:`, so you must enable it yourself in the image's `config:`:

```yaml
config:
  previewFeatures:
    - input-image-oci
```

Registry bases also need an image cache directory; tailor defaults `runtime.imageCacheDir` to
`<workspace>/.tailor/cache` when you set none (see [tailor.yaml](tailor-yaml.md)).

The `arch` component of an `oci.platform` must match the cell's arch, so `linux/${arch}` is the safe
spelling. Pinning a fixed `platform: linux/arm64` on an amd64 cell is a validate-time error.

A `ref:` base references a named slot from the workspace `baseImages:` catalogue and resolves to
that slot's local file (the path lives once, in `tailor.yaml`). Use it for the file-based, registry-pull-free
flow Trident needs — see [`baseImages` in tailor.yaml](tailor-yaml.md), [Use a base-image catalogue](../how-to/use-a-base-image-catalogue.md),
and [Base images](../explanation/base-images.md).

## Inter-image dependencies

One image can build on another image in the same workspace. Today this is expressed as a **base**:

```yaml
# derived/image.yaml — customize another workspace image's output further
base:
  image: base-os          # a member image name
  output: raw             # which producer output (format name); optional if it has one output
  cell: { flavor: min }   # pin producer axes this image doesn't share (see below)
```

`base: { image }` resolves, **per cell**, to the producer's published artifact for the paired cell,
then behaves exactly like a `path` base. tailor builds the producer first: a single `tailor build`
orders the images topologically, and `tailor build derived` builds `base-os` before `derived`. A
producer rebuild re-fingerprints its consumers (their base content-hash changes), so incremental
builds stay correct. A dependency **cycle** is a hard error.

**Cell pairing.** For each consuming cell, the producer cell is chosen by matching axes the two share
(canonically `arch` — an `arm64` consumer pairs with the producer's `arm64` output), plus any
`cell:` pins for producer axes the consumer lacks. An unpinned producer-only axis is ambiguous (an
error); a coordinate that names no producer cell, an unknown output format, or a bad pin are errors —
all surfaced by `tailor validate`.

**`output`** is the producer output's **format name** (e.g. `raw`, `vhd-fixed`, `cosi`), not a file
extension; tailor derives the extension (and appends `.zst` if that output is compressed). It is
optional only when the producer declares a single output.

`dependsOn: [<image>, …]` declares an **order-only** dependency: the listed images build first, but
they contribute nothing to this image's fingerprint. Their enabled cells build without the
consumer's axis/slug filters, including for `tailor build <consumer>`; fragment-skipped cells
stay excluded. Use it when an image must run after another but references none of its output.
(An `image` base or input already implies the edge — don't restate it.)

### Embedding an artifact with `inputs:`

To consume a producer's artifact *inside* `config:` (e.g. as an IC `additionalFiles` source),
declare it in `inputs:` and reference it by name as `${inputs.<name>}`:

```yaml
inputs:
  - name: payload            # the interpolation key
    image: installer-payload # producer image
    output: cosi             # format name; optional if single-output
    cell: { flavor: min }    # pin producer axes this image doesn't share

config:
  os:
    additionalFiles:
      - source: "${inputs.payload}"   # → the resolved producer artifact path
        destination: /images/payload.cosi
```

`${inputs.<name>}` is substituted with the resolved producer artifact path (same per-cell pairing and
`output`/`cell` rules as `base: { image }` above), and the artifact is content-hashed into the
fingerprint — so a producer rebuild rebuilds this image, and you never hand-write a
`../…/artifacts/…` path. A `${inputs.<name>}` that names no declared input is an error. `inputs`
entries whose kind is `image` add a build-order edge; each input `name` is unique per image.
Substitution applies only to `config:` values, **not** to `rpmSources` or other tailor-level paths.

## Output spec

```yaml
outputs:
  - format: cosi
    cosiCompressionLevel: 6
  - format: vhd-fixed
    compression: zstd      # tailor compresses the artifact → <slug>.vhd.zst
```

`format` is required. `cosiCompressionLevel` and `compression` are optional; there is no output
`name` field. The cell slug determines the artifact name.

### `skip`

Default `false`. An output with `skip: true` is omitted from ordinary selection, even when the image
is named explicitly or axes are pinned. Select its exact slug with `--cell` (or `build <slug>`) to
opt in. Paired `base`/`inputs` dependencies also opt in; order-only `dependsOn` does not.
The same rule applies to workspace `defaults.outputs` and outputs added by fragments.
See [Optional outputs](output-formats.md#optional-outputs).

### `compression`

Post-build compression tailor applies to the artifact. Image Customizer writes the raw image (e.g.
`<slug>.vhd`); tailor then streams it through the codec and publishes `<slug>.vhd.zst`, removing the
uncompressed original. This is a **tailor** step, not an IC feature, and is independent of
`cosiCompressionLevel` (which is IC's own COSI compression).

| Codec | Suffix |
| --- | --- |
| `zstd` | `.zst` |

`compression` is **invalid** for `cosi` (already compressed by IC), `iso` (compressing the image
breaks bootability), and the `pxe-*` outputs (a directory / an already-gzipped tar) — `validate`
rejects those combinations. It applies to the raw disk-image formats: `vhd`, `vhd-fixed`, `vhdx`,
`qcow2`, `raw`, `baremetal-image`. Changing it re-fingerprints the cell, so the artifact rebuilds.
