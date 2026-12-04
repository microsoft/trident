#!/bin/bash
set -euxo pipefail

for arch in x64 aa64; do
    loader="/usr/lib/systemd/boot/efi/systemd-boot$arch.efi"
    if [[ -f "$loader" ]]; then
        # Keep shim despite its hard dependency on the replaced GRUB EFI RPM.
        package="grub2-efi-$arch"
        if rpm -q "$package"; then
            rpm -e --nodeps "$package"
        fi
        install -D -m 0755 "$loader" "/boot/efi/EFI/azurelinux/grub$arch.efi"
        install -D -m 0755 "$loader" "/boot/efi/EFI/BOOT/grub$arch.efi"
        exit 0
    fi
done
echo "Missing native systemd-boot EFI binary" >&2
exit 1
