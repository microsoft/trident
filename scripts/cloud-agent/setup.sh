#!/usr/bin/env bash

set -euxo pipefail

readonly RUST_TOOLCHAIN="1.93.1"
readonly TAILOR_RUST_TOOLCHAIN="1.98.1"
readonly PROTOC_GEN_GO_VERSION="v1.36.11"
readonly PROTOC_GEN_GO_GRPC_VERSION="v1.6.2"
readonly DATA_DISK_MOUNT="/mnt/storage"
readonly CARGO_TARGET_PATH="$DATA_DISK_MOUNT/trident-cloud-agent/cargo-target"
readonly TAILOR_CARGO_TARGET_PATH="$DATA_DISK_MOUNT/trident-cloud-agent/tailor-target"
readonly LIBVIRT_DATA_PATH="$DATA_DISK_MOUNT/trident-cloud-agent/libvirt"
readonly DOCKER_DATA_PATH="$DATA_DISK_MOUNT/trident-cloud-agent/docker"
readonly DOCKER_CONFIG="/etc/docker/daemon.json"
readonly VIRT_FIRMWARE_VERSION="26.2"
readonly LIBVIRTD_SOCKET_OVERRIDE="/etc/systemd/system/libvirtd.socket.d/mode.conf"

usage() {
    cat <<'EOF'
Usage: scripts/cloud-agent/setup.sh [--profile default|e2e]

Prepares the runner for Trident source validation using public package
sources only. The "e2e" profile also installs the host prerequisites for
building test images and running E2E tests. It opens libvirtd.socket with
mode 0666, which is root-equivalent (as in the ADO pipeline), so use it only
on dedicated, single-tenant runners.
EOF
}

move_docker_data() (
    local docker_root images containers volumes config_new config_backup
    local switched=false stopped=false
    docker_root="$(docker info --format '{{.DockerRootDir}}')"
    [[ "$docker_root" == "$DOCKER_DATA_PATH" ]] && return
    if [[ -n "$(docker ps -q)" ]]; then
        echo "Refusing to move Docker data while containers are running" >&2
        return 1
    fi
    if sudo test -e "$DOCKER_DATA_PATH"; then
        echo "Refusing to overwrite existing Docker data at $DOCKER_DATA_PATH" >&2
        return 1
    fi

    images="$(docker image ls -aq --no-trunc | sort -u)"
    containers="$(docker container ls -aq --no-trunc | sort -u)"
    volumes="$(docker volume ls -q | sort -u)"
    sudo mkdir -p "$(dirname "$DOCKER_CONFIG")" "$(dirname "$DOCKER_DATA_PATH")"
    config_new="$(sudo mktemp /etc/docker/.daemon.json.XXXXXX)"
    config_backup="$(sudo mktemp /etc/docker/.daemon.json.XXXXXX)"
    if sudo test -e "$DOCKER_CONFIG"; then
        sudo cp -a "$DOCKER_CONFIG" "$config_backup"
    else
        sudo rm "$config_backup"
    fi
    cleanup_docker_move() {
        local status=$?
        if [[ $status -ne 0 && "$stopped" == true ]]; then
            sudo systemctl stop docker.socket docker.service || true
            if sudo test -e "$config_backup"; then
                sudo cp -a "$config_backup" "$DOCKER_CONFIG"
            else
                sudo rm -f "$DOCKER_CONFIG"
            fi
            if sudo systemctl start docker.socket docker.service &&
                [[ "$(docker info --format '{{.DockerRootDir}}')" == "$docker_root" ]]; then
                sudo rm -rf "$DOCKER_DATA_PATH" "$DOCKER_DATA_PATH.migrating"
            fi
        fi
        sudo rm -f "$config_new" "$config_backup"
        return "$status"
    }
    trap cleanup_docker_move EXIT

    sudo python3 - "$DOCKER_CONFIG" "$config_new" "$DOCKER_DATA_PATH" <<'PY'
import json
import os
import stat
import sys

path, output, data_root = sys.argv[1:]
if os.path.exists(path):
    with open(path, encoding="utf-8") as config_file:
        config = json.load(config_file)
    mode = stat.S_IMODE(os.stat(path).st_mode)
else:
    config = {}
    mode = 0o644
config["data-root"] = data_root
with open(output, "w", encoding="utf-8") as config_file:
    json.dump(config, config_file, indent=2)
    config_file.write("\n")
os.chmod(output, mode)
PY
    sudo dockerd --validate --config-file "$config_new"
    sudo rm -rf "$DOCKER_DATA_PATH.migrating"
    sudo systemctl stop docker.socket docker.service
    stopped=true
    sudo install -d "$DOCKER_DATA_PATH.migrating"
    sudo cp -a "$docker_root/." "$DOCKER_DATA_PATH.migrating/"
    sudo mv "$DOCKER_DATA_PATH.migrating" "$DOCKER_DATA_PATH"
    sudo mv "$config_new" "$DOCKER_CONFIG"
    sudo systemctl start docker.socket docker.service
    test "$(docker info --format '{{.DockerRootDir}}')" = "$DOCKER_DATA_PATH"
    test "$(docker image ls -aq --no-trunc | sort -u)" = "$images"
    test "$(docker container ls -aq --no-trunc | sort -u)" = "$containers"
    test "$(docker volume ls -q | sort -u)" = "$volumes"
    switched=true
    stopped=false
    if [[ "$switched" == true && "$docker_root" == /var/lib/docker ]] &&
        ! mountpoint --quiet "$docker_root" && [[ ! -L "$docker_root" ]]; then
        sudo rm -rf "$docker_root"
    fi
)

profile="default"
while [[ $# -gt 0 ]]; do
    case "$1" in
    --profile)
        profile="${2:?--profile requires a value}"
        shift 2
        ;;
    --profile=*)
        profile="${1#--profile=}"
        shift
        ;;
    -h | --help)
        usage
        exit 0
        ;;
    *)
        usage >&2
        exit 2
        ;;
    esac
done
case "$profile" in
default | e2e) ;;
*)
    echo "Unknown profile: $profile" >&2
    usage >&2
    exit 2
    ;;
esac

sudo mkdir -p /etc/apt/apt.conf.d
echo 'DPkg::Lock::Timeout "600";' | sudo tee /etc/apt/apt.conf.d/99lock-timeout
printf '%s\n' \
    'Acquire::Retries "5";' \
    'Acquire::http::Timeout "60";' \
    'Acquire::https::Timeout "60";' |
    sudo tee /etc/apt/apt.conf.d/99network-retries

sudo apt-get update
sudo apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    clang \
    curl \
    libclang-dev \
    libssl-dev \
    pkg-config \
    python3-pip \
    python3-yaml \
    sbsigntool \
    unzip

python3 -m pip install --user --disable-pip-version-check "black==24.1.0"

if [[ "$profile" == "e2e" ]]; then
    if mountpoint --quiet "$DATA_DISK_MOUNT" && [[ -d /run/systemd/system ]]; then
        move_docker_data
    fi

    # Ubuntu equivalents of the packages the ADO pipelines install. Each entry
    # cites the pipeline template line under .pipelines/templates/stages/.
    e2e_packages=(
        # testing_vm/netlaunch-prep.yml:23
        libvirt-daemon-system
        # testing_vm/netlaunch-prep.yml:20 (virt-manager; virtinst provides virt-install)
        virtinst
        # testing_vm/netlaunch-prep.yml:22
        qemu-kvm
        # testing_vm/netlaunch-prep.yml:26
        ovmf
        # direct-streaming/netlaunch-testing.yml:101
        seabios
        # testing_vm/netlaunch-prep.yml:25
        python3-libvirt
        # testing_vm/netlaunch-prep.yml:31
        python3-jinja2
        # testing_vm/netlaunch-prep.yml:28
        python3-netifaces
        # trident_images/build-image.yml "Install native dependencies" (nss-tools provides certutil)
        libnss3-tools
        # trident_images/build-image.yml "Install native dependencies"
        pesign
        # trident_images/build-image.yml "Install native dependencies" (veritysetup)
        cryptsetup-bin
        # trident_images/build-image.yml "Install native dependencies"
        squashfs-tools
        # trident_images/build-image.yml "Install native dependencies"
        lsof
        # Not in a pipeline template; building arm64 Tailor cells on an amd64
        # host runs Image Customizer under user-mode emulation.
        qemu-user-static
        binfmt-support
        # trident_images/build-image.yml "Install native dependencies"
        swtpm
        # Not in a pipeline template; tools/virtdeploy/commands/create.py:352
        # requires swtpm-tools for the emulated TPM.
        swtpm-tools
        # Not in a pipeline template; tools/pkg/virtdeploy/cloudinit.go:28 runs
        # xorrisofs to build the cloud-init ISO.
        xorriso
        # Not in a pipeline template; tools/storm/helpers/rebuild_raid.go:293
        # runs qemu-img.
        qemu-utils
        # testing_vm/netlaunch-prep.yml:32
        zstd
        # testing_vm/netlaunch-prep.yml:29
        python3-docker
    )
    # Makefile:241 runs `docker buildx build`. Skip the package when the runner
    # already provides buildx, for example via Docker's docker-buildx-plugin.
    if ! docker buildx version >/dev/null 2>&1; then
        e2e_packages+=(docker-buildx)
    fi
    # Keep recommended packages like the pipelines do: libvirt's default NAT
    # network needs dnsmasq-base. Avoid tzdata and needrestart prompts.
    sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
        apt-get install -y "${e2e_packages[@]}"

    # testing_vm/netlaunch-prep.yml:39 pins virt-firmware to avoid a breaking
    # change introduced in 26.4.
    sudo python3 -m pip install --disable-pip-version-check \
        "virt-firmware==${VIRT_FIRMWARE_VERSION}"

    # Configure libvirt access like testing_vm/netlaunch-prep.yml:46-61.
    # SocketMode=0666 lets any local user reach libvirtd, which is
    # root-equivalent; only use this profile on dedicated, single-tenant runners.
    sudo usermod -a -G libvirt "$(id -un)"
    sudo usermod -a -G kvm "$(id -un)"
    mkdir -p "$HOME/.config/libvirt"
    echo 'uri_default = "qemu:///system"' >"$HOME/.config/libvirt/libvirt.conf"
    sudo mkdir -p "$(dirname "$LIBVIRTD_SOCKET_OVERRIDE")"
    printf '[Socket]\nSocketMode=0666\n' | sudo tee "$LIBVIRTD_SOCKET_OVERRIDE" >/dev/null
    # Containers used for dry runs have no systemd; skip the restart there.
    if [[ -d /run/systemd/system ]]; then
        sudo systemctl daemon-reload
        sudo systemctl stop libvirtd.service libvirtd.socket
        if mountpoint --quiet "$DATA_DISK_MOUNT" &&
            ! mountpoint --quiet /var/lib/libvirt; then
            sudo install -d "$LIBVIRT_DATA_PATH"
            if [[ ! -e "$LIBVIRT_DATA_PATH/.trident-cloud-agent-initialized" ]]; then
                sudo cp -a /var/lib/libvirt/. "$LIBVIRT_DATA_PATH/"
                sudo touch "$LIBVIRT_DATA_PATH/.trident-cloud-agent-initialized"
            fi
            sudo mount --bind "$LIBVIRT_DATA_PATH" /var/lib/libvirt
        fi
        sudo systemctl restart libvirtd.socket
        sudo systemctl start libvirtd.service
    else
        echo "systemd is not running; skipping libvirtd restart" >&2
    fi
fi

make install-protoc

go_bin_dir="$(go env GOPATH)/bin"
export PATH="$go_bin_dir:$PATH"
echo "$go_bin_dir" >> "$GITHUB_PATH"
go install "google.golang.org/protobuf/cmd/protoc-gen-go@${PROTOC_GEN_GO_VERSION}"
go install "google.golang.org/grpc/cmd/protoc-gen-go-grpc@${PROTOC_GEN_GO_GRPC_VERSION}"

if ! command -v rustup >/dev/null 2>&1; then
    echo "The Trident runner image must provide rustup" >&2
    exit 1
fi

export PATH="$HOME/.cargo/bin:$PATH"
echo "$HOME/.cargo/bin" >> "$GITHUB_PATH"

rustup toolchain install "$RUST_TOOLCHAIN" \
    --profile minimal \
    --component clippy,rustfmt
rustup toolchain install "$TAILOR_RUST_TOOLCHAIN" \
    --profile minimal \
    --component clippy,rustfmt
rustup default "$RUST_TOOLCHAIN"

if ! mountpoint --quiet "$DATA_DISK_MOUNT"; then
    echo "Expected runner data disk is not mounted at $DATA_DISK_MOUNT" >&2
    exit 1
fi
findmnt --mountpoint "$DATA_DISK_MOUNT"

sudo install -d -o "$(id -u)" -g "$(id -g)" "$CARGO_TARGET_PATH"

# Use crates.io directly: the ADO feed replacement must be commented out.
make -B OVERRIDE_RUST_FEED=true .cargo/config
if grep -Eq '^[[:space:]]*replace-with[[:space:]]*=' .cargo/config; then
    echo "Expected .cargo/config to use crates.io without a source replacement" >&2
    exit 1
fi
if [[ -e target && ! -L target ]]; then
    if [[ ! -d target || -n "$(find target -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
        echo "Refusing to replace existing non-empty target path" >&2
        exit 1
    fi
    rmdir target
fi
ln -sfn "$CARGO_TARGET_PATH" target
test "$(readlink -f target)" = "$CARGO_TARGET_PATH"

sudo install -d -o "$(id -u)" -g "$(id -g)" "$TAILOR_CARGO_TARGET_PATH"
if [[ -e tools/tailor/target && ! -L tools/tailor/target ]]; then
    if [[ ! -d tools/tailor/target ]]; then
        echo "Refusing to replace non-directory tools/tailor/target" >&2
        exit 1
    fi
    cp -a tools/tailor/target/. "$TAILOR_CARGO_TARGET_PATH/"
    rm -rf tools/tailor/target
fi
ln -sfn "$TAILOR_CARGO_TARGET_PATH" tools/tailor/target
test "$(readlink -f tools/tailor/target)" = "$TAILOR_CARGO_TARGET_PATH"

cargo fetch --locked

rustc --version
cargo --version
go version
protoc --version
protoc-gen-go --version
protoc-gen-go-grpc --version
