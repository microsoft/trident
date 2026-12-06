#!/usr/bin/env bash
set -euo pipefail

if [[ $# == 0 ]]; then
    if /usr/bin/bash "$0" --fixture; then
        echo 'formatter-contract-result: {"status":"passed","exitCode":0,"scope":"formatter-only-injected-decisions"}'
    else
        status=$?
        printf 'formatter-contract-result: {"status":"not-qualified","exitCode":%s,"scope":"formatter-only-injected-decisions"}\n' "$status"
    fi
    # The optional fixture reports its failure; it is not a product prerequisite.
    exit 0
fi
[[ $# == 1 && "$1" == --fixture ]] || exit 2

readonly shim=/var/tmp/trident-formatter-fixture.so
readonly diagnostic=/var/tmp/trident-formatter-diagnostics.sh
[[ "${LD_PRELOAD+x}" != x && "${TRIDENT_FORMATTER_FIXTURE_ROOT+x}" != x &&
   "${TRIDENT_FORMATTER_FIXTURE_CASE+x}" != x ]] || {
    echo 'formatter-contract: blocked (inherited injection environment)'
    exit 1
}
[[ -f "$shim" && ! -L "$shim" && -f "$diagnostic" && ! -L "$diagnostic" &&
   "$(stat -c %u "$shim")" == 0 && "$(stat -c %u "$diagnostic")" == 0 ]] || {
    echo 'formatter-contract: blocked (unqualified fixture files)'
    exit 1
}
directory=""
cleanup() {
    if [[ -n "$directory" ]]; then rm -r -- "$directory"; fi
    rm -- "$shim" "$diagnostic"
}
trap cleanup EXIT
utility="$(readlink -f "$(command -v compute_av)")"
library="$(readlink -f /usr/lib64/libselinux.so.1)"
[[ -f "$utility" && -x "$utility" && -f "$library" ]] || exit 1
[[ "$(rpm -q libselinux libselinux-utils)" == $'libselinux-3.6-4.azl3.x86_64\nlibselinux-utils-3.6-4.azl3.x86_64' ]] || {
    echo 'formatter-contract: blocked (unsupported installed package ABI)'
    exit 1
}
[[ "$(rpm -qf "$utility")" == libselinux-utils-3.6-4.azl3.x86_64 &&
   "$(rpm -qf "$library")" == libselinux-3.6-4.azl3.x86_64 ]] || exit 1
for file in "$utility" "$library" "$shim"; do
    header="$(od -An -tx1 -N20 "$file" | tr -d ' \n')"
    [[ "$header" == 7f454c4602010100000000000000000003003e00 ||
       ( "$file" == "$utility" && "$header" == 7f454c4602010100000000000000000002003e00 ) ]] || {
        echo 'formatter-contract: blocked (unsupported ELF64 x86_64 ABI)'
        exit 1
    }
done
before="$(sha256sum "$utility" "$library" "$shim" "$diagnostic")"
printf 'formatter-contract-input-sha256:\n%s\n' "$before"
candidate_directory="$(mktemp -d /var/tmp/trident-formatter.XXXXXXXX)"
[[ "$candidate_directory" =~ ^/var/tmp/trident-formatter\.[a-zA-Z0-9]{8}$ &&
   ! -L "$candidate_directory" &&
   "$(stat -c '%u:%a' "$candidate_directory")" == 0:700 ]] || exit 1
directory="$candidate_directory"
mkdir -p "$directory/class/file/perms"
printf '6\n' > "$directory/class/file/index"
printf '1\n' > "$directory/class/file/perms/read"
printf '2\n' > "$directory/class/file/perms/write"
# Load functions without executing the installer's dispatcher.
sed '/^case "${1:-}" in/,$d' "$diagnostic" > "$directory/functions.sh"
source "$directory/functions.sh"
fixture_access() {
    helper_access fixture "$1" "$2" "$3" formatter-fixture \
        env LD_PRELOAD="$shim" TRIDENT_FORMATTER_FIXTURE_ROOT="$directory" \
        TRIDENT_FORMATTER_FIXTURE_CASE="$mode" "$utility"
}
source_context=system_u:system_r:trident_t:s0
target_context=system_u:object_r:fsadm_exec_t:s0
for mode in allow zero auxiliary unknown-bit error; do
    if output="$(fixture_access "$source_context" "$target_context" file)"; then
        status=0
    else
        status=$?
    fi
    printf 'formatter-contract-case: %s\n%s\n' "$mode" "$output"
    case "$mode" in
        allow)
            [[ "$status" == 0 && "$output" == *'allowed={ read write }'* ]] || exit 1 ;;
        auxiliary)
            [[ "$status" == 0 && "$output" == *'allowed={ read write }'* &&
               "$output" == *'header=decided= shape=null value=null'* &&
               "$output" == *'header=auditallow= shape=permission-set value={ read }'* &&
               "$output" == *'header=auditdeny shape=null value=null'* &&
               "$output" == *'lines=4 '* ]] || exit 1 ;;
        zero)
            [[ "$status" == 0 && "$output" == *'header=allowed= shape=null value=null'* &&
               "$output" == *'allowed={ }'* ]] || exit 1 ;;
        unknown-bit)
            [[ "$status" != 0 && "$output" == *'shape=unsupported-hex'* &&
               "$output" == *'query-status=0 filter-status=2'* ]] || exit 1 ;;
        error)
            [[ "$status" != 0 &&
               "$output" == *'query-status=3 filter-status=2'* ]] || exit 1 ;;
    esac
done
mode=zero
if output="$(helper_access fixture "$source_context" "$target_context" file formatter-capture \
    env LD_PRELOAD="$shim" TRIDENT_FORMATTER_FIXTURE_ROOT="$directory" \
    TRIDENT_FORMATTER_FIXTURE_CASE="$mode" "$utility")"; then
    echo 'formatter-contract: failed (capture-only null accepted)'
    exit 1
fi
[[ "$output" == *'header=allowed= shape=null value=null'* &&
   "$output" == *'query-status=0 filter-status=2'* &&
   "$output" != *'allowed={ }'* ]] || exit 1
printf 'formatter-contract-capture-only-null:\n%s\n' "$output"
mode=allow
for invalid in source target class; do
    source="$source_context" target="$target_context" class=file
    case "$invalid" in
        source) source=system_u:system_r:unsupported_t:s0; expected=4 ;;
        target) target=system_u:object_r:unsupported_t:s0; expected=5 ;;
        class) class=unsupported; expected=2 ;;
    esac
    if output="$(fixture_access "$source" "$target" "$class")"; then
        echo 'formatter-contract: failed (unsupported input accepted)'
        exit 1
    fi
    printf 'formatter-contract-invalid: %s\n%s\n' "$invalid" "$output"
    [[ "$output" == *"query-status=$expected filter-status=2"* ]] || exit 1
done
[[ "$(sha256sum "$utility" "$library" "$shim" "$diagnostic")" == "$before" ]] || exit 1
printf 'formatter-contract: passed (installed formatter; injected API decisions; not loaded-policy evidence)\n'
