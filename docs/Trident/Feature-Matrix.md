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

Operating-system support is subject to the feature-specific limitations below.

| Category        | Feature                                 | Install | VM-Init | Update | Stream Disk |
| --------------- | --------------------------------------- | ------- | ------- | ------ | ----------- |
| OS              | Azure Linux 3.0                         | ✅       | ✅       | ✅      | ✅           |
| OS              | Azure Linux 4.0 [6]                     | ☑️       | ☑️       | ☑️      | ☑️           |
| 🚀 Runtime       | Native binary                           | ✅       | ✅       | ✅      | ✅           |
| 🚀 Runtime       | Containerized                           | ✅       | ❌       | ✅      | ✅           |
| 🚀 Runtime       | gRPC API                                | 🔜       | ❌       | ✅      | ✅           |
| ⚙️ Bootloader    | UEFI [1]                                | ✅       | ✅       | ✅      | ✅           |
| ⚙️ Bootloader    | GPT partitioning                        | ✅       | ✅       | ✅      | ✅           |
| ⚙️ Bootloader    | Grub2                                   | ✅       | ✅       | ✅      | ✅           |
| ⚙️ Bootloader    | Systemd-boot                            | ☑️       | ☑️       | ☑️      | ✅           |
| 🔄 Lifecycle     | Onboard system for updates              | ✅       | ✅       | ✅      | ❌           |
| 🔄 Lifecycle     | Rollback (grub)                         | ➖       | ✅       | ✅      | ❌           |
| 🔄 Lifecycle     | Rollback (systemd-boot/UKI)             | ➖       | ☑️       | ☑️      | ❌           |
| 🔏 Integrity     | Secure Boot                             | ✅       | ✅       | ✅      | ✅           |
| 🔏 Integrity     | UKI                                     | ☑️       | ☑️       | ☑️      | ✅           |
| 🔏 Integrity     | Root-verity (grub)                      | ⚠️[2]    | ⚠️[2]    | ⚠️[2]   | ✅           |
| 🔏 Integrity     | Root-verity (UKI)                       | ☑️       | ☑️       | ☑️      | ✅           |
| 🔏 Integrity     | User-verity (UKI)                       | ☑️       | ☑️       | ☑️      | ✅           |
| 💽 Storage       | Block device creation                   | ✅       | 🔜       | ❌      | ✅           |
| 💽 Storage       | Image streaming (local)                 | ✅       | 🔜       | ✅      | ✅           |
| 💽 Storage       | Image streaming (HTTPS)                 | ✅       | 🔜       | ✅      | ✅           |
| 💽 Storage       | Image streaming (OCI registry)          | ✅       | 🔜       | ✅      | ✅           |
| 💽 Storage       | Multiboot                               | ☑️       | ❌       | ✅[3]   | ❌           |
| 💽 Storage       | Partition adoption                      | ☑️       | ❌       | ✅[3]   | ❌           |
| 💽 Storage       | Software RAID                           | ✅       | ❌       | ✅[3]   | ❌           |
| 💽 Storage       | ESP redundancy                          | ✅       | ❌       | ✅[3]   | ❌           |
| 💽 Storage       | Encryption with Secure Boot PCR sealing | ✅       | 🔜       | ✅[3]   | ❌           |
| 💽 Storage       | Encryption with OS PCR sealing          | 🔜[4]    | 🔜       | ✅[3]   | ❌           |
| 📝 OS Config     | Network configuration                   | ✅       | ❌       | ✅      | ❌           |
| 📝 OS Config     | Hostname configuration                  | ✅[5]    | ❌       | ✅[5]   | ❌           |
| 📝 OS Config     | User configuration                      | ✅[5]    | ❌       | ✅[5]   | ❌           |
| 📝 OS Config     | SSH configuration                       | ✅[5]    | ❌       | ✅[5]   | ❌           |
| 📝 OS Config     | Initrd regeneration (grub)              | ✅       | ❌       | ✅      | ❌           |
| 📝 OS Config     | Initrd regeneration (UKI)               | ❌       | ❌       | ❌      | ❌           |
| 📦 Extensions    | Sysexts and confexts                    | ✅       | ❌       | ✅      | ❌           |
| 🛡️ Security      | SELinux Configuration                   | ✅       | ❌       | ✅      | ❌           |
| 🪛 Customization | User provided-scripts                   | ✅       | ❌       | ✅      | 🔜           |
| 🛠️ Development   | Offline validation                      | ✅       | 🔜       | 🔜      | ❌           |
| 🛠️ Development   | Debugging log                           | ✅       | ✅       | ✅      | ✅           |

For more information, see:

- [Install](../Explanation/Install.md)
- [VM Initialization](../Explanation/Offline-Initialize.md)
- [Update](../Explanation/Update.md)
- [Disk Streaming](../Explanation/Disk-Streaming.md)

_Notes:_

- [1] Trident exclusively supports UEFI booting. BIOS booting is not supported.
- [2] Root-verity is supported with grub, but support for this feature
  will be deprecated soon.
- [3] A system installed with these features can be updated, but the features
  themselves cannot be activated during an update.
- [4] Currently, different sets of PCRs are valid, depending on the type of the
  target OS image. Please reference the [PCRs API](../Reference/Host-Configuration/API-Reference/Encryption.md) for details.
- [5] This feature cannot be used in conjunction with root-verity.
- [6] Azure Linux 4.0 support is in preview. During GRUB servicing with
  Boot Loader Specification (BLS) entries, Trident requires exactly one
  non-recovery entry with usable kernel options. Trident synchronizes only
  selected kernel arguments from BLS entries into `/etc/default/grub`.
  Other arguments specified only in BLS entries may be overwritten during
  GRUB regeneration. Configure these additional arguments in
  `GRUB_CMDLINE_LINUX` or `GRUB_CMDLINE_LINUX_DEFAULT` in `/etc/default/grub`
  if they must persist through servicing.

## Out-of-Band Features

These are features that exist outside of the normal servicing flows in Trident.

| Category  | Feature      | Status | Notes                                                             |
| --------- | ------------ | ------ | ----------------------------------------------------------------- |
| 💽 Storage | RAID Rebuild | ✅      | Rebuild a software RAID array after a physical drive replacement. |
