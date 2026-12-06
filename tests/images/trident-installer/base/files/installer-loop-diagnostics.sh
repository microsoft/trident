#!/usr/bin/env bash
set -euo pipefail

readonly ESP_BYTES=8388608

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
    scratch="$(mktemp -d /var/tmp/trident-loop-check.XXXXXX)"
    image="$scratch/esp.img"
    target="$scratch/mount"
    cleanup() {
        local status=$?
        trap - EXIT
        if mountpoint -q "$target"; then
            if ! umount -- "$target"; then
                echo 'cleanup-result: failed to unmount the owned probe'
                exit 1
            fi
        fi
        rm -f -- "$image"
        if [[ -d "$target" ]]; then
            rmdir -- "$target"
        fi
        rmdir -- "$scratch"
        printf 'preflight-exit: %s\n' "$status"
        exit "$status"
    }
    trap cleanup EXIT
    mkdir "$target"
    truncate --size "$ESP_BYTES" "$image"
    mkfs.vfat "$image"
    blkid --probe "$image"
    ls -ldZ "$image" "$target"
    test -c /dev/loop-control
    losetup --find
    mount -o umask=0077,loop -t vfat "$image" "$target"
    local device backing
    device="$(findmnt --mountpoint "$target" --noheadings --output SOURCE)"
    [[ "$device" =~ ^/dev/loop[0-9]+$ ]]
    backing="$(losetup --noheadings --output BACK-FILE "$device")"
    test "$backing" = "$image"
    stat -c '%n %F %t:%T' /dev/loop-control "$device"
    ls -ldZ "$device" "$image" "$target"
    umount -- "$target"
    echo 'preflight-result: passed (unit shell context, not Trident SELinux domain)'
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
    *) echo 'Expected pre or post installer diagnostic phase' >&2; exit 2 ;;
esac
