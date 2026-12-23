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
Native IC owns SELinux configuration/labeling and service enablement. IC
labels files only when the image enables SELinux, and the minimal-os base
ships no labels, so images that ship SELinux disabled but install a policy
run `common/scripts/selinux-label-disabled.yaml` last. Trident relabels on
install when a Host Configuration enables SELinux, and that fails on
unlabeled files.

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

`baseImages` in `tailor.yaml` owns each local path, architecture and source.
Every Azure Linux image builds from one digest-pinned Azure Linux 3.0
minimal-os image; download the slot for the selected architecture:

```bash
bin/tailor --manifest "$manifest" bases download minimal_os_amd64
```

Recipes install everything else they need on top of minimal-os. Pipelines,
coding agents and developers use the same command. To move to a newer base,
update the digest of both `minimal_os_*` slots.

Azure Linux pre-release validation runs the same recipes on the build under
test: when a run publishes a `base-image-config` artifact (dev builds only),
image jobs place that build's minimal image in the `minimal_os_*` slot and its
RPMs in `artifacts/rpm-overrides`
(`.pipelines/templates/stages/common_tasks/base-image-override.yml`).

The ACL images build from the ACL template image produced by the ACL build
pipeline, and the Ubuntu/GB200 conversions from their vendor images. Place
those at the paths shown by `bases list`; do not replace them with ordinary
VM fixtures.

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
