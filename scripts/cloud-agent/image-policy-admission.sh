#!/usr/bin/env bash
set -euo pipefail

admit_policy() {
    local phase="${1:?Expected policy admission phase}"
    local policy
    policy="$(rpm -q --qf '%{VERSION}-%{RELEASE}' selinux-policy)" || return $?
    printf 'policy-version: %s\n' "$policy"
    if [[ "$phase" == base ]]; then
        semodule -B || return $?
        echo 'policy-admission: passed (base)'
        return
    fi
    [[ "$phase" == candidate || "$phase" == final ]] || return 1
    test "$policy" = "${2:?Expected base policy version}" || return 1
    test "$(rpm -q --qf '%{VERSION}-%{RELEASE}' trident-selinux)" = \
        "${3:?Expected candidate module version}" || return 1
    if [[ "$phase" == candidate ]]; then
        semodule -i /usr/share/selinux/packages/targeted/trident.pp.bz2 || return $?
        semodule -B || return $?
    fi
    local modules expected
    modules="$(semodule -l)" || return $?
    printf '%s\n' "$modules" | awk '$1 == "trident" { found++ } END { exit found != 1 }' || return $?
    expected="$(matchpathcon -n /usr/bin/trident)" || return $?
    test "$expected" = 'system_u:object_r:trident_exec_t:s0' || return 1
    printf 'expected-executable-context: %s\n' "$expected"
    if [[ "$phase" == final ]]; then
        matchpathcon -V /usr/bin/trident || return $?
        ls -lZ /usr/bin/trident || return $?
    fi
    printf 'policy-admission: passed (%s)\n' "$phase"
}

admit_policy "$@" 2>&1 | sed 's/^/POLICY_DIAG /'
