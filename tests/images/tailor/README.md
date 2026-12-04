# Tailor test images

This workspace owns all test-image customization, conversion and signing.
Ten typed family manifests define the 42 retained Azure Linux 3 image cells.
Shared assets live in `common/files`; shared hook bodies are named entries in
`common/scripts.yaml`. Local aliases contain no duplicate image configuration.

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
- `trident-usrverity-testimage`: signed host/container UKI COSIs and test CA.
- `vm`: GRUB, GRUB-verity, root-/usr-verity UKI, ordinary ACL-agent and Azure
  base/update roles. Azure bases are fixed VHDs; other bases are QCOW2.
- `acl`: existing AZL3 standard/MSHV base and update roles using genuine ACL-T
  inputs and the specialized `acl-imagecustomizer` toolchain.
- `trident-functest`: functional-test QCOW2 images.
- `azurelinux-direct-streaming-testimage`: native AMD64/ARM64 payload COSIs.
- `external-streaming-conversion`: unchanged Ubuntu/GB200 conversion inputs.

ARM VM cells retain the
legacy role set; notably the ARM target named GRUB base uses verity.

Each recipe preserves its role's boot, policy and storage contracts. The
canonical VM UKI flavor is unsigned; other signing profiles are not disabled
to accommodate it. Native IC owns SELinux configuration/labeling and service enablement; there
are no manual label or xattr-stripping hooks.

Public artifact aliases and distinct update outputs are preserved. Native ARM jobs run on ARM
agents; they do not depend on host emulation.

## Local builds

See [compatibility commands](../builder/README.md) for public Make targets,
base acquisition, architecture-isolated RPM staging, keys and clones.
Direct SDK invocations require the staged inputs referenced by the recipes.
Host MOS and streaming installers additionally stage the native RCP agent;
MOS stages canonical policy, systemd and PCR sources into its workspace.

Functional suites must run inside a VM, never directly on the build host.
Rendering and successful image construction do not establish a VM test pass.

Base inputs are catalogue slots in `tailor.yaml`; registry sources support
`tailor bases download <slot>`, and sourceless slots are populated from CI feeds.
Native RPM inputs are isolated in `bin/RPMS/<distro>/<arch>` and
`artifacts/rpm-overrides/<distro>/<arch>`.
