#!/usr/bin/env bash
set -euo pipefail
export PATH="$HOME/.local/bin:$(go env GOPATH)/bin:$PATH"

sudo NEEDRESTART_MODE=a apt-get install -y --no-install-recommends \
    libvirt-clients libvirt-daemon-system qemu-kvm qemu-utils ovmf \
    qemu-efi swtpm swtpm-tools xorriso zstd imagemagick \
    python3-yaml python3-cryptography
python3 -m pip install --user --disable-pip-version-check \
    -r tests/functional_tests/requirements.txt \
    pyyaml cryptography
# Firmware editing runs through sudo, whose PATH excludes user-installed scripts.
sudo -E -H python3 -m pip install --disable-pip-version-check --no-cache-dir \
    "virt-firmware==26.2"
bash scripts/cloud-agent/check-firmware.sh
go install oras.land/oras/cmd/oras@v1.3.0
rustup component add llvm-tools-preview
cargo --config "$PWD/.cargo/config" install grcov --version 0.8.20

sudo usermod -a -G libvirt "$USER"
sudo install -d -m 0750 -o root -g libvirt /var/lib/trident-cloud-agent
sudo bash -c '
    set -euo pipefail
    lock=/var/lib/trident-cloud-agent/functional.lock
    test ! -L "$lock"
    if [[ ! -e "$lock" ]]; then
        (umask 027; set -o noclobber; : > "$lock")
    fi
    test -f "$lock"
    chown root:libvirt "$lock"
    chmod 0640 "$lock"
'
sudo systemctl start libvirtd.service
test -c /dev/kvm
command -v xorrisofs
command -v virt-fw-vars
LIBVIRT_DEFAULT_URI=qemu:///system sg libvirt -c 'virsh list --all'
