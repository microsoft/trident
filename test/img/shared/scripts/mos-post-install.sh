#!/bin/bash
set -e
if [ "$#" -ne 1 ]; then
    echo "Expected exactly one Azure Linux target major: 3 or 4" >&2
    exit 1
fi
case "$1" in
    3|4) ;;
    *) echo "Unsupported Azure Linux target major: $1" >&2; exit 1 ;;
esac
case "${M4PARAM-}" in
    *trident_azl_major*)
        echo "M4PARAM must not predefine the Trident-owned target selector" >&2
        exit 1
        ;;
esac

# Use more intuitive path for the ISO mount
ln -s /run/initramfs/live /trident_cdrom

# Load the config from the CDROM so that the user can patch it
if [ ! -d /etc/trident ]; then
    mkdir -p /etc/trident
fi
ln -s /trident_cdrom/trident-config.yaml /etc/trident/config.yaml

# Ensure /etc/rcp-agent/ exists
if [ ! -d /etc/rcp-agent ]; then
    mkdir -p /etc/rcp-agent
fi

# Link rcp-agent config from the ISO
ln -s /trident_cdrom/rcp-agent.yaml /etc/rcp-agent/config.yaml

# Compile and load Trident SELinux module (this is otherwise handled in trident.spec)
cd /usr/share/selinux/packages/trident
M4PARAM="${M4PARAM:+$M4PARAM }-D trident_azl_major=$1" \
    make -B -f /usr/share/selinux/devel/Makefile trident.pp
semodule -i trident.pp
