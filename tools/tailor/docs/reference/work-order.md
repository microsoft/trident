# Work-order reference

A work order selects cells from the current workspace. It does not replace `tailor.yaml` or
`image.yaml`, configure the runtime, or freeze inputs across revisions.
Read it with `build -w PATH` or `build --work-order-inline YAML_OR_JSON`.

YAML and JSON use the same [structural schema](work-order.schema.json).
Workspace names, axes, values and selection results are validated separately.

## Fields and forms

| Field | Type | Meaning |
| --- | --- | --- |
| `schemaVersion` | integer | Required; exactly `1`. |
| `description` | string | Optional human metadata; no selection effect. |
| `images` | list of strings | Known image names for an image slice. |
| `select` | axis name to list of strings | Filters `images`: OR within an axis, AND across axes. Omitted means unrestricted. |
| `selections` | list of objects | Each object contains `images` and optional `select`, using the same rules. |
| `slugs` | list of strings | Exact requested cells added by union, never filtered by `select`. |
| `cells` | list of strings | Exclusive resolved form: exact requested slugs, not objects or implicit producers. |

Every form requires `schemaVersion`; `description` is always optional.

| Form | Required | Optional | Forbidden |
| --- | --- | --- | --- |
| Image slice | `images` | `select`, `slugs` | `selections`, `cells` |
| Multiple slices | `selections` | `slugs` | Top-level `images`, `select`, `cells` |
| Exact-only | `slugs` | None | `images`, `select`, `selections`, `cells` |
| Resolved | `cells` | None | `images`, `select`, `selections`, `slugs` |

Supplied lists and filters must be nonempty. Name/value lists contain unique nonblank strings.
Names match exactly; unknown fields and explicit `null` values fail. Different clauses may
overlap; the same cell is built once.
Numeric spellings `1`, `1.0` and `1e0` are equivalent for `schemaVersion`; serialization
normalizes them to `1`. Strings, booleans and other numeric versions are rejected.
Distinct cells sharing a slug are rejected rather than silently overwriting an image or artifact.

## Examples

An amd64 slice plus an arm64 exact addition:

```yaml
schemaVersion: 1
images: [gizmo]
select: {arch: [amd64]}
slugs: [gizmo_minimal_arm64_cosi]
```

Different filters:

```yaml
schemaVersion: 1
selections:
  - images: [gizmo, installer]
    select: {arch: [amd64]}
  - images: [qemu]
    select: {arch: [arm64]}
```

Exact-only:

```yaml
schemaVersion: 1
slugs: [gizmo_minimal_amd64_cosi]
```

Resolved:

```json
{"schemaVersion":1,"cells":["gizmo_minimal_amd64_cosi","gizmo_full_amd64_cosi"]}
```

Both exact forms still expand dependencies. Generation and execution must use the same workspace
revision and compatible Tailor version.

## Validation and dependencies

Every image, slug, axis and listed value must exist; valid entries cannot mask typos.
Each clause must select cells after skip handling. Errors identify the source and clause/field.

Naming an image overrides image-wide skip. Exact slugs and filters pinning a skipped fragment's
coordinate override fragment skip; unrelated filters do not. Base/image-input references add
their paired producer cells, including required skipped cells. `dependsOn` adds all normally
enabled prerequisite cells independent of consumer filters, retaining fragment skips.
Dependencies expand transitively and shared cells are deduplicated. Order-only outputs do not
become consumer fingerprint inputs.

## Job grouping

Independent coordinates of an image can run in separate jobs. All scheduled output formats at
the same image, axis values and architecture stay together because they may share sidecar files.
Paired base/input dependencies connect their producer and consumer groups; a shared producer is
built only once. Image-wide `dependsOn` barriers keep all scheduled cells of both images together.

Groups are the **weakly connected components** of those relationships, ignoring edge direction.
For example, `base-os` and `derived` can form separate amd64 and arm64 groups when their only
dependency is paired by architecture. `--max-jobs` packs independent groups into fewer jobs,
largest-first by scheduled-cell count, but never splits a group.

Job keys include the scheduled cell identities; do not treat them as image names or stable
across selection changes. Isolate each job's checkout and writable paths. Auxiliary output paths
must be distinct across groups; Tailor does not discover arbitrary files written by IC or scripts.
Prefer [`${slug}`](image-yaml.md#unique-build-identifiers-with-slug) in auxiliary filenames to
distinguish every output cell. Formats at the same coordinate still stay together.

See [Build work orders](../how-to/build-work-orders.md) and the [CLI reference](cli.md).
