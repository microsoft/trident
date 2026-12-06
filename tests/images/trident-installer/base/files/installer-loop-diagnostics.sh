#!/usr/bin/env bash
set -euo pipefail

report_command() {
    local status=0
    printf 'command:'
    printf ' %q' "$@"
    printf '\n'
    "$@" || status=$?
    printf 'command-status: %s\n' "$status"
}

inspect_installer() {
    printf 'phase: %s\n' "$1"
    report_command uname -r
    report_command rpm -q kernel util-linux systemd selinux-policy trident-selinux audit libselinux-utils
    report_command ls -lZ /sbin/mkswap /usr/sbin/mkswap /bin/mkswap /usr/bin/mkswap
    report_command rpm -qf /sbin/mkswap /usr/sbin/mkswap /bin/mkswap /usr/bin/mkswap
    report_command cat /proc/self/attr/current
    report_command getenforce
    report_command ls -ldZ /dev /dev/loop-control /var/tmp
    report_command ls -lZ /dev/loop*
    report_command ls -ld "/lib/modules/$(uname -r)"
    report_command modinfo -k "$(uname -r)" loop
    report_command losetup --list --output NAME,MAJ:MIN,BACK-FILE
    report_command systemctl show trident-install.service \
        -p DevicePolicy -p DeviceAllow -p PrivateDevices -p ExecMainPID \
        -p Result -p SELinuxContext
}

preflight() {
    inspect_installer pre
    trap 'printf "preflight-exit: %s\n" "$?"' EXIT
    test "$(getenforce)" = Enforcing || return 1
    local modules
    modules="$(semodule -l)" || return $?
    printf '%s\n' "$modules" | awk '$1 == "trident" { found++ } END { exit found != 1 }' || return $?
    test "$(matchpathcon -n /usr/bin/trident)" = 'system_u:object_r:trident_exec_t:s0' || return 1
    matchpathcon -V /usr/bin/trident || return $?
    ls -lZ /usr/bin/trident || return $?
    echo 'preflight-result: passed (read-only installer policy and executable checks)'
}

process_start() {
    local pid="$1" stat
    local -a fields
    IFS= read -r stat < "/proc/$pid/stat" || return 1
    # The parenthesized comm field can contain spaces and closing parentheses.
    read -r -a fields <<< "${stat##*) }"
    [[ "${fields[19]:-}" =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "${fields[19]}"
}

process_path() {
    # Stream only the allowlisted PATH value; never print other environment entries.
    awk -v RS='\0' '
        {
            bytes += length($0) + 1
            if (bytes > 65536) { failed=1; exit 1 }
            if (index($0, "PATH=") != 1) next
            value=substr($0, 6)
            if (length(value) > 1024) { failed=1; exit 1 }
            count=split(value, dirs, ":")
            for (i=1; i<=count; i++)
                if (dirs[i] !~ /^\/(usr\/local\/|usr\/)?s?bin$/) {
                    failed=1; exit 1
                }
            found=1
            print value == "" ? "empty" : value
            exit
        }
        END { if (!failed && !found) print "unset" }
    ' "/proc/$1/environ"
}

helper_file() {
    local name="$1" path="$2" identity actual expected canonical status
    canonical="$(readlink -f "$path" 2>/dev/null)" || {
        printf 'LOOP_DIAG helper-file: failed name=%s reason=canonical-unavailable\n' "$name"
        return 1
    }
    [[ "$canonical" == "$path" ]] || {
        printf 'LOOP_DIAG helper-file: failed name=%s reason=noncanonical\n' "$name"
        return 1
    }
    identity="$(stat -Lc '%d %i %a' "$path" 2>/dev/null)" || {
        status=$?
        printf 'LOOP_DIAG helper-file: failed name=%s stat-status=%s\n' "$name" "$status"
        return 1
    }
    actual="$(stat -Lc '%C' "$path" 2>/dev/null)" || {
        printf 'LOOP_DIAG helper-file: failed name=%s reason=context-unavailable\n' "$name"
        return 1
    }
    expected="$(matchpathcon -n "$path" 2>/dev/null)" || {
        printf 'LOOP_DIAG helper-file: failed name=%s reason=expected-context-unavailable\n' "$name"
        return 1
    }
    [[ "$identity" =~ ^[0-9]+\ [1-9][0-9]*\ [0-7]{3,4}$ &&
       ${#actual} -le 128 && ${#expected} -le 128 &&
       "$actual" =~ ^[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+([:-][a-zA-Z0-9_,.-]+)*$ &&
       "$expected" =~ ^[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+([:-][a-zA-Z0-9_,.-]+)*$ ]] || {
        printf 'LOOP_DIAG helper-file: failed name=%s reason=invalid-metadata\n' "$name"
        return 1
    }
    printf 'LOOP_DIAG helper-file: name=%s path=%s identity=%s actual=%s expected=%s\n' \
        "$name" "$path" "$identity" "$actual" "$expected"
    [[ "$(stat -Lc '%d %i %a' "$path" 2>/dev/null)" == "$identity" &&
       "$(stat -Lc '%C' "$path" 2>/dev/null)" == "$actual" &&
       "$actual" == "$expected" && -f "$path" && -x "$path" ]] || {
        printf 'LOOP_DIAG helper-file: failed name=%s reason=changed-or-invalid-file\n' "$name"
        return 1
    }
}

helper_query() {
    local status=0 stderr_pid stderr_fd
    # Publish only the presence of stderr, never its potentially sensitive contents.
    exec {stderr_fd}> >(wc -c | awk '$1 > 0 { print "unexpected-query-stderr" }') || return 125
    stderr_pid=$!
    "$@" 2>&"$stderr_fd" || status=$?
    exec {stderr_fd}>&- || return 125
    wait "$stderr_pid" || return 125
    return "$status"
}

query_contract() {
    local scope="${1:-installed}" output status code
    case "$scope" in
        stock|installed) ;;
        *) echo 'query-contract: expected stock or installed scope'; return 2 ;;
    esac
    printf 'query-contract-scope: %s\n' "$scope"
    printf 'query-contract-bash: %s\n' "$BASH_VERSION"
    rpm -q bash coreutils || return $?
    for code in 0 1 2; do
        if output="$(
            status=0
            helper_query timeout 2s /usr/bin/bash -c 'exit "$1"' fixture "$code" || status=$?
            printf '.'
            exit "$status"
        )"; then
            status=0
        else
            status=$?
        fi
        [[ "$status" == "$code" && "$output" == . ]] || {
            printf 'query-contract: failed expected=%s actual=%s (external empty-output fixture)\n' "$code" "$status"
            return 1
        }
    done
    if output="$(helper_query timeout 2s /usr/bin/bash -c '
        for ((i=0; i<10000; i++)); do
            printf "contract-diagnostic\n" >&2 || exit 99
        done
        exit 7
    ')"; then
        status=0
    else
        status=$?
    fi
    [[ "$status" == 7 && "$output" == unexpected-query-stderr ]] || {
        printf 'query-contract: failed expected=7 actual=%s (external multiwrite fixture)\n' "$status"
        return 1
    }
    echo 'query-contract-shell: passed (external 0/1/2/7 fixtures)'
    if [[ "$scope" == installed ]]; then
        rpm -q audit libselinux-utils || return $?
        if output="$(
            status=0
            helper_query timeout 2s ausearch --input /dev/null --raw -c mkswap -m AVC,USER_AVC -ts recent || status=$?
            printf '.'
            exit "$status"
        )"; then
            status=0
        else
            status=$?
        fi
        [[ "$status" == 1 && "$output" == . ]] || {
            printf 'query-contract: failed expected=1 actual=%s (ausearch controlled empty input)\n' "$status"
            return 1
        }
        echo 'query-contract-audit: passed (ausearch --input /dev/null --raw -c mkswap -m AVC,USER_AVC -ts recent; empty/exit1)'
    else
        echo 'query-contract-audit: not-run (stock scope; required at installed boundary)'
    fi
    printf 'query-contract: passed scope=%s (not guest audit absence or policy proof)\n' "$scope"
}

helper_access() {
    local name="$1" source="$2" target="$3" class="$4" scope="${5:-loaded-kernel}"
    local -a statuses
    local -a query=(compute_av)
    case "$scope" in
        loaded-kernel) [[ $# -le 5 ]] || return 1 ;;
        formatter-fixture|formatter-capture) [[ $# -gt 5 ]] || return 1; query=("${@:6}") ;;
        *) return 1 ;;
    esac
    [[ ${#source} -le 128 && ${#target} -le 128 &&
       "$source" =~ ^[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+([:-][a-zA-Z0-9_,.-]+)*$ &&
       "$target" =~ ^[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+([:-][a-zA-Z0-9_,.-]+)*$ ]] || {
        printf 'LOOP_DIAG helper-access-status: failed name=%s reason=invalid-context\n' "$name"
        return 1
    }
    if LC_ALL=C helper_query timeout 2s "${query[@]}" "$source" "$target" "$class" |
        awk -v name="$name" -v scope="$scope" '
            {
                bytes+=length($0)+1
                if (bytes > 4096 || NR > 4) { failed=1; next }
                header="unknown"; shape="unsupported"; value=""
                if ($0 ~ /^(allowed=|decided=|auditallow=|auditdeny)[[:space:]]/) {
                    header=$0
                    sub(/[[:space:]].*$/, "", header)
                    value=$0
                    sub(/^[^[:space:]]+[[:space:]]*/, "", value)
                    sub(/[[:space:]]*$/, "", value)
                    if (value == "null") {
                        shape="null"
                    } else if (value ~ /^\{[[:space:]a-z_]*\}$/) {
                        shape="permission-set"
                    } else if (value ~ /^\{[[:space:]a-z_0-9x]*\}$/ && value ~ /0x[0-9a-f]+/) {
                        shape="unsupported-hex"
                    }
                }
                safe_value=(shape == "null" || shape == "permission-set" ? value : "not-retained")
                if (shape == "unsupported-hex" && match(value, /0x[0-9a-f]+/)) {
                    hex=substr(value, RSTART, RLENGTH)
                    if (length(hex) <= 10) safe_value="unknown-bits:" hex
                }
                if ($0 == "unexpected-query-stderr") shape="query-stderr-marker"
                print "LOOP_DIAG helper-access-raw: name=" name " line=" NR " bytes=" length($0) " header=" header " shape=" shape " value=" safe_value
                if (shape != "null" && shape != "permission-set") { failed=1; next }
                if (shape == "null" && scope != "formatter-fixture") { failed=1; next }
                if (seen[header]++) { failed=1; next }
                if (header == "allowed=") {
                    allowed++
                    result=(shape == "null" ? "{ }" : value)
                    print "LOOP_DIAG helper-access: name=" name " allowed=" result
                }
            }
            END {
                print "LOOP_DIAG helper-access-raw-summary: name=" name " lines=" NR " bytes=" bytes " bounded=" (bytes <= 4096 && NR <= 4 ? "true" : "false")
                if (failed || allowed != 1) exit 2
            }
        '; then
        statuses=("${PIPESTATUS[@]}")
    else
        statuses=("${PIPESTATUS[@]}")
    fi
    printf 'LOOP_DIAG helper-access-status: name=%s query-status=%s filter-status=%s source=%s target=%s class=%s scope=%s\n' \
        "$name" "${statuses[0]}" "${statuses[1]}" "$source" "$target" "$class" "$scope"
    [[ "${statuses[0]}" == 0 && "${statuses[1]}" == 0 ]]
}

helper_policy() {
    local parent="$1" context="$2" expected mkswap loop status valid=0
    local scope="${3:-observed}"
    [[ "$scope" == observed || "$scope" == computed ]] || {
        echo 'LOOP_DIAG helper-transition: failed reason=unsupported-observation-scope'
        return 2
    }
    expected="$(helper_query timeout 2s selinuxexeccon /usr/bin/systemd-repart "$parent")" || {
        status=$?
        printf 'LOOP_DIAG helper-transition: failed query-status=%s\n' "$status"
        return 1
    }
    [[ ${#expected} -le 128 &&
       "$expected" =~ ^[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+([:-][a-zA-Z0-9_,.-]+)*$ ]] || {
        echo 'LOOP_DIAG helper-transition: failed reason=invalid-query-output'
        return 1
    }
    if [[ "$scope" == computed ]]; then
        printf 'LOOP_DIAG helper-expected-transition: source=%s expected=%s scope=loaded-kernel\n' \
            "$parent" "$expected"
        context="$expected"
    else
        printf 'LOOP_DIAG helper-transition: expected=%s actual=%s scope=loaded-kernel\n' \
            "$expected" "$context"
        [[ "$expected" == "$context" ]] || valid=1
    fi
    mkswap="$(stat -Lc '%C' /usr/sbin/mkswap 2>/dev/null)" || return 1
    loop="$(stat -Lc '%C' /dev/loop-control 2>/dev/null)" || return 1
    [[ "$mkswap" =~ ^[a-zA-Z0-9_:,.-]+$ && "$loop" =~ ^[a-zA-Z0-9_:,.-]+$ ]] || return 1
    helper_access mkswap "$context" "$mkswap" file || valid=1
    helper_access loop-control "$context" "$loop" chr_file || valid=1
    return "$valid"
}

observe_repart() {
    # Dynamic scope keeps the failure category local to this one observation.
    local repart_reason=not-seen
    if sample_repart "$@"; then
        return 0
    fi
    printf 'LOOP_DIAG helper-repart-failure: reason=%s\n' "$repart_reason"
    return 1
}

sample_repart() {
    local pid="$1" start="$2" attempt children child executable current context path
    local stat parent child_start parent_path parent_context main_pid valid child_file
    local -r observation_seconds=60
    local deadline=$((SECONDS+observation_seconds))
    local -a fields
    for ((attempt=0; attempt<3000; attempt++)); do
        ((SECONDS < deadline)) || return 1
        repart_reason=parent-exited
        current="$(process_start "$pid")" || return 1
        [[ "$current" == "$start" ]] || { repart_reason=raced; return 1; }
        repart_reason=not-seen
        for children in /proc/"$pid"/task/[0-9]*/children; do
            # A non-target thread may finish while the owned task list is scanned.
            children="$(cat "$children" 2>/dev/null)" || continue
            for child in $children; do
                executable="$(readlink "/proc/$child/exe" 2>/dev/null)" || continue
                [[ "$executable" == /usr/bin/systemd-repart ]] || continue
                repart_reason=raced
                IFS= read -r stat < "/proc/$child/stat" || return 1
                read -r -a fields <<< "${stat##*) }"
                parent="${fields[1]:-}"
                child_start="${fields[19]:-}"
                [[ "$parent" == "$pid" && "$child_start" =~ ^[0-9]+$ ]] || return 1
                context="$(tr -d '\000' < "/proc/$child/attr/current")" || return 1
                [[ "$context" =~ ^[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:[a-zA-Z0-9_]+:s[0-9]+([:-][a-zA-Z0-9_,.-]+)*$ ]] || return 1
                path="$(process_path "$child")" || return 1
                parent_path="$(process_path "$pid")" || return 1
                parent_context="$(tr -d '\000' < "/proc/$pid/attr/current")" || return 1
                [[ "$parent_context" == system_u:system_r:trident_t:s0 ]] || return 1
                child_file="$(stat -Lc '%d %i' "/proc/$child/exe" 2>/dev/null)" || return 1
                [[ "$child_file" == "$(stat -Lc '%d %i' /usr/bin/systemd-repart 2>/dev/null)" ]] || return 1
                main_pid="$(timeout 1s systemctl show trident-install.service -p ExecMainPID --value)" || return 1
                executable="$(readlink "/proc/$child/exe" 2>/dev/null)" || return 1
                current="$(process_start "$child")" || return 1
                [[ "$current" == "$child_start" && "$executable" == /usr/bin/systemd-repart ]] || return 1
                IFS= read -r stat < "/proc/$child/stat" || return 1
                read -r -a fields <<< "${stat##*) }"
                [[ "${fields[1]:-}" == "$pid" && "${fields[19]:-}" == "$child_start" ]] || return 1
                current="$(process_start "$pid")" || return 1
                executable="$(readlink "/proc/$pid/exe" 2>/dev/null)" || return 1
                [[ "$current" == "$start" && "$main_pid" == "$pid" && "$executable" == /usr/bin/trident ]] || return 1
                printf 'LOOP_DIAG helper-trident-path: pid: %s start-time: %s value: %s\n' "$pid" "$start" "$parent_path"
                printf 'LOOP_DIAG helper-repart: pid: %s start-time: %s parent-pid: %s parent-start: %s context: %s\n' \
                    "$child" "$child_start" "$pid" "$start" "$context"
                printf 'LOOP_DIAG helper-repart-path: pid: %s start-time: %s value: %s\n' "$child" "$child_start" "$path"
                printf 'LOOP_DIAG helper-exe-file: pid=%s start=%s identity=%s\n' "$child" "$child_start" "$child_file"
                # Query after the identity sample so a short-lived helper is not held open or substituted.
                valid=0
                repart_reason=query-failed
                helper_file repart /usr/bin/systemd-repart || valid=1
                helper_file mkswap /usr/sbin/mkswap || valid=1
                [[ "$child_file" == "$(stat -Lc '%d %i' /usr/bin/systemd-repart 2>/dev/null)" ]] || valid=1
                helper_policy "$parent_context" "$context" || valid=1
                return "$valid"
            done
        done
        sleep 0.02
    done
    return 1
}

computed_parent() {
    local pid="$1" start="$2" phase="$3" current reason
    current="$(process_start "$pid")" || {
        echo 'LOOP_DIAG computed-policy-failure: reason=parent-exited'
        return 1
    }
    [[ "$current" == "$start" ]] || {
        echo 'LOOP_DIAG computed-policy-failure: reason=raced stage=parent'
        return 1
    }
    if ! observe_trident "$pid" "$start" |
        sed "s/^LOOP_DIAG /LOOP_DIAG computed-$phase-/"; then
        reason=query-failed
        if current="$(process_start "$pid")"; then
            [[ "$current" == "$start" ]] || reason=raced
        else
            reason=parent-exited
        fi
        printf 'LOOP_DIAG computed-policy-failure: reason=%s stage=parent\n' "$reason"
        return 1
    fi
}

observe_computed_policy() {
    local pid="$1" start="$2" before_repart before_mkswap after_repart after_mkswap valid=0
    computed_parent "$pid" "$start" before || return 1
    before_repart="$(helper_file repart /usr/bin/systemd-repart)" &&
        before_mkswap="$(helper_file mkswap /usr/sbin/mkswap)" || {
            echo 'LOOP_DIAG computed-policy-failure: reason=query-failed stage=files-before'
            return 1
        }
    printf '%s\n' "$before_repart" "$before_mkswap" |
        sed 's/^LOOP_DIAG /LOOP_DIAG computed-before-/' || {
            echo 'LOOP_DIAG computed-policy-failure: reason=query-failed stage=publication'
            return 1
        }
    if ! helper_policy system_u:system_r:trident_t:s0 '' computed |
        sed 's/^LOOP_DIAG /LOOP_DIAG computed-/'; then
        echo 'LOOP_DIAG computed-policy-failure: reason=query-failed stage=loaded-kernel'
        valid=1
    fi
    after_repart="$(helper_file repart /usr/bin/systemd-repart)" &&
        after_mkswap="$(helper_file mkswap /usr/sbin/mkswap)" || {
            echo 'LOOP_DIAG computed-policy-failure: reason=query-failed stage=files-after'
            return 1
        }
    printf '%s\n' "$after_repart" "$after_mkswap" |
        sed 's/^LOOP_DIAG /LOOP_DIAG computed-after-/' || {
            echo 'LOOP_DIAG computed-policy-failure: reason=query-failed stage=publication'
            return 1
        }
    [[ "$before_repart" == "$after_repart" && "$before_mkswap" == "$after_mkswap" ]] || {
        echo 'LOOP_DIAG computed-policy-failure: reason=raced stage=files'
        return 1
    }
    computed_parent "$pid" "$start" after || return 1
    echo 'LOOP_DIAG computed-policy-input-requalification: passed (query quality is separate)'
    [[ "$valid" == 0 ]] || return "$valid"
    echo 'LOOP_DIAG computed-policy-observation: passed (expected only; not observed child identity)'
}

helper_audit() {
    local comm="$1"
    local -a statuses
    printf 'helper-audit-query: command=ausearch --raw -c %s -m AVC,USER_AVC -ts recent\n' "$comm"
    if LC_ALL=C helper_query timeout 2s ausearch --raw -c "$comm" -m AVC,USER_AVC -ts recent |
        awk -v comm="$comm" '
            {
                input_bytes+=length($0)+1
                if (input_bytes > 65536) { failed=1; exit 2 }
            }
            /^----$/ { next }
            /^type=/ {
                if ($1 !~ /^type=(AVC|USER_AVC|SYSCALL|PATH)$/) next
                if (++records > 64) { failed=1; exit 2 }
                line=$1
                permissions=0
                for (i=2; i<=NF; i++) {
                    if ($i == "{") { permissions=1; continue }
                    if ($i == "}") { permissions=0; continue }
                    if (permissions && $i ~ /^[a-z_]+$/) line=line " permission=" $i
                    else if ($i ~ /^msg=audit\([0-9.:]+\):$/ ||
                             $i ~ /^(pid|ppid|syscall|inode|ino)=[0-9]+$/ ||
                             $i ~ /^exit=-?[0-9]+$/ ||
                             $i ~ /^arch=[a-f0-9]+$/ ||
                             $i ~ /^dev=[a-f0-9]+:[a-f0-9]+$/ ||
                             $i ~ /^success=(yes|no)$/ ||
                             $i ~ /^permissive=[01]$/ ||
                             $i ~ /^(scontext|tcontext|tclass)=[a-zA-Z0-9_:,.-]+$/ ||
                             $i ~ /^comm="(systemd-repart|mkswap)"$/ ||
                             $i ~ /^name="(usr|sbin|bin|mkswap|systemd-repart)"$/ ||
                             $i ~ /^exe="\/(usr\/)?s?bin\/(systemd-repart|mkswap)"$/)
                        line=line " " $i
                }
                bytes+=length(line)+1
                if (bytes > 8192) { failed=1; exit 2 }
                print line
                next
            }
            NF { failed=1 }
            END {
                if (NR == 0) {
                    print "helper-audit-input: comm=" comm " shape=raw-empty bytes=0"
                    exit 3
                }
                if (failed || !records) exit 2
                print "helper-audit-input: comm=" comm " shape=records bytes=" input_bytes
            }
        '; then
        statuses=("${PIPESTATUS[@]}")
    else
        statuses=("${PIPESTATUS[@]}")
    fi
    if [[ "${statuses[0]}" == 0 && "${statuses[1]}" == 0 ||
          "${statuses[0]}" == 1 && "${statuses[1]}" == 3 ]]; then
        printf 'helper-audit: passed comm=%s query-status=%s filter-status=%s (observation only)\n' \
            "$comm" "${statuses[0]}" "${statuses[1]}"
    else
        printf 'helper-audit: failed comm=%s query-status=%s filter-status=%s\n' \
            "$comm" "${statuses[0]}" "${statuses[1]}"
    fi
}

observe_trident() {
    local pid="$1" start="$2" executable context attempt current main_pid
    for ((attempt=0; attempt<100; attempt++)); do
        current="$(process_start "$pid")" || {
            echo 'LOOP_DIAG domain-observation: process identity unavailable'
            return 1
        }
        if [[ "$current" != "$start" ]]; then
            echo 'LOOP_DIAG domain-observation: process start identity changed'
            return 1
        fi
        executable="$(readlink "/proc/$pid/exe" 2>/dev/null)" || executable=
        if [[ "$executable" == /usr/bin/trident ]]; then
            context="$(tr -d '\000' < "/proc/$pid/attr/current")" || {
                echo 'LOOP_DIAG domain-observation: failed to read actual process context'
                return 1
            }
            main_pid="$(timeout 1s systemctl show trident-install.service -p ExecMainPID --value)" || {
                echo 'LOOP_DIAG domain-observation: service main PID unavailable'
                return 1
            }
            executable="$(readlink "/proc/$pid/exe" 2>/dev/null)" || executable=
            current="$(process_start "$pid")" || {
                echo 'LOOP_DIAG domain-observation: process identity disappeared during sampling'
                return 1
            }
            if [[ "$current" != "$start" || "$main_pid" != "$pid" ||
                  "$executable" != /usr/bin/trident ]]; then
                echo 'LOOP_DIAG domain-observation: sampled executable or service identity changed'
                return 1
            fi
            printf 'LOOP_DIAG actual-trident-pid: %s start-time: %s main-pid: %s context: %s\n' \
                "$pid" "$current" "$main_pid" "$context"
            if [[ "$context" != system_u:system_r:trident_t:s0 ]]; then
                echo 'LOOP_DIAG domain-observation: unexpected actual process context'
                return 1
            fi
            echo 'LOOP_DIAG domain-observation: passed'
            return
        fi
        sleep 0.02
    done
    echo 'LOOP_DIAG domain-observation: actual executable was not observed'
    return 1
}

postflight() {
    echo 'post-output-limit: first 240 lines'
    inspect_installer post
    report_command ausearch -c mount -m AVC,USER_AVC -ts recent
    report_command ausearch -c mkfs.vfat -m AVC,USER_AVC -ts recent
    report_command ausearch -c mkfs.fat -m AVC,USER_AVC -ts recent
    helper_audit systemd-repart
    helper_audit mkswap
}

case "${1:-}" in
    query-contract) query_contract "${2:-installed}" 2>&1 | sed 's/^/QUERY_DIAG /' ;;
    pre) preflight 2>&1 | sed 's/^/LOOP_DIAG /' | tee /dev/ttyS0 ;;
    post)
        postflight 2>&1 | sed -n '1,240p' | sed 's/^/LOOP_DIAG /' | tee /dev/ttyS0
        ;;
    run)
        shift
        [[ "${1:-}" == /usr/bin/trident ]] || exit 2
        # Exec preserves the service PID; the bounded child observes that actual executable.
        if start="$(process_start "$$")"; then
            printf 'LOOP_DIAG service-pid: %s start-time: %s\n' "$$" "$start" > /dev/ttyS0 ||
                echo 'LOOP_DIAG domain-observation: service identity publication failed' >&2
            (
                if observe_trident "$$" "$start"; then
                    (
                        if ! observe_computed_policy "$$" "$start"; then
                            echo 'LOOP_DIAG computed-policy-observation: failed'
                            exit 1
                        fi
                    ) &
                    computed_pid=$!
                    if observe_repart "$$" "$start"; then
                        echo 'LOOP_DIAG helper-observation: passed'
                    else
                        echo 'LOOP_DIAG helper-observation: failed (missing, raced or redacted process evidence)'
                    fi
                    if ! wait "$computed_pid"; then
                        echo 'LOOP_DIAG computed-policy-worker: failed'
                    fi
                fi
            ) > /dev/ttyS0 2>&1 &
        else
            echo 'LOOP_DIAG domain-observation: service start identity unavailable' > /dev/ttyS0 ||
                echo 'LOOP_DIAG domain-observation: service start identity unavailable' >&2
        fi
        exec "$@"
        ;;
    *) echo 'Expected pre, post or run installer diagnostic phase' >&2; exit 2 ;;
esac
