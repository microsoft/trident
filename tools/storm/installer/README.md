# Installer contract test

Runs the real installer on tty1 in a disposable QEMU/KVM VM. A scripted HTTP/2
gRPC server uses the bindings from `proto/go`; it never partitions disks or
performs Trident servicing.

```console
bin/storm-trident run installer -o artifacts/installer-contract -- --iso artifacts/trident-installer-contract.iso
```

Requires local `qemu:///system` access, KVM, OVMF, and the contract-test ISO.
Use `--flow host-config` or `--flow stream-disk` to run one flow. The private
`--network-cidr` must be unused; select different subnets for concurrent runs.
Each VM defaults to two CPUs and 2 GiB RAM. Its sparse 2 GiB disk is disposable.

The runner derives its reachable address from the VM's own bridge, patches the
existing RCP ISO placeholder, and serves the installer configuration over HTTP.
RCP downloads all files before enabling `trident-installer.service`. No host
address discovery, new tunnel, or changes from PR #1023 are required.

Coverage:

- Host Configuration contents, RPC selection, metadata hash and caller-owned reboot.
- Disconnect without completion, idle confirmation before retry, structured failure,
  redaction, and a later successful retry; no automatic retry.
- Graphical tty1 ownership and raw mode; shell foreground process groups,
  interrupt handling, and return to the UI.
- Plain installer serial records, without a TUI stream or login prompts.
  Firmware/systemd status decoration is allowed on the shared console.
- Reboot held while the shell is open, followed by a real hypervisor reboot event.
- Local preflight and StreamDisk selection using a tiny metadata-only COSI fixture.

Artifacts include captured requests, console text, installer/serial logs, and a
screenshot when the VM is still running. All resources use a fresh namespace and
are removed even after a failure. The runner never mounts or writes host disks.

Only the fixture server is mocked. This does not test Trident servicing, an
installed OS, Secure Boot, or real IPMI hardware.
