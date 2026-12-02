#!/bin/sh

run() {
    echo "BCF: COMMAND BEGIN: $*";
    timeout -k 1s 3s "$@";
    status=$?;
    echo "BCF: COMMAND EXIT $status: $*";
};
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
        run cat /proc/net/dev /proc/net/route /proc/net/arp;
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
        run systemctl --no-pager --lines=5 status systemd-networkd.service systemd-networkd-wait-online@eno8303.service network-online.target trident.service;
        run systemctl list-jobs --no-pager;
        echo "BCF: NETWORK JOURNAL";
        run journalctl --no-pager -b -o short-monotonic -n 80 -u systemd-networkd.service -u systemd-udevd.service -u systemd-networkd-wait-online@eno8303.service -u trident.service;
        run journalctl --no-pager -b -k -o short-monotonic -n 60 --grep="ice|firmware|renamed from|[Ll]ink.*[Uu]p|[Ll]ink.*[Dd]own";
        run journalctl --no-pager -b -o short-monotonic -n 30 --grep="avc:.*denied|SELinux";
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
