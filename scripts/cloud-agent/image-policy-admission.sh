#!/usr/bin/env bash
set -euo pipefail

admit_mkswap() {
    local phase="$1" files helper mode actual owner expected_context actual_context
    files="$(rpm -q --qf '[%{FILENAMES} %{FILEMODES:octal}\n]' util-linux)" || return $?
    files="$(printf '%s\n' "$files" | awk '$1 ~ /\/mkswap$/')" || return $?
    [[ -n "$files" && "$files" != *$'\n'* ]] || {
        echo 'mkswap-admission: failed (expected one RPM-owned helper)'
        return 1
    }
    read -r helper mode <<< "$files"
    case "$helper" in
        /sbin/mkswap|/usr/sbin/mkswap|/bin/mkswap|/usr/bin/mkswap) ;;
        *) echo 'mkswap-admission: failed (unexpected RPM path)'; return 1 ;;
    esac
    [[ "$mode" =~ ^[0-7]{5,6}$ ]] || return 1
    printf 'mkswap-rpm-path: %s expected-mode: %s\n' "$helper" "$mode"
    test -f "$helper" && test -x "$helper" || {
        echo 'mkswap-admission: failed (helper absent or not executable in build context)'
        return 1
    }
    owner="$(rpm -qf --qf '%{NAME}' "$helper")" || return $?
    test "$owner" = util-linux || return 1
    actual="$(stat -Lc '%a' "$helper")" || return $?
    [[ "$actual" =~ ^[0-7]{3,4}$ ]] || return 1
    test "$((8#$mode & 07777))" = "$((8#$actual))" || return 1
    printf 'mkswap-owner: %s actual-mode: %s\n' "$owner" "$actual"
    readlink -e "$helper" || return $?
    "$helper" --version || return $?
    if [[ "$phase" == final ]]; then
        expected_context="$(matchpathcon -n "$helper")" || return $?
        actual_context="$(stat -Lc '%C' "$helper")" || return $?
        printf 'expected-mkswap-context: %s\nactual-mkswap-context: %s\n' "$expected_context" "$actual_context"
        [[ "$expected_context" =~ ^[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+([:-][a-zA-Z0-9_,.-]+)*$ ]] || return 1
        test "$expected_context" = "$actual_context" || return 1
        matchpathcon -V "$helper" || return $?
    fi
    printf 'mkswap-admission: passed (%s; build context, not runtime access)\n' "$phase"
}

admit_policy() {
    local phase="${1:?Expected policy admission phase}"
    local policy
    policy="$(rpm -q --qf '%{VERSION}-%{RELEASE}' selinux-policy)" || return $?
    printf 'policy-version: %s\n' "$policy"
    if [[ "$phase" == base ]]; then
        semodule -B || return $?
        admit_mkswap "$phase" || return $?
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
        admit_mkswap "$phase" || return $?
    fi
    printf 'policy-admission: passed (%s)\n' "$phase"
}

admit_policy "$@" 2>&1 | sed 's/^/POLICY_DIAG /'
