#!/usr/bin/env bash

set -euo pipefail

readonly RUST_TOOLCHAIN="1.93.1"
readonly TAILOR_RUST_TOOLCHAIN="1.98.1"
readonly PROTOC_GEN_GO_VERSION="v1.36.11"
readonly PROTOC_GEN_GO_GRPC_VERSION="v1.6.2"
readonly DATA_DISK_MOUNT="/mnt/storage"
readonly CARGO_TARGET_PATH="$DATA_DISK_MOUNT/trident-cloud-agent/cargo-target"
if [[ "${TRIDENT_CARGO_FEED_MODE:-public}" == azure-artifacts-anonymous ]]; then
    export CARGO_HOME="${CARGO_HOME:-$HOME/.cache/trident-cloud-agent/cargo-anonymous}"
fi
bash scripts/cloud-agent/configure-cargo.sh --check

sudo mkdir -p /etc/apt/apt.conf.d
echo 'DPkg::Lock::Timeout "600";' | sudo tee /etc/apt/apt.conf.d/99lock-timeout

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
    sbsigntool \
    unzip

python3 -m pip install --user --disable-pip-version-check "black==24.1.0"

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

bash scripts/cloud-agent/configure-cargo.sh
if mountpoint --quiet target; then
    expected_target="${FUNCTIONAL_DATA_DIR:?Run-owned functional directory required}/target"
    test ! -L target
    test ! -L "$FUNCTIONAL_DATA_DIR"
    test ! -L "$expected_target"
    test "$(stat -c '%d:%i' target)" = "$(stat -c '%d:%i' "$expected_target")"
else
    sudo install -d -o "$(id -u)" -g "$(id -g)" "$CARGO_TARGET_PATH"
    if [[ -e target && ! -L target ]]; then
        if [[ ! -d target || -n "$(find target -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
            echo "Refusing to replace existing non-empty target path" >&2
            exit 1
        fi
        rmdir target
    fi
    ln -sfn "$CARGO_TARGET_PATH" target
    test "$(readlink -f target)" = "$CARGO_TARGET_PATH"
fi

cargo fetch --locked

rustc --version
cargo --version
go version
protoc --version
protoc-gen-go --version
protoc-gen-go-grpc --version
