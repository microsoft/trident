# Skip experimental cells in bulk runs

Exclude an entire image from no-argument bulk commands:

```yaml
# gizmo/image.yaml
name: gizmo
skip: true
base: { path: ./input.img }
config:
  os:
    hostname: gizmo
```

`tailor build` and `tailor matrix` omit it, but `tailor build gizmo --dry-run` selects
it explicitly. `tailor list` marks the image `(skip)`.

To skip just one matrix value instead, remove image-wide `skip: true` and declare the axis:

```yaml
# gizmo/image.yaml
name: gizmo
base: { path: ./input.img }
matrix:
  channel: [stable, edge]
config:
  os:
    hostname: gizmo
```

Then set `skip` in the matching fragment:

```yaml
# gizmo/by-channel/edge.yaml
skip: true
```

Bulk selection drops edge cells. Request them by pinning the skipped coordinate:

```bash
tailor build gizmo -s channel=edge --dry-run
```

A selector on a different axis alone does not unskip edge. A more-specific fragment may use
`skip: false` to override the skipped value. This controls *selection*, not whether the YAML is
valid; `tailor validate gizmo -s channel=edge` still renders that cell.

Paired producer cells required through `base: {image}` or `inputs:` bypass fragment skips.
Order-only `dependsOn` prerequisites bypass image-wide skip but retain fragment skips.

To make only a file format opt-in, put `skip: true` on its output spec:

```yaml
outputs:
  - format: cosi
  - format: vhd
    skip: true
```

Naming the image or pinning axes still selects only COSI. An exact VHD slug opts in:
`tailor build gizmo --cell gizmo_stable_amd64_vhd --dry-run` for the matrix above.
Paired `base`/`inputs` references also opt in; order-only `dependsOn` retains output skips.

See [Image definition](../reference/image-yaml.md#fragments).
