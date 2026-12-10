# Installer contract-test ISO

Boots the real installer only after RCP downloads Storm's test configuration and
ephemeral SSH public key. Trident itself is replaced by a runner-hosted mock.
Do not use this image for deployment.

Build `bin/rcp-agent` from this branch before building the image:

```console
CGO_ENABLED=0 make bin/rcp-agent bin/storm-trident
sudo ./tests/images/testimages.py build trident-installer-contract --output-dir ./artifacts
bin/storm-trident run installer -o artifacts/installer-contract -- --iso artifacts/trident-installer-contract.iso
```

The image needs this branch's installer RPM. For development, `--installer-binary`
can replace the guest executable through RCP; it must be built for Azure Linux.
See `tools/storm/installer/README.md` for test coverage and prerequisites.
