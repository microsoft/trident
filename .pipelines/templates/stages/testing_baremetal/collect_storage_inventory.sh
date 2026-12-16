#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.

set -uo pipefail

config="${1:-/etc/trident/config.yaml}"
logstream_url=""
if [[ -r "$config" ]]; then
    while read -r name value _; do
        if [[ "$name" == "logstream:" ]]; then
            logstream_url="$value"
            break
        fi
    done < "$config"
fi
logstream_url="${logstream_url#\"}"
logstream_url="${logstream_url%\"}"
logstream_url="${logstream_url#\'}"
logstream_url="${logstream_url%\'}"
case "$logstream_url" in
    http://*|https://*) ;;
    *)
        echo "Storage inventory: no HTTP logstream URL in $config; skipping upload" >&2
        exit 0
        ;;
esac

inventory="$(
    {
        printf '%s\n' '=== Installer storage inventory ===' '--- Kernel ---'
        uname -r
        printf '%s\n' '--- Block devices ---'
        lsblk -o NAME,PATH,TYPE,SIZE,RO,RM,TRAN,MODEL,SERIAL,MOUNTPOINTS
        printf '%s\n' '--- Stable device paths ---'
        ls -l /dev/disk/by-id /dev/disk/by-path
        printf '%s\n' '--- Active software RAID ---'
        cat /proc/mdstat
        printf '%s\n' '--- PCI storage controllers ---'
        if command -v lspci >/dev/null 2>&1; then
            lspci -nn | grep -Ei 'storage|raid|sata|sas|nvme|non-volatile|scsi|vmd'
        else
            echo "lspci is unavailable"
        fi
        printf '%s\n' '=== End installer storage inventory ==='
    } 2>&1
)"
printf '%s\n' "$inventory"

# Encode JSON without requiring jq, Python or another interpreter in the installer.
json_string() {
    local value="$1" code control escaped
    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"
    for ((code = 1; code < 32; code++)); do
        printf -v escaped '\\u%04x' "$code"
        printf -v control '%b' "$escaped"
        value="${value//"$control"/"$escaped"}"
    done
    printf '"%s"' "$value"
}

# Retry briefly for boot-time networking, but never fail the install on diagnostics.
if ! {
    printf '%s' '{"level":"info","target":"installer-storage-inventory","message":'
    json_string "$inventory"
    printf '}\n'
} | curl --fail --silent --show-error --output /dev/null \
    --noproxy '*' --connect-timeout 3 --max-time 8 \
    --retry 2 --retry-connrefused --retry-delay 1 \
    --header 'Content-Type: application/json' --data-binary @- "$logstream_url"; then
    echo "Storage inventory upload failed; continuing installation" >&2
fi
exit 0
