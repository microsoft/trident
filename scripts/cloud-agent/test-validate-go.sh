#!/usr/bin/env bash

set -euo pipefail

readonly SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT

mkdir -p "$SCRATCH/bin"
cat > "$SCRATCH/bin/go" <<'EOF'
#!/usr/bin/env bash
module="${PWD##*/}"
printf '%s %s\n' "$module" "$*" >> "$CALLS"
case "$1" in
    generate) exit "${GENERATE_EXIT:-0}" ;;
    test)
        if [[ "$module" == tools ]]; then
            result="${TOOLS_EXIT:-0}"
        else
            result="${INSTALLER_EXIT:-0}"
        fi
        action=pass
        if [[ "$result" != 0 ]]; then action=fail; fi
        printf '{"Action":"%s","Package":"%s","Test":"TestMock"}\n' "$action" "$module"
        exit "$result"
        ;;
    *) exit 2 ;;
esac
EOF
chmod +x "$SCRATCH/bin/go"
export PATH="$SCRATCH/bin:$PATH"

run_case() {
    local name="$1" tools_exit="$2" installer_exit="$3" generate_exit="$4" expected="$5"
    mkdir -p "$SCRATCH/$name/scripts/cloud-agent" "$SCRATCH/$name/tools/installer"
    cp "$SOURCE_ROOT/scripts/cloud-agent/validate.sh" "$SCRATCH/$name/scripts/cloud-agent/"
    cd "$SCRATCH/$name"
    export CALLS="$PWD/calls" TRIDENT_GO_RESULTS_DIR="$PWD/results"
    export TOOLS_EXIT="$tools_exit" INSTALLER_EXIT="$installer_exit" GENERATE_EXIT="$generate_exit"
    local actual=0
    bash scripts/cloud-agent/validate.sh go > output 2>&1 || actual=$?
    if [[ "$actual" != "$expected" ]]; then
        cat output >&2
        echo "$name: expected exit $expected, got $actual" >&2
        exit 1
    fi
    grep -q '^installer test -json -mod=readonly -vet=off ./...$' "$CALLS"
    test -s "$TRIDENT_GO_RESULTS_DIR/installer.jsonl"
    if [[ "$generate_exit" == 0 ]]; then
        grep -q '^tools test -json -mod=readonly ./...$' "$CALLS"
        test -s "$TRIDENT_GO_RESULTS_DIR/tools.jsonl"
    else
        ! grep -q '^tools test ' "$CALLS"
        test ! -e "$TRIDENT_GO_RESULTS_DIR/tools.jsonl"
    fi
}

run_case both-pass 0 0 0 0
run_case tools-fail 17 0 0 1
run_case installer-fail 0 17 0 1
run_case tools-generation-fail 0 0 17 1
echo "Passed 4 Go-module recording cases; no real Go commands executed."
