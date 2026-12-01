# Tailor test images

The MOS producer builds AMD64 host/containerhost ISOs for AZL3 and AZL4.
Native comparison artifacts use tailor-prefixed aliases; existing consumers
remain unchanged until the adoption layer.

The host role stages canonical Trident policy, systemd and PCR sources plus
the RCP agent into ignored inputs. The containerhost role instead installs
the existing container-download service and does not compile host-only policy
or link an absent RCP configuration. IC owns SELinux configuration/labeling;
there are no manual label or xattr-stripping hooks.
AZL4 containerhost uses the live-only VFS Docker configuration through
additionalFiles, not a file-writing script or installed-target storage change.

Shared assets and script bodies live at their final common paths. Later image
families extend this workspace without relocating the MOS definitions.

The standard installer producer adds AMD64 host/container ISOs for both distros.
Host jobs stage the matching Trident RPMs; container jobs do not. Existing
installer consumers remain unchanged until adoption. The AZL4 host includes
efivar, and the AZL4 live container reuses the declarative VFS configuration.
Native IC retains the existing SELinux contracts and the AZL3 containerd policy
module; no manual labeling or xattr-stripping hooks are introduced.

The split producer extends the same installer manifest with host-only AZL3/AZL4
cells. Its service preserves separate stage and finalize invocations and the
legacy AZL3 package/config contract. Matrix selectors exclude split-container
combinations. Existing standard and MOS configs are unchanged; adoption follows
after all ten native ISO variants are available.
Split ISOs also retain the shared comment-only override placeholder required by
the common live setup hook. This keeps the unit loadable without replacing
its stage/finalize ExecStart commands.
