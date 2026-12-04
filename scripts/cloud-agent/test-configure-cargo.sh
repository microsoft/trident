#!/usr/bin/env bash

set -euo pipefail

readonly SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT

mkdir -p "$SCRATCH/bin"
cat > "$SCRATCH/bin/az" <<'EOF'
#!/usr/bin/env bash
echo az >> "$CALLS"
exit "${AZ_EXIT:-0}"
EOF
cat > "$SCRATCH/bin/make" <<'EOF'
#!/usr/bin/env bash
echo make >> "$CALLS"
[[ "$*" == "-B OVERRIDE_RUST_FEED=false .cargo/config" ]] || exit 1
mkdir -p .cargo
cp .cargo/config.toml .cargo/config
EOF
chmod +x "$SCRATCH/bin/"*
export PATH="$SCRATCH/bin:$PATH"
unset CARGO_REGISTRY_TOKEN CARGO_REGISTRIES_BMP_PUBLICPACKAGES_TOKEN

new_case() {
    local name="$1"
    mkdir -p "$SCRATCH/$name/.cargo" "$SCRATCH/$name/scripts/cloud-agent"
    cd "$SCRATCH/$name"
    cp "$SOURCE_ROOT/.cargo/config.toml" .cargo/
    cp "$SOURCE_ROOT/scripts/cloud-agent/configure-cargo.sh" scripts/cloud-agent/
    cp "$SOURCE_ROOT/scripts/cloud-agent/ado-cargo-token.sh" scripts/cloud-agent/
    export HOME="$PWD/home" CARGO_HOME="$PWD/cargo" CALLS="$PWD/calls"
    export ADO_UMI_CLIENT_ID="test-identity"
    unset AZ_EXIT
}

reject() {
    if bash scripts/cloud-agent/configure-cargo.sh > output 2>&1; then
        echo "Expected failure in $PWD" >&2
        exit 1
    fi
}

new_case public
export TRIDENT_CARGO_FEED_MODE=public
reject
grep -q 'CFS requires an Azure Artifacts feed' output
test ! -e "$CALLS"
test ! -e .cargo/config

new_case unknown
export TRIDENT_CARGO_FEED_MODE=unknown
reject
test ! -e "$CALLS"

new_case anonymous
export TRIDENT_CARGO_FEED_MODE=azure-artifacts-anonymous
bash scripts/cloud-agent/configure-cargo.sh --check
test ! -e "$CALLS"
bash scripts/cloud-agent/configure-cargo.sh
test "$(cat "$CALLS")" = make
cmp .cargo/config .cargo/config.toml
test ! -e "$HOME/.local/bin/trident-ado-cargo-token"

new_case anonymous-credentials
mkdir -p "$CARGO_HOME"
touch "$CARGO_HOME/credentials.toml"
reject
test ! -e "$CALLS"

new_case anonymous-config
mkdir -p "$CARGO_HOME"
touch "$CARGO_HOME/config.toml"
reject
test ! -e "$CALLS"

new_case anonymous-token
export CARGO_REGISTRIES_BMP_PUBLICPACKAGES_TOKEN=not-a-real-token
reject
unset CARGO_REGISTRIES_BMP_PUBLICPACKAGES_TOKEN
test ! -e "$CALLS"

new_case anonymous-provider
export CARGO_REGISTRY_GLOBAL_CREDENTIAL_PROVIDERS=not-a-real-provider
reject
unset CARGO_REGISTRY_GLOBAL_CREDENTIAL_PROVIDERS
test ! -e "$CALLS"

new_case authenticated
export TRIDENT_CARGO_FEED_MODE=azure-artifacts
bash scripts/cloud-agent/configure-cargo.sh
test "$(tr '\n' ' ' < "$CALLS")" = "az make "
test -x "$HOME/.local/bin/trident-ado-cargo-token"
grep -q 'cargo:token-from-stdout' .cargo/config
grep -q 'replace-with = "BMP_PublicPackages"' .cargo/config

new_case missing-identity
unset ADO_UMI_CLIENT_ID
reject
test ! -e "$CALLS"

new_case authentication-error
export AZ_EXIT=17
reject
test "$(cat "$CALLS")" = az
test ! -e .cargo/config

echo "Passed 10 Cargo feed configuration cases; no real authentication or package requests."
