---
sidebar_position: 7
---

# Servicing Tests

For base acquisition, isolated RPM inputs, SSH/RCP assets and native filenames,
see [Tailor image builds](https://github.com/microsoft/trident/blob/main/tests/images/tailor/README.md#building-images-directly).
Build the CLI first with `make bin/tailor`.

Servicing tests validate multi-update workflows on pre-built VM images using
`storm-trident run servicing`. Unlike [E2E tests](E2E-Tests.md) which use
`netlaunch` and an installer ISO for initial provisioning, servicing tests start
from a QCOW2 image that already has Trident and an OS installed, then run
repeated A/B updates with optional rollback testing.

The VM images are defined in
`tests/images/tailor/trident-vm-testimage/image.yaml` and built through Tailor.

## VM Image Types

The servicing scenario expects a QCOW2 image matching
`trident-vm-*-testimage.qcow2` in the artifacts directory.

| Image | Bootloader | Integrity | Tailor variant |
|-------|-----------|-----------|----------------|
| `trident-vm-grub-verity-testimage` | grub2 | Root verity | `grub-verity` |
| `trident-vm-usr-verity-testimage` | systemd-boot | `/usr` verity | `usr-verity` |

Both use explicit `base` and `update` scenarios. GRUB-verity has a read-only
root, separate `/var`, and writable `/etc` overlay. The UKI `/usr` role
supports runtime extensions. Image Customizer creates the UKI; local builds
do not use the retired host-side Python signing pipeline.

AZL3 base and update roles retain the genuine `qemu_guest` provider. AZL4 uses its native minimal-OS
catalogue, not a relabeled AZL3 input. Both distros retain separate artifacts.

### COSI Update Images

During the update loop, the servicing scenario serves COSI files over HTTP
using `netlisten`. It expects COSI files in two directories within the
artifacts dir:

- `<artifacts-dir>/update-a/` — COSI image served on port 8000 (configurable
  via `--update-port-a`)
- `<artifacts-dir>/update-b/` — COSI image served on port 8001 (configurable
  via `--update-port-b`)

The update loop alternates between these two images across iterations.

## Prerequisites

- **Linux host** with root access
- **libvirt and QEMU** installed and configured
- **Docker** (for building images with Image Customizer)
- **Azure CLI** with feed access for AZL3 inputs; **oras** for the AZL4 catalogue
- **Go 1.24+** (for building Go tools)
- **Rust** (latest stable, for building Trident)

See [Dependencies](../Building/Dependencies.md) for full build dependency details.

## Building Dependencies

### 1. Build Trident and RPMs

```bash
make build
make bin/trident-rpms.tar.gz
```

### 2. Build Go Tools

```bash
make bin/storm-trident
make bin/netlisten
```

### 3. Generate SSH Keys

```bash
make artifacts/id_rsa
```

### 4. Download the qemu\_guest Base Image

Download the genuine AZL3 provider from the canonical Azure DevOps feed:

```bash
az artifacts universal download --organization https://dev.azure.com/mariner-org/ \
    --project 36d030d6-1d99-4ebd-878b-09af1f4f722f --scope project \
    --feed AzureLinuxArtifacts --name qemu_guest_vhdx-3.0-stable \
    --version '*' --path artifacts/base-inputs/qemu_guest
cp -- artifacts/base-inputs/qemu_guest/*.vhdx artifacts/qemu_guest.vhdx
```

These commands require Azure CLI authentication. Do not rename a different
base image to satisfy the provider path. For AZL4, use
the public minimal-OS acquisition helper (Python 3 with `lzma` and `qemu-img`
are required):

```bash
python3 tests/images/tailor/acquire_azl4.py artifacts/azl4_minimal_os.vhdx --arch amd64
```

For ARM64, select `--arch arm64` and destination
`artifacts/azl4_minimal_os_arm64.vhdx`. The helper validates and decompresses the
public disk outside Tailor; see the [image workspace](https://github.com/microsoft/trident/blob/main/tests/images/tailor/README.md#azure-linux-4)
for digest pins, pre-staged inputs and provenance.

### 5. Build the VM Image

Choose an image type and build the QCOW2:

```bash
# For grub with root verity:
bin/tailor --manifest tests/images/tailor/tailor.yaml build vm \
    -s arch=amd64,distro=azl3,scenario=base,variant=grub-verity --output-dir artifacts

# For UKI with usr verity:
bin/tailor --manifest tests/images/tailor/tailor.yaml build vm \
    -s arch=amd64,distro=azl3,scenario=base,variant=usr-verity --output-dir artifacts
```

### 6. Prepare Update Images

The update loop needs two distinct COSI images — Trident rejects updates where
the new image has the same filesystem UUIDs as the currently installed one.
Use `--clones 2` to build two images with unique UUIDs, then rename them to
the same filename in each directory (the update loop picks the filename from
`update-a` and applies it to both update configs):

```bash
mkdir -p artifacts/update-a artifacts/update-b

# Build two clones of the COSI image (produces _clone0 and _clone1 suffixed files)
sudo bin/tailor --manifest tests/images/tailor/tailor.yaml build vm \
    -s arch=amd64,distro=azl3,scenario=update,variant=grub-verity --output-dir artifacts --clones 2

# Move the clones into the update directories with the same filename
mv artifacts/vm_amd64_grub-verity_update_azl3_cosi_clone0.cosi \
    artifacts/update-a/trident-vm-grub-verity-testimage.cosi
mv artifacts/vm_amd64_grub-verity_update_azl3_cosi_clone1.cosi \
    artifacts/update-b/trident-vm-grub-verity-testimage.cosi
```

:::note
Both the QCOW2 and COSI images must be built from the same base image. Trident
validates that the COSI's `VARIANT_ID` in `/etc/os-release` matches the host's.
:::

## Running the Servicing Scenario

The servicing scenario requires root access for VM creation via `virt-install`:

```bash
sudo bin/storm-trident run servicing -- \
    --artifacts-dir ./artifacts \
    --output-path /tmp/servicing-output \
    --platform qemu \
    --ssh-private-key-path ./artifacts/id_rsa \
    --verbose
```

### Test Cases

The servicing scenario runs these test cases in order:

1. **publish-sig-image** — Publishes the image to Azure SIG (skipped for QEMU)
2. **deploy-vm** — Finds a `trident-vm-*-testimage.qcow2` in artifacts, copies
   it to `booted.qcow2`, and creates a QEMU VM
3. **check-deployment** — Verifies the VM booted and is accessible via SSH
4. **update-loop** — Runs repeated A/B updates: starts `netlisten` servers on
   ports 8000/8001 to serve COSI images, SSHes into the VM, edits the Host
   Configuration, and triggers `trident grpc-client update` with stage then
   finalize operations
5. **rollback** — Tests rollback after update (only when `--rollback` is enabled)
6. **collect-logs** — Fetches Trident logs from the VM via SSH
7. **cleanup-vm** — Destroys the QEMU VM

### Flags

| Flag | Description | Default |
|------|-------------|---------|
| `--artifacts-dir` | Directory containing VM images and COSI files | `/tmp` |
| `--output-path` | Output directory for logs | `./output` |
| `--platform` | `qemu` or `azure` | `qemu` |
| `--ssh-private-key-path` | Path to SSH private key | `~/.ssh/id_rsa` |
| `--user` | SSH user on the VM | `testuser` |
| `--rollback` | Enable rollback testing | `false` |
| `--retry-count` | Number of update retry attempts | `3` |
| `--update-port-a` | Port for first update server | `8000` |
| `--update-port-b` | Port for second update server | `8001` |
| `--verbose` | Enable verbose logging | `false` |
| `--force-cleanup` | Force VM cleanup on exit | `false` |
| `--test-case-to-run` | Run a specific test case only | `all` |
| `--expected-volume` | Expected active volume after update | `volume-a` |
| `--rollback-retry-count` | Number of rollback retry attempts | `3` |
