#!/bin/bash
set -euxo pipefail

module=/usr/lib/dracut/modules.d/91trident-overlay
mkdir -p "$module"
cat > "$module/module-setup.sh" <<'SETUP'
#!/bin/bash
check() { return 0; }
depends() { echo base; }
installkernel() { instmods overlay ext4; }
install() {
    inst_multiple mount mkdir udevadm bash
    inst_hook pre-pivot 40 /usr/lib/dracut/modules.d/91trident-overlay/mount-trident-overlay.sh
}
SETUP
cat > "$module/mount-trident-overlay.sh" <<'HOOK'
#!/bin/bash
# shellcheck source=/dev/null
. /lib/dracut-lib.sh

mount_trident_overlays() {
    local settings setting lower upper work device extra path scratch index=0
    settings=$(getargs rd.overlayfs) || return 0
    for setting in $settings; do
        case "$setting" in
            *,*,*,*,*) die "Invalid rd.overlayfs tuple" ;;
        esac
        IFS=, read -r lower upper work device extra <<< "$setting"
        if [[ -z "$device" || -n "$extra" ]]; then
            die "Invalid rd.overlayfs tuple"
        fi
        for path in "$lower" "$upper" "$work"; do
            case "$path" in
                ""|/*|..|../*|*/../*|*/..) die "Invalid relative overlay path" ;;
            esac
        done
        case "$device" in /dev/*) ;; *) die "Invalid overlay device" ;; esac
        udevadm settle --timeout=30 || die "Overlay devices did not settle"
        test -b "$device" || die "Overlay block device missing"
        scratch=/run/trident-overlays/$index
        mkdir -p "$scratch" || die "Cannot create overlay mount"
        mount "$device" "$scratch" || die "Cannot mount overlay data"
        if [[ ! -d "$scratch/$upper" || ! -d "$scratch/$work" ]]; then
            die "Overlay directories missing"
        fi
        mount -t overlay overlay \
            -o "lowerdir=$NEWROOT/$lower,upperdir=$scratch/$upper,workdir=$scratch/$work" \
            "$NEWROOT/$lower" || die "Cannot mount early Trident overlay"
        index=$((index + 1))
    done
}
mount_trident_overlays
HOOK
chmod 0755 "$module/module-setup.sh" "$module/mount-trident-overlay.sh"
