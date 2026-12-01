#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.

import argparse
from typing import Optional
import yaml

import logging


def update_trident_host_config(
    *,
    host_configuration: dict,
    test_selection: dict,
    interface_name: str,
    interface_ip: str,
    interface_mac: Optional[str] = None,
    network_gateway: Optional[str] = None,
    use_dhcp: bool = False,
    https_proxy: Optional[str] = None,
    os_disk: str = "/dev/nvme0n1",
    secondary_disk: str = "/dev/nvme1n1",
):
    logging.info("Updating Host Configuration section of trident.yaml")
    os = host_configuration.setdefault("os", {})

    main_interface = {
        "addresses": [f"{interface_ip}/25"],
        "dhcp4": use_dhcp,
        "set-name": interface_name,
    }

    # Temporary fix for #8837.
    if interface_mac:
        main_interface["match"] = {"macaddress": interface_mac}

    if network_gateway:
        main_interface.setdefault("routes", []).append(
            {"to": "0.0.0.0/0", "via": network_gateway}
        )

    # Override network to only preserve the eno interface.
    os["netplan"] = {
        "version": 2,
        "ethernets": {
            interface_name: main_interface,
        },
    }

    # Name of the wait online service for this interface
    wait_online_service = f"systemd-networkd-wait-online@{interface_name}.service"

    # Enable systemd-networkd-wait-online service for the interface.
    enable_services = os.setdefault("services", {}).setdefault("enable", [])
    if wait_online_service not in enable_services:
        enable_services.append(wait_online_service)

    # Build the override content for the trident systemd services.
    # trident.service is the boot-time commit oneshot; tridentd.service is
    # the socket-activated daemon that handles gRPC requests (including A/B
    # updates that pull from OCI registries).
    #
    # The boot service needs a [Unit] dependency on the network-wait service.
    # Both services get HTTPS_PROXY when a proxy is configured so that any
    # future network operations work regardless of which unit performs them.

    boot_override = (
        "[Unit]\n" f"Requires={wait_online_service}\n" f"After={wait_online_service}\n"
    )
    daemon_override = ""

    if https_proxy:
        # Escape '%' as '%%' for systemd unit files (percent is a specifier prefix).
        escaped_proxy = https_proxy.replace("%", "%%")
        proxy_section = f'\n[Service]\nEnvironment="HTTPS_PROXY={escaped_proxy}"\n'
        boot_override += proxy_section
        daemon_override = f'[Service]\nEnvironment="HTTPS_PROXY={escaped_proxy}"\n'

    additional_files = os.setdefault("additionalFiles", [])
    additional_files.append(
        {
            "destination": "/etc/systemd/system/trident.service.d/override.conf",
            "content": boot_override,
        }
    )

    if daemon_override:
        additional_files.append(
            {
                "destination": "/etc/systemd/system/tridentd.service.d/override.conf",
                "content": daemon_override,
            }
        )

    logging.info("Configuring disk devices in trident.yaml")
    disks = host_configuration.get("storage").get("disks")
    disk_devices = {"os": os_disk, "disk2": secondary_disk}
    for disk in disks:
        if disk["id"] in disk_devices:
            disk.pop("selector", None)
            disk["device"] = disk_devices[disk["id"]]

    # If this is root-verity, we need to set an internal param to be able to
    # configure the network.
    if is_root_verity(host_configuration):
        logging.info(
            "Detected root-verity configuration, setting 'writableEtcOverlayHooks' internal param."
        )
        host_configuration.setdefault("internalParams", {})[
            "writableEtcOverlayHooks"
        ] = True

    # TODO: If this is a BM test with grub MOS -> UKI target OS flow, then only
    # request PCRs 4 and 11 in the PCRs section b/c we cannot currently include
    # PCR 7 into pcrlock policy as SecureBoot is disabled on BM machines.
    # Related ADO task:
    # https://dev.azure.com/mariner-org/polar/_workitems/edit/15566.
    storage = host_configuration.get("storage")
    if storage and "uki" in test_selection.get("compatible", []):
        encryption = storage.get("encryption")
        if encryption and "pcrs" in encryption:
            logging.info(
                "Detected UKI image, overwriting PCRs section to only include PCRs 4 and 11 and exclude PCR 7."
            )
            encryption["pcrs"] = ["boot-loader-code", "kernel-boot"]

    host_configuration.setdefault("internalParams", {})["dracutDebug"] = True

    logging.info(
        "Final trident_yaml content post all the updates: %s", host_configuration
    )


def is_root_verity(host_configuration: dict) -> bool:
    """
    Check if the Host Configuration is using root-verity.
    """

    verity_config = host_configuration.get("storage", {}).get("verity", [])
    if len(verity_config) == 0:
        return False

    if len(verity_config) > 1:
        raise ValueError("Multiple verity configurations found, expected only one.")

    verity = verity_config[0]
    verity_id = verity.get("id")

    filesystems = host_configuration.get("storage", {}).get("filesystems", [])
    verity_filesystem = None
    for fs in filesystems:
        if fs.get("deviceId") == verity_id:
            verity_filesystem = fs
            break

    if verity_filesystem is None:
        return False

    mount_point = verity_filesystem.get("mountPoint")
    if mount_point is None:
        return False
    if isinstance(mount_point, str):
        return mount_point == "/"
    if isinstance(mount_point, dict):
        return mount_point.get("path") == "/"

    return False


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--trident-yaml",
        required=True,
        help="Path to the trident.yaml to use for provisioning",
    )
    parser.add_argument(
        "--test-selection",
        required=True,
        help="Path to the test-selection.yaml to define tests to run",
    )
    parser.add_argument(
        "--oam-ip", required=True, help="IP address of the OAM interface."
    )
    parser.add_argument(
        "--interface-name",
        default="eno8303",
        help="Interface Name that needs the IP assigned. Default: eno8303",
    )
    parser.add_argument(
        "--oam-gateway", default=None, help="IP address of the OAM gateway."
    )
    parser.add_argument(
        "--oam-mac", default=None, help="MAC address of the OAM interface."
    )
    parser.add_argument("--use-dhcp", default=False, help="Configure DHCP.")
    parser.add_argument(
        "--https-proxy",
        default=None,
        help="HTTPS proxy URL to inject into the trident systemd service environment.",
    )
    parser.add_argument(
        "--os-disk",
        default="/dev/nvme0n1",
        help="Device path for the os disk. Default: /dev/nvme0n1",
    )
    parser.add_argument(
        "--secondary-disk",
        default="/dev/nvme1n1",
        help="Device path for the disk2 disk. Default: /dev/nvme1n1",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output file path. Defaults to editing the input file.",
    )
    args = parser.parse_args()

    with open(args.trident_yaml) as f:
        trident_yaml_content = yaml.safe_load(f)

    with open(args.test_selection) as f:
        test_selection_content = yaml.safe_load(f)

    update_trident_host_config(
        host_configuration=trident_yaml_content,
        test_selection=test_selection_content,
        interface_name=args.interface_name,
        interface_ip=args.oam_ip,
        interface_mac=args.oam_mac,
        network_gateway=args.oam_gateway,
        use_dhcp=args.use_dhcp,
        https_proxy=args.https_proxy,
        os_disk=args.os_disk,
        secondary_disk=args.secondary_disk,
    )

    output_path = args.output or args.trident_yaml
    with open(output_path, "w") as f:
        yaml.dump(trident_yaml_content, f, default_flow_style=False)


if __name__ == "__main__":
    main()
