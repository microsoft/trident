#!/usr/bin/env bash

set -euo pipefail

readonly MODE="${TRIDENT_CARGO_FEED_MODE:-public}"
readonly PROVIDER_PATH="$HOME/.local/bin/trident-ado-cargo-token"

case "$MODE" in
    public)
        ;;
    azure-artifacts)
        : "${ADO_UMI_CLIENT_ID:?ADO_UMI_CLIENT_ID must identify the runner managed identity}"
        ;;
    azure-artifacts-anonymous)
        : "${CARGO_HOME:?Anonymous mode requires an isolated CARGO_HOME}"
        if [[ "$CARGO_HOME" == "$HOME/.cargo" ]]; then
            echo "Anonymous mode must not reuse the default Cargo home" >&2
            exit 1
        fi
        for file in config config.toml credentials credentials.toml; do
            if [[ -e "$CARGO_HOME/$file" ]]; then
                echo "Anonymous mode refuses existing Cargo configuration or credentials" >&2
                exit 1
            fi
        done
        while IFS= read -r variable; do
            if [[ "$variable" =~ ^CARGO_REGISTR(Y|IES_.*)_TOKEN$ ||
                  "$variable" == CARGO_REGISTRY_GLOBAL_CREDENTIAL_PROVIDERS ||
                  "$variable" =~ ^CARGO_REGISTRIES_.*_CREDENTIAL_PROVIDER$ ]]; then
                echo "Anonymous mode refuses Cargo token or credential-provider environment variables" >&2
                exit 1
            fi
        done < <(compgen -e)
        ;;
    *)
        echo "Unknown TRIDENT_CARGO_FEED_MODE: $MODE" >&2
        exit 2
        ;;
esac

if [[ "${1:-}" == "--check" && $# == 1 ]]; then
    exit 0
fi
if [[ $# != 0 ]]; then
    echo "Usage: scripts/cloud-agent/configure-cargo.sh [--check]" >&2
    exit 2
fi

if [[ "$MODE" == azure-artifacts ]]; then
    az login --identity --client-id "$ADO_UMI_CLIENT_ID" --allow-no-subscriptions >/dev/null
    install -D -m 0755 scripts/cloud-agent/ado-cargo-token.sh "$PROVIDER_PATH"
fi

override_feed=false
if [[ "$MODE" == public ]]; then
    override_feed=true
fi
make -B "OVERRIDE_RUST_FEED=$override_feed" .cargo/config
if [[ "$MODE" == public ]]; then
    if grep -Eq '^[[:space:]]*replace-with[[:space:]]*=' .cargo/config; then
        echo "Generated public Cargo configuration still replaces crates.io" >&2
        exit 1
    fi
elif ! grep -Eq '^[[:space:]]*replace-with[[:space:]]*=[[:space:]]*"BMP_PublicPackages"' .cargo/config; then
    echo "Generated Cargo configuration is missing the required Azure Artifacts replacement" >&2
    exit 1
fi
if [[ "$MODE" == azure-artifacts ]]; then
    printf '\n[registry]\nglobal-credential-providers = ["cargo:token-from-stdout %s"]\n' \
        "$PROVIDER_PATH" >> .cargo/config
fi
printf 'Cargo feed mode: %s\n' "$MODE"
