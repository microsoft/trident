# Tailor test images

This workspace owns all test-image customization, conversion and signing.
Twelve typed family manifests define 76 supported cells across Azure Linux 3 and 4.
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
- `trident-testimage`: ordinary host/container COSIs and ARM64 host COSIs.
- `trident-verity-testimage`: host/container root-verity COSIs.
- `trident-usrverity-testimage`: signed host/container UKI COSIs and test CA.
- `vm`: GRUB, GRUB-verity, root-/usr-verity UKI, ordinary ACL-agent and Azure
  base/update roles. Azure bases are fixed VHDs; other bases are QCOW2.
- `acl`: existing AZL3 standard/MSHV base and update roles using genuine ACL-T
  inputs and the specialized `acl-imagecustomizer` toolchain.
- `trident-functest`: functional-test QCOW2 images.
- `azl-installer`: existing AZL3 standalone attended/unattended installer.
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

Pipeline producers retain the four purpose groups, public artifact aliases,
distinct update outputs and distro selection. Native ARM jobs run on ARM
agents; they do not depend on host emulation.

## Local builds

See [compatibility commands](../builder/README.md) for public Make targets,
base acquisition, distro/architecture-isolated RPM staging, keys and clones.
Direct SDK invocations require the staged inputs referenced by the recipes.
Host MOS and streaming installers additionally stage the native RCP agent;
MOS stages canonical policy, systemd and PCR sources into its workspace.

Functional suites must run inside a VM, never directly on the build host.
Rendering and successful image construction do not establish a VM test pass.
