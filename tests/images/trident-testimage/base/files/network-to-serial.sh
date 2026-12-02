#!/bin/sh

umask 077
capture_dir=$(mktemp -d "${TMPDIR:-/run}/network-to-serial.XXXXXX") || exit 1
trap 'rm -f "$capture_dir/output" "$capture_dir/status"; rmdir "$capture_dir"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

run() {
    echo "BCF: COMMAND BEGIN: $*"
    : >"$capture_dir/status"
    # Keep probe deadlines and child SELinux domains off the serial descriptor.
    {
        timeout -k 1s 8s "$@"
        printf '%s\n' "$?" >"$capture_dir/status"
    } 2>&1 | cat >"$capture_dir/output"
    capture_status=$?
    status=$(cat "$capture_dir/status")
    [ -n "$status" ] || status=125
    bytes=$(wc -c <"$capture_dir/output")
    echo "BCF: CAPTURE EXIT $capture_status, BYTES $bytes"
    cat "$capture_dir/output"
    printf '\nBCF: COMMAND EXIT %s: %s\n' "$status" "$*"
}
for delay in 0 30 30; do
    sleep "$delay";
    {
        echo "BCF: NETWORK DIAGNOSTICS BEGIN";
        run date -Is;
        echo "BCF: UPTIME";
        run cat /proc/uptime;
        if [ "$delay" = 0 ]; then
            echo "BCF: IP EXECUTABLE";
            run sh -c "command -V ip";
            ip_path=$(command -v ip);
            run readlink -f "$ip_path";
            run ls -lZ "$ip_path";
            echo "BCF: DIRECT SERIAL IP VERSION";
            timeout -k 1s 8s ip -Version;
            status=$?;
            echo "BCF: DIRECT COMMAND EXIT $status: ip -Version";
            echo "BCF: PIPE-BUFFERED IP VERSION";
            run ip -Version;
            run rpm -qf "$ip_path";
            run rpm -V iproute;
            echo "BCF: ICE FIRMWARE";
            run rpm -q linux-firmware-intel;
            run ls -lZ /lib/firmware/intel/ice/ddp /usr/lib/firmware/intel/ice/ddp;
            run readlink -e /lib/firmware/intel/ice/ddp/ice.pkg;
            run sha256sum /lib/firmware/intel/ice/ddp/ice.pkg;
            run cat /sys/module/firmware_class/parameters/path;
            run find / -path /proc -prune -o -path /sys -prune -o -path /dev -prune -o -path /run -prune -o -name "ice*.pkg" -ls;
            echo "BCF: SECURITY AND NAMESPACE";
            run getenforce;
            run id -Z;
            run cat /proc/self/attr/current;
            run readlink /proc/self/ns/net /proc/1/ns/net;
            run ls -ldZ /dev/ttyS0 /etc/netplan/99-trident.yaml /run/systemd/network /run/systemd/network/10-netplan-eno8303.link /run/systemd/network/10-netplan-eno8303.network /usr/bin/journalctl /usr/lib/systemd/systemd-networkd /usr/lib/systemd/systemd-udevd;
            run journalctl --version;
            echo "BCF: SERVICE CONFIGURATION";
            run systemctl --no-pager --full cat systemd-networkd.service systemd-udevd.service systemd-networkd-wait-online@eno8303.service trident.service;
            echo "BCF: NETWORK CONFIGURATION";
            for dir in /etc/netplan /run/netplan; do
                run ls -l "$dir";
            done;
            for dir in /etc/systemd/network /run/systemd/network /usr/lib/systemd/network; do
                run ls -l "$dir";
                for config in "$dir"/*.link "$dir"/*.network; do
                    [ -f "$config" ] || continue;
                    echo "BCF: NETWORK FILE $config";
                    run grep -nE "^\[|^(Name|OriginalName|MACAddress|PermanentMACAddress|Driver|Address|Gateway|DHCP|DNS|RequiredForOnline|ActivationPolicy|LinkLocalAddressing|KeepConfiguration|ConfigureWithoutCarrier|Unmanaged|RouteMetric|Destination|UseDNS|UseRoutes|MTUBytes|MACAddressPolicy|Virtualization|Type|Path|Property|Kind|KernelCommandLine)=" "$config";
                done;
            done;
            echo "BCF: FIREWALL";
            run iptables -w 1 -S;
            run ip6tables -w 1 -S;
        fi;
        echo "BCF: INDEPENDENT INTERFACE STATE";
        run cat /proc/net/dev;
        run cat /proc/net/route;
        run cat /proc/net/arp;
        run ls -l /sys/class/net;
        for interface in /sys/class/net/*; do
            [ -e "$interface" ] || continue;
            echo "BCF: INTERFACE $interface";
            for field in address operstate carrier mtu flags; do
                echo "BCF: $field";
                run cat "$interface/$field";
            done;
            run readlink -f "$interface/device/driver";
            run udevadm info --query=property --path="$interface";
        done;
        echo "BCF: NETWORKD AND SERVICE STATE";
        run networkctl --no-pager list;
        run networkctl --no-pager --lines=10 status --all;
        run systemctl --no-pager --full --lines=15 status systemd-networkd.service systemd-udevd.service systemd-networkd-wait-online@eno8303.service network-online.target trident.service;
        run systemctl list-jobs --no-pager;
        echo "BCF: NETWORKD PROCESS STATE";
        run sh -c 'pid=$(systemctl show --property=MainPID --value systemd-networkd.service); case "$pid" in ""|0|*[!0-9]*) echo "No networkd PID"; exit 1;; esac; for field in status wchan stack attr/current; do printf "\nBCF: networkd %s %s\n" "$pid" "$field"; cat "/proc/$pid/$field"; done';
        echo "BCF: NETWORK JOURNAL";
        run journalctl --no-pager -b -o short-monotonic -n 80 -u systemd-networkd.service -u systemd-networkd-wait-online@eno8303.service -u trident.service;
        run journalctl --no-pager -b -o short-monotonic -n 80 -u systemd-udevd.service --case-sensitive=no --grep='eth6|eno8303|40:a6:b7:c9:6d:90|net_setup_link|10-netplan|failed|denied';
        run journalctl --no-pager -b -k -o short-monotonic -n 60 --grep="ice|firmware|renamed from|[Ll]ink.*[Uu]p|[Ll]ink.*[Dd]own";
        echo "BCF: AUDIT DENIALS";
        run journalctl --no-pager -b -o short-monotonic -n 30 --grep="avc:.*denied|SELinux";
        run ls -lZ /var/log/audit/audit.log;
        run sh -c 'test -r /var/log/audit/audit.log || { echo "Audit log unavailable" >&2; exit 1; }; grep -E "avc:.*denied|type=(AVC|USER_AVC|SELINUX_ERR)" /var/log/audit/audit.log | tail -n 80';
        echo "BCF: LINKS";
        run ip -details link show;
        echo "BCF: ADDRESSES";
        run ip -brief address show;
        echo "BCF: ROUTES";
        run ip -4 route show table all;
        run ip -6 route show table all;
        echo "BCF: ROUTING RULES";
        run ip -4 rule show;
        run ip -6 rule show;
        echo "BCF: GATEWAY AND NEIGHBOURS";
        run ip -4 route get 192.168.1.1;
        run ping -n -c 1 -W 1 192.168.1.1;
        run ip neighbour show;
        echo "BCF: DNS CONFIGURATION";
        run cat /etc/resolv.conf;
        run resolvectl --no-pager status;
        echo "BCF: NETWORK DIAGNOSTICS END";
    } >/dev/ttyS0 2>&1;
done
