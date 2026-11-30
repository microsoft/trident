# Tailor test images

Each image family has one image.yaml containing its inputs, axes, base config
and conditional fragments. The legacy Make/Python definitions remain available
until their consumers are explicitly migrated.

## Layout

```text
tailor.yaml                     Job-local Image Customizer toolchain manifest
common/scripts.yaml             Named shared Bash bodies, selected with $include
common/files/                   Shared image-owned configuration/runtime assets
trident-vm-testimage/image.yaml  VM inputs, matrix and in-file variant deltas
trident-vm-testimage/.gitignore  Generated SSH inputs
```

The VM model remains named vm, with arch=amd64, scenario=base/update and
distro=azl3/azl4. Base produces QCOW2; update produces two distinct COSI clones.
AZL3 consumes the existing QEMU guest base; AZL4 consumes minimal-os:4.
The pipeline preserves legacy artifact names and the existing SSH-key producer.

## Sharing

In-file fragments apply in declaration order after the base. They use normal
Tailor match/merge rules; $set replaces inherited values/lists explicitly.
The tooling prerequisite supports selecting a node, for example:

```yaml
config:
  scripts:
    postCustomization:
      - interpreter: /bin/bash
        content:
          $include: ../common/scripts.yaml#/audit-directory
```

Includes are literal and image-directory-relative. Shared file sources use
../common/files. Library bodies preserve shell expressions through shellDollar;
lint the rendered Bash, not its interpolation template. image.yaml, the containing
library and common assets are declared dependencies for incremental invalidation.
Generated public keys remain model-local inputs, not committed common assets.

Image jobs reset canonical tailor.yaml from Git, select an existing dev container
only when requested, and archive the effective manifest in logs/tailor.yaml.
No alternate manifest is used. Future producers extend the existing library and
place new assets directly in common instead of moving them between image models.


## Host test-image model

trident-testimage/image.yaml contains the AMD64/base/AZL4 host recipe and COSI
output. It reuses the existing audit-directory and AZL4 script-library entries,
common assets, staged AZL4 base and RPMs. Its source dependencies include the
model, containing library and common files.

The native host job publishes two clones under the existing
trident-azl4-testimage artifact name. It does not stage VM SSH keys: the installer
and Host Configuration create the test user. Production remains separate from
test selection/adoption; adding this model does not change consumer defaults.


## Installer and MOS models

trident-installer/image.yaml declares runtime=host/container and distro=azl3/azl4.
trident-mos/image.yaml declares distro=azl3/azl4. All six AMD64/base cells produce
ISOs; packages, services, storage and script differences stay in those manifests.
Script bodies extend common/scripts.yaml; live console/config assets live in
common/files. Distinct root profiles and services keep role-specific names.

Generated MOS policy, systemd, PCR and RCP inputs remain in ignored staging paths,
not source copies. Model/library/common files are declared cache dependencies.
AZL3 keeps its containerd policy module; AZL4 keeps explicit Ethernet DHCP.
Producer artifacts remain separate from installer selection and adoption.

The adoption layer removes only the legacy standard host/container installer
producers and supplies their stage/artifact names to the native templates.
Existing AZL3 consumers therefore retain their contracts. AZL4 host tests opt
into the native AZL4 installer through `useDistroInstaller`; the shared test
templates keep their prior installer choice by default. MOS artifacts are
exposed without the comparison prefix for download/local netlaunch use.
Split/direct-streaming installers, ARM64 images and azl-installer remain on
their existing build paths.


## Root-verity producer

trident-verity-testimage/image.yaml starts the root/usr family at its final path.
Current cells are AMD64/base, runtime=host/container, verity=root, distro=azl3/azl4.
The pipeline builds two COSI clones per cell under unprefixed artifacts.
AZL3 root host/container consumers use native producers under existing stage
and filename contracts. AZL4 root host/container scenarios use distro-matched
COSIs and installers while retaining the root profile's storage and permissive
SELinux behavior. /usr-verity activation still follows its signing-preserving producer.

Image-owned overlay assets use common/files and shell bodies extend the existing
common/scripts.yaml. The verity etc-mount script remains distinct from the VM
machine-ID-aware version. /usr-verity and its UKI signing/output contract will
extend this same manifest in a separate producer/adoption step.
AZL3 retains dracut-overlayfs; AZL4's dracut package owns its overlayfs and
systemd-veritysetup modules, with no separate overlayfs subpackage.
AZL4 verity images use native Image Customizer SELinux configuration:
root-verity is permissive and /usr-verity is enforcing, matching their
existing runtime Host Configurations. IC labels all composed writable
filesystems before verity hashing; no label/strip scripts are needed.

The AZL4 container installer uses Docker's legacy VFS store on its temporary
live filesystem, where the overlay snapshotter cannot create OCI whiteouts.
Installed container test images retain their normal Docker storage defaults;
SELinux mode/policy and all AZL3 recipes are unchanged.

AZL4 verity roots are labeled while still writable, before their hash trees are
created, so the existing permissive Host Configuration can use correctly
labeled executables. The shared Ethernet DHCP rule excludes bridge/veth links
owned by Docker; physical NIC names remain unrestricted.

The AZL4 GRUB root-verity model uses a separate /boot filesystem, so its BLS
kernel/initrd paths are normalized to that filesystem's root. The runtime
SELinux module permits replacing Fedora's machineid_t file only on AZL4;
the refpolicy branch's permissions remain unchanged.

AZL4 root-verity images include an early dracut hook for Trident's rd.overlayfs
tuples. It mounts the selected overlay partition and exposes the updated /etc
before switch-root, so PID1 reads the installed filesystem identifiers.
The stock AZL4 live-root overlay module uses a different argument and is unchanged.

Both AZL4 root cells install the hostname command used by existing VM fixtures.
The Fedora policy branch permits reading and updating native bootloader_etc_t
GRUB defaults without changing the AZL3 policy branch.
GRUB overlay updates preserve the existing config label during copy-up.
The native verity generator is accessible to dracut's executable/bundling checks.
The native FSTab generator has equivalent bundling access. Trident's injected
verity hook uses shell parameter expansion instead of requiring basename.
Native generator metadata permissions match the existing generic generator role
so dracut can preserve target labels before installing the sysroot-check alias.

The separate trident-usrverity-testimage model builds signed AZL3/AZL4 host and
container COSIs with the existing local-test-ca signer. Comparison producers
publish native two-clone outputs and ca_cert.pem under tailor-prefixed artifacts.
Legacy /usr consumers and unsigned root producers remain unchanged.
The AZL4 container /usr partition is 1200M, measured against its package
transaction; the other cells retain 1G. Leaf certificate common names are
bounded without changing complete per-cell key paths or native signing flow.
AZL4 /usr recipes retain shim and replace its GRUB target with systemd-boot,
using the shared native setup helper. They export and sign that EFI manager
alongside UKIs; AZL3 recipes retain their existing UKI-only artifact contract.

Validated native /usr producers now publish under the existing stage/artifact
names for current AZL3 consumers. Image definitions and VM scenarios are unchanged;
new AZL4 UKI lifecycle activation remains a separate gate.

The signed AZL4 /usr host/container VM scenarios consume matched COSIs, public
CAs and AZL4 installers. They retain the legacy enforcing Host Configuration
and default-enabled Secure Boot; unsupported AZL4 UKI profiles and bare metal
remain rejected.
Native IC labeling includes the separate /usr filesystem before hashing,
so immutable executables retain native SELinux transition labels.
Ordinary and VM images retain their disabled SELinux mode without stripping
xattrs; AZL4 installation uses distro-matched installers.
The AZL4 host installer and /usr target explicitly install efivar, which Trident
uses to select systemd-boot entries during installation and subsequent updates.
