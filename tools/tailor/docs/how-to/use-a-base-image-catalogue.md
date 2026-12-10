# Use a base-image catalogue

A **base-image catalogue** keeps base-image paths in one place and lets images reference them by name,
so the build always consumes a local file (no build-time registry pull). Use it when several images
share base files, when you build per-arch local bases, or when CI places base images out-of-band.

## 1. Declare the slots

Add a `baseImages:` list to `tailor.yaml`. Each slot has a unique `name`, a local `path`, and an optional remote `source`
that `tailor bases download` pulls from:

```yaml
# tailor.yaml
baseImages:
  - name: baremetal
    path: bases/baremetal.vhdx      # build input + download target (workspace-root-relative)
    arch: amd64
    source:
      azureLinux:
        version: "3.0"
        variant: baremetal
  - name: core_arm64
    path: bases/core_arm64.vhdx
    arch: arm64
    source:
      oci:
        uri: registry.example/core:3.0
  - name: qemu
    path: bases/qemu.vhdx           # no source: filled by a CI feed, download skips it
```

## 2. Reference a slot from an image

```yaml
# image.yaml — default base (amd64)
base:
  ref: baremetal
```

Swap slots per arch with a fragment — the slot's `arch` reconciles with the cell's:

```yaml
# by-arch/arm64.yaml
base:
  $set:
    ref: core_arm64
```

## 3. Fill the slots

Locally, download pulls every sourced slot whose file is missing (idempotent):

```console
$ tailor bases download          # all sourced, missing slots
$ tailor bases download baremetal --force   # re-pull one, even if present
```

In CI the feed step writes the same files; verify they landed before building:

```console
$ tailor bases verify            # fail fast if any referenced slot file is missing
```

### Azure Linux 4 minimal-OS

The public minimal-OS catalogue carries XZ-compressed VHDX layers. Declare one
slot per architecture using its OCI reference:

```yaml
baseImages:
  - name: minimal_os
    path: bases/minimal-os.vhdx
    arch: amd64
    source:
      oci:
        uri: mcr.microsoft.com/azurelinux/catalog/minimal-os:4
  - name: minimal_os_arm64
    path: bases/minimal-os-arm64.vhdx
    arch: arm64
    source:
      oci:
        uri: mcr.microsoft.com/azurelinux/catalog/minimal-os:4
```

```console
$ tailor bases download minimal_os minimal_os_arm64
```

Tailor selects the platform, verifies the registry layer, decompresses XZ and
atomically publishes the VHDX at the slot's local path. Its recorded SHA-256 and
size describe the decompressed disk. Failed downloads or decoding leave an
existing file unchanged. Raw image layers remain supported; no `oras` or `xz`
executable is required.

### Optional OCI signature verification

Supply both a Notation executable and a trusted CA certificate to require
signature verification for downloaded artifacts:

```console
$ tailor bases download minimal_os --notation-path /opt/notation/notation --notation-cert /path/to/microsoft-root.crt
```

For Microsoft-published images, the certificate is
[Microsoft Supply Chain RSA Root CA 2022](https://www.microsoft.com/pkiops/certs/Microsoft%20Supply%20Chain%20RSA%20Root%20CA%202022.crt).
Choose the certificate from a trusted source; the supplied CA determines which
signers are accepted.

Tailor creates a temporary, isolated Notation configuration with a strict policy
for the source repository and the supplied certificate as its CA trust anchor.
No global Notation setup or policy import is needed. It verifies the selected
platform manifest by digest before downloading its disk layer. Verification
failure stops the download and leaves an existing destination unchanged.

Omit both options to download without signature verification; supplying only one
is an argument error. Existing local files are still skipped unless `--force` is
specified. `tailor bases verify` remains a file-presence check.

## 4. See which slots the matrix needs

`tailor matrix --format json` tags each catalogue-backed cell with `baseImage`, so you download or
verify only what the selected cells use:

```console
$ tailor matrix --format json | jq -r '.[].baseImage' | sort -u
```

See [`baseImages` reference](../reference/tailor-yaml.md), [the `image` base kind](../reference/image-yaml.md),
and [Base images](../explanation/base-images.md).
