# Tailor test images

Independent Tailor definitions alongside the legacy image builder. Existing
recipes, build consumers and pipelines are unchanged; switchover and removal of
`tests/images` are follow-up work. Run here with the existing `tailor` binary:

```console
tailor validate
tailor matrix
tailor build testimage -s arch=amd64,runtime=native,verity=none,distro=azl4
tailor build stream-installer -s arch=amd64,distro=azl4
tailor build vm -s arch=amd64,scenario=usr-verity,distro=azl4
```

| Directory | Images | Consuming tests |
|---|---|---|
| `e2e/` | `installer`, `testimage`, `usrverity` | Installation E2E, host and container |
| `servicing/` | `acl`, `vm` | Native ACL/MSHV, VM servicing, rollback and ACL-agent |
| `stream/` | `stream`, `convert`, `stream-installer` | Azure Linux, Ubuntu and GB200 direct streaming |
| `functest/` | `functest` | Functional tests |
| `azl-installer/` | `azl-installer` | Attended/unattended Azure Linux installer tests |
| `mos/`, `mos-container/` | `mos`, `mos-container` | Standalone netlaunch MOS recipes |

Image names and cell slugs do not depend on these directories. The `bm-*`
base-image catalogue entries stay shared: E2E, functional and streaming images
all consume them. Suite ownership follows the corresponding `testing_e2e`,
`testing_servicing`, `testing_acl` and `azl_installer` pipeline stages and
`.pipelines/templates/direct-streaming-test.yml`.

Selectors omit unsupported combinations. `stage=base` builds a bootable VM disk;
`stage=update` builds its COSI. Artifact names are Tailor cell slugs, not legacy
filenames. `tailor matrix` is the authoritative list.

## Inputs

Stage the base-image files named in `tailor.yaml` under the repo's `artifacts/`
directory. They are externally supplied inputs, including Ubuntu/GB200 images.
ACL requires its native ACL-T template and the existing
`acl-imagecustomizer:local` toolchain, not a generic Azure Linux base.

Native images consume `bin/RPMS`. VM images other than AZL4 plain-GRUB cells also consume
`artifacts/rpm-overrides`; MSHV uses that directory for efitreeloader.
Provide public keys at `servicing/vm/files/ssh/id_rsa.pub` and
`servicing/acl/files/ssh/id_rsa.pub` for the selected images (create their parent
directories when staging keys). These generated inputs
are ignored by Git. Azure VM images do not require a key.
Installer streaming and native MOS need `bin/rcp-agent` built for the selected
architecture; the attended installer needs `bin/liveinstaller`.
Generate these with the existing Make targets.

Image payloads live under `files/`, grouped by subsystem: `systemd/`, `network/`,
`ssh/`, `selinux/`, `iso/`, and other purpose-specific directories. Build hooks
live separately in `scripts/`. Shared assets use the same structure under the
nearest common suite's `shared/`, or the workspace's `shared/` for cross-suite
use. Duplicate content is stored once; unused legacy files are not carried
forward. No definition or image asset depends on `tests/images`. Production
packaging and Go service sources remain canonical in `packaging/` and `tools/`.

The repo is mounted read-only; generated artifacts stay in this workspace.
The shared package list deliberately unifies diagnostic, filesystem,
network and SSH tools instead of reproducing package drift. Boot chains,
partition topology, SELinux modes, commit/install services and ACL-agent
base/update activation remain distinct. GRUB-verity VM disk bounds use the
Azure recipe's 15G base / 7G update limits; the other recipe left them implicit.

`usrverity` retains the test-CA signing flow. Its generated
`<slug>.ca_cert.pem` must be enrolled when testing Secure Boot.
No downloads, package installation or container execution occur during
`tailor validate`, `matrix` or `render`.

## Verification scope

Configuration/asset comparisons and Tailor dry-runs have passed, including
legacy hook ordering. They do not prove image-level equivalence: shared
package/service additions and GRUB-verity disk bounds deliberately differ.
Actual image builds and boot/suite testing remain unverified.

## Azure Linux 4

The `distro` axis selects `azl3` or `azl4` for native installer, MOS, test,
functional, VM and streaming families. The matrix contains 77 outputs:
the original 44 plus the same 33 AZL4 cells as Trident PR 1029.
ACL/MSHV, the attended installer and external conversions remain unchanged.
The AZL4 ARM64 GRUB-verity base disk is not enabled, matching PR 1029.

Stage native minimal-OS bases as `artifacts/azl4_minimal_os.vhdx` and
`artifacts/azl4_minimal_os_arm64.vhdx`. ARM64 builds require native ARM agents
and architecture-matched RPM/RCP inputs, not host emulation.

Existing AZL3 config bodies remain unchanged. Adding `distro` changes the
affected cell slugs; the attended installer's payload is explicitly pinned
to AZL3. There is no pipeline or public-artifact-name switchover.

AZL4 composite fragments apply after the existing runtime/scenario/stage
fragments. They own the package, boot, networking and geometry differences;
shared deltas live in `shared/azl4`, hooks in `shared/scripts`, and assets
in `shared/files`. Shell hooks remain external files. No Tailor engine
change or typed-value extension is required.

Strict validation and build dry-runs cover all 77 cells. The 33 AZL4 cells
match PR 1029 after normalizing asset paths and package/service ordering,
including hook bodies/order, base inputs, RPM sources and signing backend.
Image builds and VM tests have not been run. Functional tests must run in a VM.
