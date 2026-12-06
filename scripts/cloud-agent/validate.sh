#!/usr/bin/env bash

set -euo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly TAILOR_RUST_TOOLCHAIN="1.98.1"

usage() {
    cat <<'EOF'
Usage: scripts/cloud-agent/validate.sh [all|format|rust|go|tailor]

Runs source-only validation that does not require VM image artifacts.
The default group is "all".
EOF
}

run() {
    printf '\n==> %s\n' "$*"
    "$@"
}

validate_format() {
    run bash scripts/cloud-agent/test-firmware.sh
    run bash -n tests/images/trident-installer/base/files/installer-loop-diagnostics.sh
    run bash -n scripts/cloud-agent/image-policy-admission.sh
    run cargo fmt -- --check
    run python3 -m black --check . --exclude "azure-linux-image-tools"

    mapfile -d '' go_files < <(find tools -type f -name '*.go' -print0)
    local unformatted
    unformatted="$(gofmt -l -s "${go_files[@]}")"
    if [[ -n "$unformatted" ]]; then
        printf 'Go files require formatting:\n%s\n' "$unformatted" >&2
        return 1
    fi
}

validate_rust() {
    run make check
    run make validate-api-schema
    run make test
}

go_tests() {
    local module="$1"
    shift
    if [[ -n "${TRIDENT_GO_RESULTS_DIR:-}" ]]; then
        mkdir -p "$TRIDENT_GO_RESULTS_DIR" || return
        run go test -json "$@" | tee "$TRIDENT_GO_RESULTS_DIR/$module.jsonl"
    else
        run go test "$@"
    fi
}

validate_go() {
    local result=0
    (
        cd tools &&
        run go generate pkg/rcp/tlscerts/certs.go &&
        run go generate pkg/tridentgrpc/grpc.go &&
        go_tests tools -mod=readonly ./...
    ) || result=1
    (
        cd tools/installer &&
        # Go 1.25 vet rejects a pre-existing logrus Errorf call in this module.
        go_tests installer -mod=readonly -vet=off ./...
    ) || result=1
    return "$result"
}

validate_tailor() (
    local cargo_target_base
    cargo_target_base="${CARGO_TARGET_DIR:-target}"
    if [[ "$cargo_target_base" != /* ]]; then
        cargo_target_base="$REPO_ROOT/$cargo_target_base"
    fi
    export CARGO_TARGET_DIR="$cargo_target_base/tailor"
    # Keep the selected repository feed for the separate workspace as well.
    cd "$REPO_ROOT/tools/tailor"
    run cargo "+$TAILOR_RUST_TOOLCHAIN" fmt --all --check
    run cargo "+$TAILOR_RUST_TOOLCHAIN" clippy \
        --workspace \
        --all-targets \
        --locked \
        -- \
        -D warnings
    run cargo "+$TAILOR_RUST_TOOLCHAIN" test \
        --workspace \
        --locked
)

main() {
    cd "$REPO_ROOT"

    case "${1:-all}" in
        all)
            validate_format
            validate_rust
            validate_go
            validate_tailor
            ;;
        format)
            validate_format
            ;;
        rust)
            validate_rust
            ;;
        go)
            validate_go
            ;;
        tailor)
            validate_tailor
            ;;
        -h | --help)
            usage
            ;;
        *)
            usage >&2
            return 2
            ;;
    esac
}

main "$@"
