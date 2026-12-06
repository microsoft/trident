#!/usr/bin/env bash
set -euo pipefail
phase="${1:?Functional phase required}"
export PATH="$HOME/.local/bin:$PATH"
image_dir="${FUNCTIONAL_DATA_DIR:?Run-owned functional data directory required}/artifacts"

if [[ "$phase" == prepare ]]; then
    test ! -e artifacts
    test ! -L artifacts
    test ! -e "$image_dir"
    test ! -L "$image_dir"
    sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" "$image_dir"
    mkdir artifacts
fi

if [[ "$phase" != cleanup ]]; then
    test -d artifacts
    test ! -L artifacts
    test -d "$image_dir"
    test ! -L "$image_dir"
    if mountpoint -q artifacts; then
        echo "Functional artifacts path is already mounted" >&2
        exit 1
    fi
    sudo mount --bind "$image_dir" "$PWD/artifacts"
    trap 'status=$?; sudo umount -- "$PWD/artifacts" || {
        cleanup_status=$?
        if [[ "$status" == 0 ]]; then status=$cleanup_status; fi
    }; exit "$status"' EXIT
fi

sg libvirt -c "exec 9</var/lib/trident-cloud-agent/functional.lock; flock -n 9 || exit 1; \
    exec python3 scripts/cloud-agent/run-functional.py --reports '$REPORTS' \
    --storage-directory '$FUNCTIONAL_DATA_DIR/guest-storage' --phase '$phase'" \
    2>&1 | tee "$REPORTS/$phase.log"
