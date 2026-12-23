---
sidebar_position: 3
---

# Testing Trident

## Tailor Image Setup

Complete this setup before building images in the guides below. Run commands
from the repository root on a native Linux host of the selected architecture.
Running tests with already-built images does not require Tailor.

Build the CLI:

```bash
make bin/tailor
```

After building the guide's required Trident RPMs and generating its SSH key,
follow [Other recipe inputs](https://github.com/microsoft/trident/blob/main/tests/images/tailor/README.md#other-recipe-inputs)
to stage the inputs for the selected recipes:

- Copy matching native and noarch RPMs into `bin/RPMS/<distro>/<arch>`.
  Building the RPM tarball alone does not populate this isolated directory.
- Create `artifacts/rpm-overrides/<distro>/<arch>` even when no overrides are
  needed. Functional and container-runtime images do not require Trident RPMs,
  but still need their declared override directory.
- For VM/ACL recipes, copy the existing `artifacts/id_rsa.pub` into the recipe's
  `files` directory. Keep the matching private key; do not generate a different
  key after building an image.
- For host MOS and streaming installers, build and stage the RCP agent and
  supporting assets using the same instructions.

Acquire the base required by the guide, not an arbitrary catalogue image.
For AZL3, servicing, rollback and ACL-agent tests share the genuine
[qemu_guest download](Servicing-Tests.md#4-download-the-qemu_guest-base-image);
other base inputs and signed-image tools are documented in the
[Tailor image-build guide](https://github.com/microsoft/trident/blob/main/tests/images/tailor/README.md#building-images-directly).

## Code Checks

To ensure code quality and consistency, run `make check`. This verifies
formatting (`cargo fmt --check`), runs `cargo check` with all features, and
then runs `clippy` with `-D warnings`:

```bash
make check
```

## Unit Testing

To run Trident's unit tests, you can use the following command:

```bash
cargo test --all
```

or

```bash
make test
```

## Functional Testing

Functional tests validate operations that cannot run in isolation (disk
manipulation, RAID arrays, mounts, filesystems, etc.) inside a libvirt/QEMU
virtual machine.

See [Functional Tests](Functional-Tests.md) for architecture details,
prerequisites, building the test VM image, and running the tests.

## E2E Testing

E2E tests validate complete Trident install-and-update workflows using
`netlaunch` to boot a VM from an installer ISO, followed by pytest validation.

See [E2E Tests](E2E-Tests.md) for full setup and run instructions.

## Servicing and Rollback Testing

Servicing and rollback tests use pre-built VM images (defined in
`tests/images/tailor/trident-vm-testimage/image.yaml`) to test multi-update workflows and
manual rollback chains without using `netlaunch` or an installer ISO.

- [Servicing Tests](Servicing-Tests.md) — multi-update loop with optional
  rollback via `storm-trident run servicing`
- [Rollback Tests](Rollback-Tests.md) — full rollback chain (A/B + runtime
  updates) via `storm-trident run rollback`
- [Trident ACL Agent Tests](TridentAclAgent-Tests.md) — validates
  `trident-acl-agent`'s annotation-driven update protocol against fake
  Kubernetes API server and Nebraska/Omaha endpoints via
  `storm-trident run aclagent`
- [ACL Tests](ACL-Tests.md) — native ACL adoption and
  update/rollback/update/update with regular-kernel or MSHV fixtures via
  `storm-trident run acl`

## Code Coverage

See [Coverage](Coverage.md) for instructions on generating and viewing code
coverage reports.
