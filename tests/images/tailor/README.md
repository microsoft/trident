# Tailor test images

The MOS producer builds AMD64 host/containerhost ISOs for AZL3 and AZL4.
Native MOS, standard and split ISOs now publish under their existing artifact
aliases. Standard/split producers also retain the existing test stage names.

The host role stages canonical Trident policy, systemd and PCR sources plus
the RCP agent into ignored inputs. The containerhost role instead installs
the existing container-download service and does not compile host-only policy
or link an absent RCP configuration. IC owns SELinux configuration/labeling;
there are no manual label or xattr-stripping hooks.
AZL4 containerhost uses the live-only VFS Docker configuration through
additionalFiles, not a file-writing script or installed-target storage change.

Host MOS cells pass `"3"` or `"4"` from the typed distro axis to the shared
policy-compilation hook. The hook requires that argument and supplies the
canonical policy's explicit `trident_azl_major` m4 definition without replacing
native Makefile flags. It forces recompilation and stops before loading a
module if compilation fails. Containerhost cells receive neither these
arguments nor host-policy compilation. See the
[direct-build contract](../../../docs/Explanation/SELinux-Configuration.md#building-the-trident-policy).

Shared assets and script bodies live at their final common paths. Later image
families extend this workspace without relocating the MOS definitions.

The standard installer producer adds AMD64 host/container ISOs for both distros.
Host jobs stage the matching Trident RPMs; container jobs do not. Existing
installer consumers now use these native producers. The AZL4 host includes
efivar, and the AZL4 live container reuses the declarative VFS configuration.
Native IC retains the existing SELinux contracts and the AZL3 containerd policy
module; no manual labeling or xattr-stripping hooks are introduced.

The split producer extends the same installer manifest with host-only AZL3/AZL4
cells. Its service preserves separate stage and finalize invocations and the
legacy AZL3 package/config contract. Matrix selectors exclude split-container
combinations. All ten native ISO variants are available under stable aliases. No new AZL4
target-image scenarios are activated by this adoption layer.
Split ISOs also retain the shared comment-only override placeholder required by
the common live setup hook. This keeps the unit loadable without replacing
its stage/finalize ExecStart commands.

The `vm` family builds AMD64 AZL3/AZL4 GRUB base QCOW2 images and update
COSIs. Base images retain one output; update images retain two clones.
Its producer stages shared test SSH keys only for VM jobs. Native Image
Customizer service enablement owns the shipped first-boot key unit.

The `trident-testimage` family builds the AMD64 AZL4 GRUB host COSI as two
clones under the existing `trident-azl4-testimage` artifact contract. Host
configuration supplies the test users; the producer does not stage VM keys.

The ordinary AZL4 host fixture uses enforcing SELinux and predictable NIC
names to support the unchanged canonical base/split Host Configurations.
Like the ordinary AZL3 producer, it uses native OpenSSH key generation and
default labeled key paths; VM-specific persistent-key helpers are unchanged.

## Root-verity producer

`trident-verity-testimage/image.yaml` declares AMD64 host/container root-verity
COSI cells for AZL3/AZL4. Two clones publish under comparison-prefixed artifacts;
legacy consumers retain their existing producer until the adoption layer.
The typed recipe preserves the frozen configs/scripts except for the redundant
manual host-service enablement: native Image Customizer owns those unit links.

Root-owned overlay assets remain distinct from the VM machine-ID-aware script.
AZL3 retains its existing disabled image profile and dracut-overlayfs package;
AZL4 uses native permissive labeling, its stock dracut modules and the validated
early `/etc` overlay/BLS contract. No custom labeling or stripping hook is added.
The signed `/usr` family has a separate producer and manifest.

Root adoption switches canonical host/container aliases to the native producer.
Legacy and Storm retain distro-qualified executions; root4 keeps its previous
boot-policy exception without disabling Secure Boot for native base/split.
The replayed generator hook/runtime files match the previously validated source;
current native root install/lifecycle proof remains part of the aggregate gate.

## Signed /usr producer

The separate typed `trident-usrverity-testimage` manifest builds AMD64
host/container AZL3/AZL4 UKI/COSI cells. Comparison artifacts retain two clones
and their signing CA certificate; consumers remain unchanged in this layer.
Native service links replace the redundant host4 manual-enable call.
The shared signer retains per-cell key paths while bounding the informational
OpenSSL leaf CN to its supported length.

Signed /usr outputs now use the existing canonical artifacts and CA filename
for unchanged AZL3 consumers. The four typed recipes/signing contracts remain
unchanged; additional AZL4 UKI lifecycle eligibility stays separately gated.
