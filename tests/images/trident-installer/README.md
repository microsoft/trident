# Trident Installer ISO Test Image

This image is used by the Trident test pipelines. It contains a copy of Trident that launches at
startup and reads a configuration that can be patched into the ISO.

Cloud qualification can opt into `--installer-loop-diagnostics`. It enables
an isolated 8 MiB VFAT loop-mount probe in the installer unit and bounded
device, service and SELinux audit reporting. The shell probe's security context
is recorded separately from Trident's actual mount diagnostics; passing the
probe does not prove Trident-domain access. Default installation is unchanged.
Probe failures are reported without stopping Trident's actual invocation,
but still prevent a successful diagnostic qualification.