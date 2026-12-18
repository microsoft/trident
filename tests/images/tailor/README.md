# Tailor test images

This workspace owns all test-image customization, conversion and signing.
Ten family manifests define 42 supported AZL3 cells.
Shared assets live in `common/files`; ordinary config includes and `by-*`
fragments share layouts and hook scalars under `common/scripts/`.

```bash
make bin/tailor
bin/tailor --manifest tests/images/tailor/tailor.yaml matrix --format json
bin/tailor --manifest tests/images/tailor/tailor.yaml validate --strict
```

## Families and contracts

- `trident-mos`: host/containerhost maintenance ISOs.
- `trident-installer`: standard host/container and host-only split ISOs.
- `trident-streaming-installer`: native AMD64/ARM64 streaming ISOs.
- `trident-testimage`: `plain` host/container and ARM64 host COSIs, plus
  AMD64 host/container `root-verity` COSIs.
- `usrverity`: signed host/container UKI COSIs and test CA.
- `vm`: GRUB, GRUB-verity, root-/usr-verity UKI, ordinary ACL-agent and Azure
  base/update roles. Azure bases are fixed VHDs; other bases are QCOW2.
- `acl`: existing AZL3 standard/MSHV base and update roles using genuine ACL-T
  inputs and the specialized `acl-imagecustomizer` toolchain.
- `trident-functest`: functional-test QCOW2 images.
- `azurelinux-direct-streaming-testimage`: native AMD64/ARM64 payload COSIs.
- `external-streaming-conversion`: unchanged Ubuntu/GB200 conversion inputs.

New AZL4 standalone-installer and ACL OS variants are intentionally excluded.
Ordinary-AZL4 ACL-agent VM cases remain supported. ARM VM cells retain the
legacy role set; notably the ARM target named GRUB base uses verity.

Each recipe preserves its role's boot, policy and storage contracts. The
canonical VM UKI flavor is unsigned; other signing profiles are not disabled
to accommodate it. Native4 UKI initialization prepares the shim chain before
offline initialization snapshots the initial ESP, including rollback files.
Native IC owns SELinux configuration/labeling and service enablement; there
are no manual label or xattr-stripping hooks.

Pipeline producers retain public artifact aliases, distinct update outputs
and distro selection. Native ARM jobs run on ARM
agents; they do not depend on host emulation.

## Building images directly

Run these commands from the Trident repository root on a native Linux build
host of the selected architecture. Keep separate checkouts for concurrent
distro/architecture builds. Image Make targets and their filename catalogue
are removed, except the functional-test convenience target.
`make functional-test` builds its image through Tailor; `make bin/tailor` builds only the CLI.

```bash
make bin/tailor
manifest=tests/images/tailor/tailor.yaml
bin/tailor --manifest "$manifest" bases list
bin/tailor --manifest "$manifest" matrix --format json
```

### Base OS inputs

`baseImages` in `tailor.yaml` owns each local path, architecture and supported
registry source. `tailor bases download` fills only missing slot files from
their declared source, so a slot that CI or a local feed download has already
staged is used as-is. Download the required slot, not every architecture:

```bash
bin/tailor --manifest "$manifest" bases download baremetal
```

These slots have a public Azure Linux 3 source:

| Slot | Public source | Difference from the ADO feed input, and how recipes compensate |
| --- | --- | --- |
| `baremetal` | `azurelinux/3.0/image/baremetal:latest` | Ships selinux-policy 2.20250213 and `VARIANT_ID=baremetal`. The `public-inputs` feature pins selinux-policy 2.20240226-14 (`common/public-inputs/selinux-policy-feed-pin.yaml`, #1070). `VARIANT_ID` reaches the COSI metadata from the base before customization, so container A/B update tests built on this source fail until #1069 is fixed or the base is staged without it. |
| `qemu_guest` | `azurelinux/3.0/image/minimal-os` 3.0.20261116, digest-pinned | None known for the VM rollback and servicing tests. |
| `core_arm64` | `azurelinux/3.0/image/baremetal` 3.0.20261116 (arm64), digest-pinned | Hostonly dracut without the feed image's virtio drop-ins. The `public-inputs` feature adds `dracut-nohostonly.conf` to the arm64 direct-streaming payload. |

```bash
bin/tailor --manifest "$manifest" bases download qemu_guest
bin/tailor --manifest "$manifest" bases download core_arm64
```

Build from these sources with the `public-inputs` optional feature, which
applies each image's `by-feature/public-inputs.yaml`:

```bash
bin/tailor --manifest "$manifest" --feature public-inputs build trident-testimage \
    -s arch=amd64,distro=azl3,runtime=host,scenario=base,variant=plain
```

Builds from the feed inputs, including pipelines, omit the flag and render
exactly as before.

The genuine feed inputs stay supported and remain what pipelines use. To use
one locally, stage it at the slot path before building, for example:

```bash
az artifacts universal download --organization https://dev.azure.com/mariner-org/ \
    --project 36d030d6-1d99-4ebd-878b-09af1f4f722f --scope project \
    --feed AzureLinuxArtifacts --name qemu_guest_vhdx-3.0-stable \
    --version '*' --path artifacts/base-inputs/qemu_guest
cp -- artifacts/base-inputs/qemu_guest/*.vhdx artifacts/qemu_guest.vhdx
```

| Package | Local input |
| --- | --- |
| `core_selinux_vhdx-3.0-stable` | `artifacts/core_selinux.vhdx` |
| `core_vhdx-arm64-3.0-stable` | `artifacts/core_arm64.vhdx` |

`core_selinux` (Azure VM images) has no public source and must come from the
feed.

Pipelines retain their existing base-image acquisition tasks. ACL uses
`DownloadPipelineArtifact@2` for pipeline 5304's
`drop_build_acl_template_amd64_customize_and_sign` artifact from a successful
scheduled run with `self=refs/heads/main` and
`azure_container_linux=refs/heads/aclmain`. For a local build, set
`ACL_TEMPLATE_RUN_ID` to a verified matching run and download its artifact:

```bash
az pipelines runs artifact download --organization https://dev.azure.com/mariner-org/ \
    --project ACL --run-id "${ACL_TEMPLATE_RUN_ID:?Set a verified ACL template run ID}" \
    --artifact-name drop_build_acl_template_amd64_customize_and_sign \
    --path artifacts/base-inputs/acl
mapfile -d '' -t images < <(find artifacts/base-inputs/acl -type f -name acl_template_image.vhdx -print0)
[[ "${#images[@]}" -eq 1 && -s "${images[0]}" ]]
cp -- "${images[0]}" artifacts/acl_template_image.vhdx
```

Do not replace the ACL template or MSHV loader with ordinary VM fixtures.
Ubuntu/GB200 conversions likewise require their genuine vendor inputs.
Use `bases list` to see the expected paths.

### Other recipe inputs

Build the required Trident RPMs using the normal product build, then place
only the matching distro/architecture packages in the recipe's isolated
directory. Container-runtime and functional images do not require Trident RPMs.

```bash
mkdir -p bin/RPMS/azl3/amd64 artifacts/rpm-overrides/azl3/amd64
find bin/RPMS/x86_64 bin/RPMS/noarch -maxdepth 1 -type f -name '*.azl3.*.rpm' \
    -exec cp -- '{}' bin/RPMS/azl3/amd64/ \;
```

Use `azl4` and/or `arm64` when appropriate. For ARM64, read `bin/RPMS/aarch64`
instead of `bin/RPMS/x86_64`; include `bin/RPMS/noarch` for either architecture.
Keep any platform overrides and the genuine MSHV loader in the corresponding
`artifacts/rpm-overrides/<distro>/<arch>` directory, creating it even when empty.

VM/ACL recipes need a public SSH key and its retained private counterpart:

```bash
mkdir -p artifacts tests/images/tailor/trident-vm-testimage/files tests/images/tailor/acl/files
make artifacts/id_rsa artifacts/id_rsa.pub
cp artifacts/id_rsa.pub tests/images/tailor/trident-vm-testimage/files/
cp artifacts/id_rsa.pub tests/images/tailor/acl/files/
```

For host MOS and native streaming installers, build `bin/rcp-agent` on the
target architecture and stage the referenced assets:

```bash
make bin/rcp-agent
common=tests/images/tailor/common/files
install -D -m 755 bin/rcp-agent "$common/rcp-agent"
install -D -m 755 bin/rcp-agent tests/images/tailor/trident-mos/files/rcp-agent
cp tools/cmd/rcp-agent/rcp-agent.service "$common/rcp-agent.service"
mkdir -p "$common/mos/"{systemd,selinux-policy,static-pcrlock-files}
cp packaging/systemd/trident-install.service packaging/systemd/tridentd.{socket,service} \
    tools/cmd/rcp-agent/rcp-agent.service "$common/mos/systemd/"
cp packaging/selinux-policy-trident/trident.{if,fc,te} "$common/mos/selinux-policy/"
cp -a packaging/static-pcrlock-files/. "$common/mos/static-pcrlock-files/"
```

The signed `/usr` family additionally needs `openssl` and native `sbsign`.

### Select, plan and build

```bash
bin/tailor --manifest "$manifest" build trident-testimage \
    -s arch=amd64,distro=azl3,runtime=host,scenario=base,variant=plain \
    --clones 2 --output-dir artifacts --plan --format json
bin/tailor --manifest "$manifest" build trident-testimage \
    -s arch=amd64,distro=azl3,runtime=host,scenario=base,variant=plain \
    --clones 2 --output-dir artifacts
```

The plan's `steps[].output` gives the actual output filenames. Clones have
`_clone0`, `_clone1`, etc. Direct Tailor builds retain these native names.
The functional-test Make target copies its image to the filename pytest expects.
The signed `/usr` image publishes `<slug>.ca_cert.pem` alongside its COSI.
CI copies planned outputs into its existing public artifact names so
downstream consumers are unchanged.

Functional suites must run inside a VM, never on the build host. A rendered
plan or successful image build does not establish a VM test pass.
