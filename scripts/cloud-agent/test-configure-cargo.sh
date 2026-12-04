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
[[ "$*" == "-B OVERRIDE_RUST_FEED=true .cargo/config" ||
   "$*" == "-B OVERRIDE_RUST_FEED=false .cargo/config" ]] || exit 1
if [[ "${MAKE_EXIT:-0}" != 0 ]]; then exit "$MAKE_EXIT"; fi
mkdir -p .cargo
cp .cargo/config.toml .cargo/config
if [[ "$*" == "-B OVERRIDE_RUST_FEED=true .cargo/config" && "${KEEP_REPLACEMENT:-0}" != 1 ]]; then
    sed -i 's|replace-with = "BMP_PublicPackages"|# &|' .cargo/config
fi
EOF
chmod +x "$SCRATCH/bin/"*
mkdir -p "$SCRATCH/public-bin"
for tool in bash cp grep mkdir sed; do
    printf '#!/bin/sh\nexec %s "$@"\n' "$(command -v "$tool")" > "$SCRATCH/public-bin/$tool"
done
cp "$SCRATCH/bin/make" "$SCRATCH/public-bin/make"
chmod +x "$SCRATCH/public-bin/"*
readonly BASH_PATH="$(command -v bash)"
export PATH="$SCRATCH/bin:$PATH"
unset CARGO_REGISTRY_TOKEN CARGO_REGISTRIES_BMP_PUBLICPACKAGES_TOKEN
cases=0

new_case() {
    local name="$1"
    mkdir -p "$SCRATCH/$name/.cargo" "$SCRATCH/$name/scripts/cloud-agent"
    cd "$SCRATCH/$name"
    cp "$SOURCE_ROOT/.cargo/config.toml" .cargo/
    cp "$SOURCE_ROOT/scripts/cloud-agent/configure-cargo.sh" scripts/cloud-agent/
    cp "$SOURCE_ROOT/scripts/cloud-agent/ado-cargo-token.sh" scripts/cloud-agent/
    export HOME="$PWD/home" CARGO_HOME="$PWD/cargo" CALLS="$PWD/calls"
    export ADO_UMI_CLIENT_ID="test-identity"
    unset AZ_EXIT MAKE_EXIT KEEP_REPLACEMENT
    cases=$((cases + 1))
}

reject() {
    if bash scripts/cloud-agent/configure-cargo.sh > output 2>&1; then
        echo "Expected failure in $PWD" >&2
        exit 1
    fi
}

new_case public
export TRIDENT_CARGO_FEED_MODE=public
unset ADO_UMI_CLIENT_ID
rm scripts/cloud-agent/ado-cargo-token.sh
PATH="$SCRATCH/public-bin" "$BASH_PATH" -c '! command -v az'
bash scripts/cloud-agent/configure-cargo.sh --check
test ! -e "$CALLS"
PATH="$SCRATCH/public-bin" "$BASH_PATH" scripts/cloud-agent/configure-cargo.sh
test "$(cat "$CALLS")" = make
! grep -Eq '^[[:space:]]*replace-with[[:space:]]*=' .cargo/config
! grep -q 'cargo:token-from-stdout' .cargo/config
test ! -e "$HOME/.local/bin/trident-ado-cargo-token"

new_case default-public
unset TRIDENT_CARGO_FEED_MODE ADO_UMI_CLIENT_ID
bash scripts/cloud-agent/configure-cargo.sh
test "$(cat "$CALLS")" = make
! grep -Eq '^[[:space:]]*replace-with[[:space:]]*=' .cargo/config

new_case public-stale-config
export TRIDENT_CARGO_FEED_MODE=public
cp .cargo/config.toml .cargo/config
printf '\n[registry]\nglobal-credential-providers = ["cargo:token-from-stdout missing-helper"]\n' >> .cargo/config
bash scripts/cloud-agent/configure-cargo.sh
test "$(cat "$CALLS")" = make
! grep -q 'cargo:token-from-stdout' .cargo/config
! grep -Eq '^[[:space:]]*replace-with[[:space:]]*=' .cargo/config

new_case public-generation-error
export MAKE_EXIT=17
reject
test "$(cat "$CALLS")" = make
test ! -e .cargo/config

new_case public-wrong-source
export KEEP_REPLACEMENT=1
reject
grep -q 'still replaces crates.io' output
test "$(cat "$CALLS")" = make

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

echo "Passed $cases Cargo feed configuration cases; no real authentication or package requests."
