# Tailor test images

These definitions use the existing Tailor matrices, ordinary `by-*` fragments,
and config `$include` files. CI continues using the previous builder until
the adoption layer.

Validate with `make bin/tailor`, then
`bin/tailor --manifest tests/images/tailor/tailor.yaml validate`.
Base disks are supplied separately at the catalogue paths in `tailor.yaml`.
The signed image uses the short logical name `usrverity` to fit the existing
signer's certificate-name limit; published artifact names are unchanged.
