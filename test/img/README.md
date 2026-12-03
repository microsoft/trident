# Tailor test images

Replacement definitions for `tests/images`, without changing the existing
builder or pipelines. Run from this directory with the existing `tailor` binary:

```console
tailor validate
tailor matrix
tailor build testimage -s arch=amd64,runtime=native,verity=none
tailor build installer -s arch=amd64,variant=stream
tailor build vm -s arch=amd64,scenario=usr-verity
```

| Image | Legacy definitions | Axes / outputs |
|---|---|---|
| `functest` | `trident-functest` | QCOW2 |
| `testimage` | regular/container test images, including root verity | arch, runtime, verity / COSI |
| `usrverity` | native/container usr-verity test images | runtime / signed COSI |
| `installer` | native, split, direct-streaming and container installers | arch, variant / ISO |
| `azl-installer` | attended Azure Linux installer | ISO, embeds the native regular COSI |
| `stream` | Azure Linux direct-streaming test images | arch / baremetal-image |
| `convert` | Ubuntu 22.04/24.04 and GB200 24.04 direct-streaming images | arch, source / baremetal-image |
| `vm` | every VM base and update recipe, including Azure and ACL-agent | arch, scenario, stage / QCOW2, fixed VHD or COSI |
| `acl` | native ACL and MSHV base/update images | kernel / QCOW2 and COSI |
| `mos` | native and containerhost MOS recipes | runtime / ISO |

Selectors omit unsupported combinations. `stage=base` builds a bootable VM disk;
`stage=update` builds its COSI. Artifact names are Tailor cell slugs, not legacy
filenames. `tailor matrix` is the authoritative list.

## Inputs

The catalogue uses the same local `artifacts/*.vhdx` bases as the old builder;
download them with `tests/images/testimages.py download-image` from the repo root.
Ubuntu/GB200 inputs remain externally supplied. ACL requires its native ACL-T
template and the existing `acl-imagecustomizer:local` toolchain, not a generic
Azure Linux base. See `tests/images/acl/README.md`.

Native images consume `bin/RPMS`. VM images also consume
`artifacts/rpm-overrides`; MSHV uses that directory for efitreeloader.
Prepare `artifacts/id_rsa.pub` for VM/ACL images (the existing
`make artifacts/id_rsa` target creates a keypair). Installer streaming and native
MOS need `bin/rcp-agent`; the attended installer needs `bin/liveinstaller`.
Generate these with the existing Make targets.

Scripts and files are reused in place from `tests/images`, `packaging` and
`tools`. The repo is mounted read-only; generated artifacts stay in this
workspace. The shared package list deliberately unifies diagnostic, filesystem,
network and SSH tools instead of reproducing package drift. Boot chains,
partition topology, SELinux modes, commit/install services and ACL-agent
base/update activation remain distinct. GRUB-verity VM disk bounds use the
Azure recipe's 15G base / 7G update limits; the other recipe left them implicit.

`usrverity` retains the test-CA signing flow. Its generated
`<slug>.ca_cert.pem` must be enrolled when testing Secure Boot.
No downloads, package installation or container execution occur during
`tailor validate`, `matrix` or `render`.
