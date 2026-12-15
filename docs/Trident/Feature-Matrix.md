---
sidebar_position: 5
---

# Feature Matrix

Legend:

- ✅: Fully supported.
- ☑️: In preview or partially supported.
- 🔜: Planned feature. Not implemented yet.
- ⚠️: Refer to relevant notes for details.
- ❌: Not supported.
- ➖: Not applicable.

## Servicing Features

[A/B updates](../Explanation/AB-Update.md) stage a new OS on the inactive
volume and require a reboot. [Runtime updates](../Explanation/Runtime-Updates.md)
apply supported configuration changes without a reboot. VM-Init records an
existing image's layout for future servicing; it does not create block devices
or stream an OS image.

| Category        | Feature                                 | Install | VM-Init | A/B Update | Runtime Update | Stream Disk |
| --------------- | --------------------------------------- | ------- | ------- | ---------- | -------------- | ----------- |
| 🚀 Runtime       | Native binary                           | ✅       | ✅       | ✅          | ✅              | ✅           |
| 🚀 Runtime       | Containerized                           | ✅       | ❌       | ✅          | ✅              | ✅           |
| 🚀 Runtime       | gRPC API                                | ☑️[6]    | ❌       | ✅          | ✅              | ✅           |
| ⚙️ Bootloader    | UEFI [1]                                | ✅       | ✅       | ✅          | ➖              | ✅           |
| ⚙️ Bootloader    | GPT partitioning                        | ✅       | ✅       | ✅          | ➖              | ✅           |
| ⚙️ Bootloader    | Grub2                                   | ✅       | ✅       | ✅          | ➖              | ✅           |
| ⚙️ Bootloader    | Systemd-boot                            | ✅       | ✅       | ✅          | ➖              | ✅           |
| ⚙️ Bootloader    | Slot-owned MSHV boot chain               | ⚠️[9]    | ⚠️[9]    | ⚠️[9]       | ➖              | ➖           |
| 🔄 Lifecycle     | Onboard system for updates              | ✅       | ✅       | ✅          | ➖              | ❌           |
| 🔄 Lifecycle     | Separate stage and finalize             | ✅       | ➖       | ✅          | ✅              | ➖           |
| 🔄 Lifecycle     | Health checks                           | ✅       | ➖       | ✅          | ✅              | ➖           |
| 🔄 Lifecycle     | Automatic rollback on health failure    | ➖       | ➖       | ✅          | ✅              | ❌           |
| 🔄 Lifecycle     | Rollback (grub)                         | ➖       | ✅       | ✅          | ➖              | ❌           |
| 🔄 Lifecycle     | Rollback (systemd-boot/UKI)              | ➖       | ✅       | ✅          | ➖              | ❌           |
| 🔄 Lifecycle     | Rollback (runtime)                      | ➖       | ➖       | ➖          | ✅              | ❌           |
| 🔏 Integrity     | Secure Boot                             | ✅       | ✅       | ✅          | ➖              | ✅           |
| 🔏 Integrity     | UKI                                     | ✅       | ✅       | ✅          | ➖              | ✅           |
| 🔏 Integrity     | Root-verity (grub)                       | ⚠️[2]    | ⚠️[2]    | ⚠️[2]       | ➖              | ✅           |
| 🔏 Integrity     | Root-verity (UKI)                        | ☑️       | ☑️       | ☑️          | ➖              | ✅           |
| 🔏 Integrity     | Usr-verity (UKI)                         | ✅       | ✅       | ✅          | ➖              | ✅           |
| 💽 Storage       | Block device creation                   | ✅       | ➖       | ❌          | ❌              | ✅           |
| 💽 Storage       | Installation-time disk selection        | ✅[10]   | ➖       | ❌          | ❌              | ➖           |
| 💽 Storage       | Image streaming (local)                 | ✅       | ➖       | ✅          | ❌              | ✅           |
| 💽 Storage       | Image streaming (HTTPS)                 | ✅       | ➖       | ✅          | ❌              | ✅           |
| 💽 Storage       | Image streaming (OCI registry)          | ✅       | ➖       | ✅          | ❌              | ✅           |
| 💽 Storage       | Multiboot                               | ☑️       | ❌       | ✅[3]       | ➖              | ❌           |
| 💽 Storage       | Partition adoption                      | ☑️       | ❌       | ✅[3]       | ❌              | ❌           |
| 💽 Storage       | Software RAID                           | ✅       | ❌       | ✅[3]       | ➖              | ❌           |
| 💽 Storage       | ESP redundancy                          | ✅       | ❌       | ✅[3]       | ➖              | ❌           |
| 💽 Storage       | Encryption with Secure Boot PCR sealing | ⚠️[4]    | ❌       | ✅[3][4]    | ➖              | ❌           |
| 💽 Storage       | Encryption with OS PCR sealing          | 🔜[4]    | ❌       | ✅[3][4]    | ➖              | ❌           |
| 📝 OS Config     | Network configuration                   | ✅       | ❌       | ✅          | ✅[7]           | ❌           |
| 📝 OS Config     | Hostname configuration                  | ✅[5]    | ❌       | ✅[5]       | ❌              | ❌           |
| 📝 OS Config     | User configuration                      | ✅[5]    | ❌       | ✅[5]       | ❌              | ❌           |
| 📝 OS Config     | SSH configuration                       | ✅[5]    | ❌       | ✅[5]       | ❌              | ❌           |
| 📝 OS Config     | Initrd regeneration (grub)              | ✅       | ❌       | ✅          | ❌              | ❌           |
| 📝 OS Config     | Initrd regeneration (UKI)               | ❌       | ❌       | ❌          | ❌              | ❌           |
| 📦 Extensions    | Sysexts and confexts                     | ✅[8]    | ❌       | ✅[8]       | ✅[8]           | ❌           |
| 🛡️ Security      | SELinux Configuration                   | ✅[8]    | ❌       | ✅[8]       | ❌              | ❌           |
| 🪛 Customization | User provided-scripts                   | ✅       | ❌       | ✅          | ✅              | 🔜           |
| 🛠️ Development   | Static Host Configuration validation    | ✅[11]   | ➖       | ✅[11]      | ✅[11]          | ❌           |
| 🛠️ Development   | Debugging log                           | ✅       | ✅       | ✅          | ✅              | ✅           |

For more information, see:

- [Install](../Explanation/Install.md)
- [VM Initialization](../Explanation/Offline-Initialize.md)
- [A/B Update](../Explanation/AB-Update.md)
- [Runtime Updates](../Explanation/Runtime-Updates.md)
- [Two-Step Installation and Update](../How-To-Guides/Two-Step-Installation-and-Update.md)
- [Health Checks](../Explanation/Health-Checks.md)
- [Manual Rollback](../Explanation/Manual-Rollback.md)
- [Disk Streaming](../Explanation/Disk-Streaming.md)

_Notes:_

- [1] Trident exclusively supports UEFI booting. BIOS booting is not supported.
- [2] Root-verity with grub does not support SELinux enforcing mode. See
  [Root-Verity](../Explanation/Root-Verity.md).
- [3] A system installed with these features can be updated, but the features
  themselves cannot be activated during an A/B update. Runtime updates do not
  reconfigure the disk layout, boot chain, or encryption.
- [4] Grub images support PCR 7 sealing. UKI clean installs initially use a PCR 0
  bootstrap policy, not the requested PCR 4/7/11 policy; UKI A/B updates generate
  the policy for the selected PCRs. Selecting PCR 7 for UKI requires Secure Boot
  enabled and Trident running outside a container. See the
  [Encryption API](../Reference/Host-Configuration/API-Reference/Encryption.md).
- [5] This feature cannot be used in conjunction with root-verity.
- [6] Install, stage, and finalize RPCs are available in `v1preview` when
  Trident is built with `grpc-preview`.
- [7] Runtime network configuration updates are not compatible with root-verity.
- [8] Sysexts and confexts cannot be combined with SELinux enforcing mode;
  disabled mode is recommended. These entries cover Host Configuration
  extensions, not COSI-bundled extension deployment.
- [9] File-based MSHV servicing requires x86-64 ACL UKI images with compatible
  efitreeloader boot files and COSI bootloader metadata. TPM/PCR-bound encryption
  and transitions between ordinary and MSHV boot layouts are unsupported.
  A/B updates require OverlayFS indexing disabled. VM-Init seeds a missing
  slot boot directory, without MSHV-specific completeness validation. See
  [MSHV](../Explanation/MSHV.md).
- [10] Host Configuration disk selectors support `smallest-fit` and
  `tiered-smallest-fit` during installation. Partition adoption requires an
  explicit device. See the
  [Disk API](../Reference/Host-Configuration/API-Reference/Disk.md).
- [11] `trident validate` checks Host Configuration syntax and static constraints.
  It does not validate target hardware or whether a configuration change can
  be applied to an existing installation. Validation is also available through
  the preview gRPC API.

## Out-of-Band Features

These are features that exist outside of the normal servicing flows in Trident.

| Category        | Feature            | Status | Notes |
| --------------- | ------------------ | ------ | ----- |
| 💽 Storage       | RAID Rebuild       | ✅      | Rebuild a software RAID array after a physical drive replacement. |
| 🛠️ Development   | Diagnostics bundle | ✅      | Collect logs, configuration, and system diagnostics with [`trident diagnose`](../How-To-Guides/Generate-Diagnostics-Bundle.md). |
| 🚀 Runtime       | ISO installer      | ✅      | Run an unattended install from ISO, with console progress and recovery. See [Installer](../Reference/Installer.md). |
