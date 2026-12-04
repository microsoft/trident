# Local image compatibility commands

Image content lives only in `tests/images/tailor`. `testimages.py` retains
public aliases and acquisition commands; builds delegate to the Tailor SDK.
There is no separate Python customization, conversion or signing pipeline.

```bash
make bin/tailor
./tests/images/testimages.py list
./tests/images/testimages.py list-files --output-dir artifacts
./tests/images/testimages.py show-image trident-vm-grub-testimage.qcow2 tailor-cell
make artifacts/trident-vm-grub-azl4-testimage.qcow2
./tests/images/testimages.py build trident-vm-grub-testimage --clones 2
```

An unqualified VM alias selects its COSI update where available. A filename
such as `trident-vm-grub-testimage.qcow2` selects the base explicitly. Exact
Tailor cell slugs are also accepted. Clone filenames retain `_0`, `_1`, etc.
Clones intentionally rebuild with fresh identities, following the SDK policy.
Signed cells also publish `ca_cert.pem`.

Stage matching Trident RPMs in `bin/RPMS`. A shared directory may contain both
distros and architectures: the adapter copies only matching RPMs into its
locked workspace under `artifacts/tailor-local`. Optional platform overrides
come from `artifacts/rpm-overrides`; unrelated shared RPMs are never removed.
`--container` changes only that workspace's selected toolchain.

AZL3 acquisition uses the canonical Azure DevOps universal packages and needs
Azure CLI authentication. AZL4 uses the native minimal-OS MCR catalogue:

```bash
./tests/images/testimages.py download-image qemu_guest
./tests/images/testimages.py download-image baremetal
./tests/images/testimages.py download-image azl4
./tests/images/testimages.py download-image azl4_arm64
```

ACL retains its scheduled template selector and specialized Customizer;
MSHV also requires the matching loader RPM in the overrides directory.
Ubuntu/GB200 conversions retain their original input paths.

VM/ACL builds retain staged public keys. Otherwise a shared local key is
created at `artifacts/id_rsa`; matching private/public keys publish with the
legacy `key_<alias>_private.pem` and `key_<alias>_public.pub` names.
Recipe sources are not modified. Private keys remain mode `600`.

The existing AZL3 container-installer Make target still downloads the pipeline
artifact. For an explicit local build, use
`./tests/images/testimages.py build trident-container-installer.iso`.
The standalone installer keeps `make artifacts/test-image/azl-installer.iso`.
Run ARM builds on native ARM hosts.

`make recreate-verity-image` rebuilds the current workspace's root-verity
clones and refreshes `verity.cosi`/`verity_v2.cosi`, including `DISTRO=azl4`.
The explicit external-image download/copy helpers remain acquisition interfaces;
they are not used to build the migrated local recipes.
