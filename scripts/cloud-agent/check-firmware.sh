#!/usr/bin/env bash
set -euo pipefail

readonly REQUIRED_VERSION="26.2"
readonly FIRMWARE_TEMPLATE="/usr/share/OVMF/OVMF_VARS_4M.ms.fd"
readonly SMOKE_BOOT_URI="http://192.0.2.1/trident-firmware-smoke"

version="$(sudo -n python3 -c 'from importlib.metadata import version; print(version("virt-firmware"))')"
if [[ "$version" != "$REQUIRED_VERSION" ]]; then
    echo "Privileged virt-firmware version mismatch: expected $REQUIRED_VERSION, got $version" >&2
    exit 1
fi
executable="$(sudo -n sh -c 'command -v virt-fw-vars')"
test -x "$executable"
if [[ "$(stat -c '%u' "$executable")" != 0 ]]; then
    echo "Privileged virt-fw-vars must be root-owned: $executable" >&2
    exit 1
fi
help="$(sudo -n virt-fw-vars --help)"
for option in --inplace --set-boot-uri --set-true; do
    if ! grep -F -- "$option" <<< "$help" >/dev/null; then
        echo "Privileged virt-fw-vars lacks required option: $option" >&2
        exit 1
    fi
done

scratch="$(mktemp -d "${FUNCTIONAL_DATA_DIR:-${TMPDIR:-/tmp}}/firmware-check.XXXXXX")"
readonly vars="$scratch/VARS.fd"
trap 'rm -f -- "$vars"; rmdir -- "$scratch"' EXIT
cp -- "$FIRMWARE_TEMPLATE" "$vars"
before="$(sha256sum "$vars")"
sudo -n virt-fw-vars --inplace "$vars" \
    --set-boot-uri "$SMOKE_BOOT_URI" --set-true SecureBootEnable
after="$(sha256sum "$vars")"
if [[ "$before" == "$after" ]]; then
    echo "Privileged firmware initialization did not change its private NVRAM copy" >&2
    exit 1
fi
printf 'Privileged firmware preflight passed: %s, version %s, template %s\n' \
    "$executable" "$version" "$FIRMWARE_TEMPLATE"
