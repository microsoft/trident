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
    report_command rpm -q kernel util-linux systemd selinux-policy trident-selinux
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
    echo 'post-output-limit: first 150 lines'
    inspect_installer post
    report_command ausearch -c mount -m AVC,USER_AVC -ts recent
    report_command ausearch -c mkfs.vfat -m AVC,USER_AVC -ts recent
    report_command ausearch -c mkfs.fat -m AVC,USER_AVC -ts recent
}

case "${1:-}" in
    pre) preflight 2>&1 | sed 's/^/LOOP_DIAG /' | tee /dev/ttyS0 ;;
    post)
        postflight 2>&1 | sed -n '1,150p' | sed 's/^/LOOP_DIAG /' | tee /dev/ttyS0
        ;;
    run)
        shift
        [[ "${1:-}" == /usr/bin/trident ]] || exit 2
        # Exec preserves the service PID; the bounded child observes that actual executable.
        if start="$(process_start "$$")"; then
            printf 'LOOP_DIAG service-pid: %s start-time: %s\n' "$$" "$start" > /dev/ttyS0 ||
                echo 'LOOP_DIAG domain-observation: service identity publication failed' >&2
            observe_trident "$$" "$start" > /dev/ttyS0 2>&1 &
        else
            echo 'LOOP_DIAG domain-observation: service start identity unavailable' > /dev/ttyS0 ||
                echo 'LOOP_DIAG domain-observation: service start identity unavailable' >&2
        fi
        exec "$@"
        ;;
    *) echo 'Expected pre, post or run installer diagnostic phase' >&2; exit 2 ;;
esac
