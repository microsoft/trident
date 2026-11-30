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
