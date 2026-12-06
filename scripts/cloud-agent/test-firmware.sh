#!/usr/bin/env bash
set -euo pipefail

readonly SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly SCRATCH="$(mktemp -d)"
trap 'rm -rf -- "$SCRATCH"' EXIT
mkdir -p "$SCRATCH/bin"
printf 'test NVRAM\n' > "$SCRATCH/template"
export TEMPLATE_SOURCE="$SCRATCH/template"
cat > "$SCRATCH/bin/sudo" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$CALLS"
test "$1" = -n
shift
case "$1" in
    python3) printf '%s\n' "${FIRMWARE_VERSION:-26.2}" ;;
    sh) printf '%s\n' "$MOCK_EXECUTABLE" ;;
    virt-fw-vars)
        shift
        if [[ "$1" == --help ]]; then
            if [[ "${HELP_EXIT:-0}" != 0 ]]; then exit "$HELP_EXIT"; fi
            printf '%s\n' "--inplace --set-boot-uri ${HELP_FLAGS:---set-true}"
        else
            test "$1" = --inplace
            if [[ "${INIT_EXIT:-0}" != 0 ]]; then exit "$INIT_EXIT"; fi
            test "$3" = --set-boot-uri
            test "$4" = http://192.0.2.1/trident-firmware-smoke
            test "$5" = --set-true
            test "$6" = SecureBootEnable
            if [[ "${NO_MUTATION:-0}" != 1 ]]; then printf 'initialized\n' >> "$2"; fi
        fi
        ;;
    *) exit 2 ;;
esac
EOF
cat > "$SCRATCH/bin/cp" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
test "$1" = --
test "$2" = /usr/share/OVMF/OVMF_VARS_4M.ms.fd
exec /bin/cp -- "$TEMPLATE_SOURCE" "$3"
EOF
cat > "$SCRATCH/bin/stat" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
test "$1" = -c
test "$2" = %u
printf '%s\n' "${EXECUTABLE_UID:-0}"
EOF
chmod +x "$SCRATCH/bin/sudo" "$SCRATCH/bin/cp" "$SCRATCH/bin/stat"
export MOCK_EXECUTABLE="$SCRATCH/bin/sudo"
export PATH="$SCRATCH/bin:$PATH"

run_case() {
    local name="$1" expected="$2"
    shift 2
    mkdir -p "$SCRATCH/$name/data"
    local actual=0
    env CALLS="$SCRATCH/$name/calls" FUNCTIONAL_DATA_DIR="$SCRATCH/$name/data" \
        "$@" bash "$SOURCE_ROOT/scripts/cloud-agent/check-firmware.sh" \
        > "$SCRATCH/$name/output" 2>&1 || actual=$?
    if [[ "$actual" != "$expected" ]]; then
        cat "$SCRATCH/$name/output" >&2
        echo "$name: expected exit $expected, got $actual" >&2
        exit 1
    fi
    test -z "$(find "$SCRATCH/$name/data" -mindepth 1 -print -quit)"
}

run_case passed 0
grep -q -- '-n virt-fw-vars --inplace' "$SCRATCH/passed/calls"
run_case wrong-version 1 FIRMWARE_VERSION=26.4
! grep -q -- '-n virt-fw-vars --inplace' "$SCRATCH/wrong-version/calls"
run_case user-owned-executable 1 EXECUTABLE_UID=1000
run_case missing-privileged-cli 127 HELP_EXIT=127
run_case incompatible-help 1 HELP_FLAGS=--wrong
run_case initialization-failure 42 INIT_EXIT=42
run_case no-mutation 1 NO_MUTATION=1
echo "Passed 7 firmware preflight contracts; no privileged commands or real firmware tool executed."
