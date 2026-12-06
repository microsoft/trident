#!/usr/bin/env bash
set -euo pipefail

known_mkswap_path() {
    case "$1" in
        /sbin/mkswap|/usr/sbin/mkswap|/bin/mkswap|/usr/bin/mkswap) return 0 ;;
        *) return 1 ;;
    esac
}

observe_mkswap_records() {
    local files="$1" count=0 index=0 path mode extra owner canonical identity
    local package_version unique=0 status
    local -A identities=()
    if [[ -n "$files" ]]; then
        count="$(printf '%s\n' "$files" | awk 'END { print NR }')" || return $?
    fi
    printf 'mkswap-rpm-helper-count: %s record-limit: 4\n' "$count"
    if [[ -n "$files" ]]; then
        while read -r path mode extra; do
            index=$((index + 1))
            [[ "$index" -le 4 ]] || break
            if known_mkswap_path "$path" && [[ "$mode" =~ ^[0-7]{5,6}$ && -z "$extra" ]]; then
                printf 'mkswap-rpm-match: path=%s expected-mode=%s\n' "$path" "$mode"
            else
                printf 'mkswap-rpm-match: redacted=unsupported-record\n'
            fi
        done <<< "$files"
    fi
    package_version="$(rpm -q --qf '%{VERSION}-%{RELEASE}.%{ARCH}' util-linux 2>/dev/null)" || {
        status=$?
        printf 'mkswap-rpm-package-version: query-failed exit=%s\n' "$status"
        return "$status"
    }
    if [[ "$package_version" =~ ^[a-zA-Z0-9_.+-]{1,128}$ ]]; then
        printf 'mkswap-rpm-package-version: %s\n' "$package_version"
    else
        echo 'mkswap-rpm-package-version: redacted=unexpected-record'
    fi
    for path in /sbin/mkswap /usr/sbin/mkswap /bin/mkswap /usr/bin/mkswap; do
        if [[ ! -e "$path" && ! -L "$path" ]]; then
            printf 'mkswap-alias: path=%s state=absent\n' "$path"
            continue
        fi
        canonical="$(readlink -e "$path" 2>/dev/null)" || {
            status=$?
            printf 'mkswap-alias: path=%s state=unresolved exit=%s\n' "$path" "$status"
            return "$status"
        }
        [[ -f "$path" ]] || {
            printf 'mkswap-alias: path=%s state=non-regular\n' "$path"
            return 1
        }
        identity="$(stat -Lc '%d:%i:%a' "$path" 2>/dev/null)" || {
            status=$?
            printf 'mkswap-alias: path=%s state=stat-failed exit=%s\n' "$path" "$status"
            return "$status"
        }
        owner="$(rpm -qf --qf '%{NAME}' "$path" 2>/dev/null)" || {
            status=$?
            printf 'mkswap-alias: path=%s state=owner-query-failed exit=%s\n' "$path" "$status"
            return "$status"
        }
        [[ "$identity" =~ ^[0-9]{1,20}:[0-9]{1,20}:[0-7]{3,4}$ && "$owner" =~ ^[a-zA-Z0-9_.+-]{1,64}$ ]] || {
            printf 'mkswap-alias: path=%s state=redacted-invalid-metadata\n' "$path"
            return 1
        }
        if [[ -z "${identities["${identity%:*}:$owner"]:-}" ]]; then
            identities["${identity%:*}:$owner"]=1
            unique=$((unique + 1))
        fi
        known_mkswap_path "$canonical" || canonical=redacted-unexpected-target
        printf 'mkswap-alias: path=%s canonical=%s device-inode-mode=%s owner=%s\n' "$path" "$canonical" "$identity" "$owner"
    done
    printf 'mkswap-present-file-owner-identities: %s\n' "$unique"
}

admit_mkswap() {
    local phase="$1" files completion helper mode actual owner expected_context actual_context
    files="$(rpm -q --qf '[%{FILENAMES} %{FILEMODES:octal}\n]' util-linux)" || return $?
    files="$(printf '%s\n' "$files" | awk '$1 ~ /\/mkswap$/')" || return $?
    completion="$(printf '%s\n' "$files" | awk '$1 == "/usr/share/bash-completion/completions/mkswap"')" || return $?
    if [[ -n "$completion" ]]; then
        [[ "$completion" == '/usr/share/bash-completion/completions/mkswap 100644' ]] || {
            echo 'mkswap-admission: failed (unexpected completion file mode or query shape)'
            return 1
        }
        echo 'mkswap-rpm-data: bash-completion regular-mode=100644 excluded-from-helper-count'
        files="$(printf '%s\n' "$files" | awk '$1 != "/usr/share/bash-completion/completions/mkswap"')" || return $?
    fi
    [[ -n "$files" && "$files" != *$'\n'* ]] || {
        if observe_mkswap_records "$files"; then
            echo 'mkswap-record-observation: complete'
        else
            echo 'mkswap-record-observation: failed'
        fi
        echo 'mkswap-admission: failed (expected one RPM-owned helper)'
        return 1
    }
    read -r helper mode <<< "$files"
    known_mkswap_path "$helper" || {
        echo 'mkswap-admission: failed (unexpected RPM path)'
        return 1
    }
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
