# Output formats

`outputs:` is a list of output specs. tailor creates one artifact per selected cell × output. Each
spec's `format` is **required**, and an unknown format is rejected at validate time.

```yaml
outputs:
  - format: cosi
```

| Format | Artifact extension/name |
| --- | --- |
| `cosi` | `.cosi` |
| `vhd` | `.vhd` |
| `vhd-fixed` | `.vhd` |
| `vhdx` | `.vhdx` |
| `qcow2` | `.qcow2` |
| `raw` | `.raw` |
| `iso` | `.iso` |
| `pxe-dir` | directory named as the cell slug |
| `pxe-tar` | `.tar.gz` |
| `baremetal-image` | `.cosi` |

Optional output fields:

| Field | Meaning |
| --- | --- |
| `skip` | Default `false`. Omit this output unless an exact cell or paired dependency requests it; see below. |
| `cosiCompressionLevel` | COSI compression level. tailor passes IC `--cosi-compression-level` when set. |
| `compression` | Post-build compression tailor applies to the artifact (`zstd` ⇒ `<slug>.<ext>.zst`). Not an IC feature; see below. |

There is no `name` output field: filenames come from the cell slug. Both `vhd` and `vhd-fixed`
use `.vhd`; both `cosi` and `baremetal-image` use `.cosi`. Select a producer output by **format**,
not extension. `baremetal-image` retains its VHD-compatible contents; sharing the `.cosi` extension
does not change the format passed to Image Customizer.

For recipe-defined outputs such as package manifests, prefer
[`${slug}`](image-yaml.md#unique-build-identifiers-with-slug) in the filename so each format
writes a distinct file.

## Optional outputs

Keep an intermediate format available without building it by default:

```yaml
outputs:
  - format: cosi
  - format: vhd
    skip: true
```

`tailor build gadget` and bulk builds select only COSI. Pinning axes does not opt in to VHD;
request its exact cell instead, for example `tailor build gadget --cell gadget_amd64_vhd`
or `tailor build gadget_amd64_vhd` for an image with no matrix.

The same filtering applies to matrix, slugs, dry-run, validate, render, export and clean.
A paired `base: {image: gadget, output: vhd}` or `inputs:` reference still schedules the required
VHD before its consumer. Order-only `dependsOn` selects the producer's enabled outputs only.
Unknown selectors and invalid dependency references remain errors.

Output skip is independent of image/fragment skip: naming an image or pinning a skipped fragment
does not opt in to its skipped outputs. An exact cell opts in to both. See
[Skip experimental cells](../how-to/skip-experimental-cells.md).

### Compression

`compression: zstd` makes tailor compress the finished artifact: IC writes the raw image, then tailor
streams it through zstd and publishes `<slug>.<ext>.zst`, dropping the uncompressed original.

Only the raw disk-image formats support it — `vhd`, `vhd-fixed`, `vhdx`, `qcow2`, `raw`,
`baremetal-image`. It is rejected on `cosi` (IC already compresses it via `cosiCompressionLevel`),
`iso` (would break bootability), and `pxe-dir`/`pxe-tar` (a directory / an already-gzipped tar).

```yaml
outputs:
  - format: vhd-fixed
    compression: zstd     # → <slug>.vhd.zst
```

Use `$replace` in a fragment when you want to swap inherited outputs instead of appending another output.
