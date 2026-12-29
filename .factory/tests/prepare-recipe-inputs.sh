#!/usr/bin/env bash
# Stage the recipe inputs that image-building suites need, following
# tests/images/tailor/README.md ("Other recipe inputs"). Run from the
# repository root after building the RPM tarball and artifacts/id_rsa.
# Usage: .factory/tests/prepare-recipe-inputs.sh [distro] [arch] [--rcp]
set -euo pipefail

distro=${1:-azl3}
arch=${2:-amd64}
rcp=false
for arg in "$@"; do
    [[ $arg == --rcp ]] && rcp=true
done
case $arch in
amd64) rpm_arch=x86_64 ;;
arm64) rpm_arch=aarch64 ;;
*)
    echo "unsupported arch: $arch" >&2
    exit 2
    ;;
esac

mkdir -p "bin/RPMS/$distro/$arch" "artifacts/rpm-overrides/$distro/$arch"
if [[ -d bin/RPMS/$rpm_arch ]]; then
    find "bin/RPMS/$rpm_arch" bin/RPMS/noarch -maxdepth 1 -type f -name "*.$distro.*.rpm" \
        -exec cp -- '{}' "bin/RPMS/$distro/$arch/" \;
fi

if [[ -f artifacts/id_rsa.pub ]]; then
    for d in tests/images/tailor/trident-vm-testimage/files tests/images/tailor/acl/files; do
        mkdir -p "$d"
        cp artifacts/id_rsa.pub "$d/"
    done
fi

if $rcp; then
    # -B: the rcp-agent target does not list every package it imports (such as tools/storm/utils).
    make -B bin/rcp-agent
    common=tests/images/tailor/common/files
    install -D -m 755 bin/rcp-agent "$common/rcp-agent"
    install -D -m 755 bin/rcp-agent tests/images/tailor/trident-mos/files/rcp-agent
    cp tools/cmd/rcp-agent/rcp-agent.service "$common/rcp-agent.service"
    mkdir -p "$common/mos/"{systemd,selinux-policy,static-pcrlock-files}
    cp packaging/systemd/trident-install.service packaging/systemd/tridentd.{socket,service} \
        tools/cmd/rcp-agent/rcp-agent.service "$common/mos/systemd/"
    cp packaging/selinux-policy-trident/trident.{if,fc,te} "$common/mos/selinux-policy/"
    cp -a packaging/static-pcrlock-files/. "$common/mos/static-pcrlock-files/"
fi
