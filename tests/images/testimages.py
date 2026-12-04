#!/usr/bin/env python3

from pathlib import Path
from typing import List

from builder import (
    ArtifactManifest,
    BaseImage,
    BaseImageManifest,
    ImageConfig,
    OutputFormat,
    PipelineArtifactBaseImageManifest,
    SystemArchitecture,
    cli,
)

# # # # # # # # # # # # # # # # # # #
#    DEFAULT CUSTOMIZER VERSION     #
#                                   #
# The version of Image Customizer   #
# to use by default when building   #
# images.                           #
# # # # # # # # # # # # # # # # # # #
DEFAULT_IMAGE_CUSTOMIZER_VERSION = "latest"


def tailor_alias(name, cell, provider, rpms):
    family = cell.split("_", 1)[0]
    return ImageConfig(
        name,
        family,
        cell,
        config="trident-vm-testimage" if family == "vm" else family,
        base_image=BaseImage[provider],
        output_format=OutputFormat(cell.rsplit("_", 1)[1]),
        architecture=(
            SystemArchitecture.ARM64 if "_arm64_" in cell else SystemArchitecture.AMD64
        ),
        ssh_key=(
            "files/id_rsa.pub"
            if family in {"vm", "acl"} and "azure-grub-verity" not in cell
            else None
        ),
        requires_trident=rpms == "rpms",
        image_customizer_convert=family == "external-streaming-conversion",
    )


# Public file aliases; image content and supported cells are defined by Tailor.
DEFINED_IMAGES: List[ImageConfig] = [
    tailor_alias(*row.split())
    for row in """
acl acl_amd64_standard_base_azl3_qcow2 ACL_T rpms
acl-update acl_amd64_standard_update_azl3_cosi ACL_T rpms
acl-mshv acl_amd64_mshv_base_azl3_qcow2 ACL_T rpms
acl-mshv-update acl_amd64_mshv_update_azl3_cosi ACL_T rpms
azl-installer azl-installer_amd64_azl3_iso BAREMETAL rpms
azurelinux-direct-streaming-testimage-amd64 azurelinux-direct-streaming-testimage_amd64_azl3_cosi BAREMETAL rpms
azurelinux-direct-streaming-testimage-azl4-amd64 azurelinux-direct-streaming-testimage_amd64_azl4_cosi AZL4 rpms
azurelinux-direct-streaming-testimage-arm64 azurelinux-direct-streaming-testimage_arm64_azl3_cosi CORE_ARM64 rpms
azurelinux-direct-streaming-testimage-azl4-arm64 azurelinux-direct-streaming-testimage_arm64_azl4_cosi AZL4_ARM64 rpms
ubuntu-direct-streaming-testimage-2204-amd64 external-streaming-conversion_amd64_ubuntu2204_cosi UBUNTU_2204_AMD64 no-rpms
ubuntu-direct-streaming-testimage-2404-amd64 external-streaming-conversion_amd64_ubuntu2404_cosi UBUNTU_2404_AMD64 no-rpms
ubuntu-direct-streaming-testimage-2204-arm64 external-streaming-conversion_arm64_ubuntu2204_cosi UBUNTU_2204_ARM64 no-rpms
ubuntu-direct-streaming-testimage-2404-arm64 external-streaming-conversion_arm64_ubuntu2404_cosi UBUNTU_2404_ARM64 no-rpms
gb200-direct-streaming-testimage-2404-arm64 external-streaming-conversion_arm64_gb2002404_cosi GB200_2404_ARM64 no-rpms
trident-functest trident-functest_amd64_azl3_qcow2 BAREMETAL no-rpms
trident-functest-azl4 trident-functest_amd64_azl4_qcow2 AZL4 no-rpms
trident-installer trident-installer_amd64_base_host_azl3_iso BAREMETAL rpms
trident-installer-azl4 trident-installer_amd64_base_host_azl4_iso AZL4 rpms
trident-container-installer trident-installer_amd64_base_container_azl3_iso BAREMETAL no-rpms
trident-container-installer-azl4 trident-installer_amd64_base_container_azl4_iso AZL4 no-rpms
trident-split-installer trident-installer_amd64_split_host_azl3_iso BAREMETAL rpms
trident-split-installer-azl4 trident-installer_amd64_split_host_azl4_iso AZL4 rpms
trident-installer-arm64 trident-installer_arm64_base_host_azl3_iso CORE_ARM64 rpms
trident-installer-arm64-azl4 trident-installer_arm64_base_host_azl4_iso AZL4_ARM64 rpms
trident-mos trident-mos_amd64_base_azl3_host_iso BAREMETAL rpms
trident-mos-container trident-mos_amd64_base_azl3_container_iso BAREMETAL no-rpms
trident-mos-azl4 trident-mos_amd64_base_azl4_host_iso AZL4 rpms
trident-mos-container-azl4 trident-mos_amd64_base_azl4_container_iso AZL4 no-rpms
trident-direct-streaming-installer-amd64 trident-streaming-installer_amd64_azl3_iso BAREMETAL rpms
trident-direct-streaming-installer-azl4-amd64 trident-streaming-installer_amd64_azl4_iso AZL4 rpms
trident-direct-streaming-installer-arm64 trident-streaming-installer_arm64_azl3_iso CORE_ARM64 rpms
trident-direct-streaming-installer-azl4-arm64 trident-streaming-installer_arm64_azl4_iso AZL4_ARM64 rpms
trident-testimage trident-testimage_amd64_base_host_plain_azl3_cosi BAREMETAL rpms
trident-azl4-testimage trident-testimage_amd64_base_host_plain_azl4_cosi AZL4 rpms
trident-container-testimage trident-testimage_amd64_base_container_plain_azl3_cosi BAREMETAL no-rpms
trident-container-testimage-azl4 trident-testimage_amd64_base_container_plain_azl4_cosi AZL4 rpms
trident-testimage-arm64 trident-testimage_arm64_base_host_plain_azl3_cosi CORE_ARM64 rpms
trident-testimage-arm64-azl4 trident-testimage_arm64_base_host_plain_azl4_cosi AZL4_ARM64 rpms
trident-usrverity-testimage trident-usrverity-testimage_amd64_base_host_azl3_cosi BAREMETAL rpms
trident-usrverity-testimage-azl4 trident-usrverity-testimage_amd64_base_host_azl4_cosi AZL4 rpms
trident-container-usrverity-testimage trident-usrverity-testimage_amd64_base_container_azl3_cosi BAREMETAL no-rpms
trident-container-usrverity-testimage-azl4 trident-usrverity-testimage_amd64_base_container_azl4_cosi AZL4 no-rpms
trident-verity-testimage trident-testimage_amd64_base_host_root-verity_azl3_cosi BAREMETAL rpms
trident-verity-testimage-azl4 trident-testimage_amd64_base_host_root-verity_azl4_cosi AZL4 rpms
trident-container-verity-testimage trident-testimage_amd64_base_container_root-verity_azl3_cosi BAREMETAL no-rpms
trident-container-verity-testimage-azl4 trident-testimage_amd64_base_container_root-verity_azl4_cosi AZL4 no-rpms
trident-vm-grub-testimage vm_amd64_grub_base_azl3_qcow2 QEMU_GUEST rpms
trident-vm-grub-azl4-testimage vm_amd64_grub_base_azl4_qcow2 AZL4 rpms
trident-vm-grub-testimage vm_amd64_grub_update_azl3_cosi QEMU_GUEST rpms
trident-vm-grub-azl4-testimage vm_amd64_grub_update_azl4_cosi AZL4 rpms
trident-vm-grub-verity-testimage vm_amd64_grub-verity_base_azl3_qcow2 QEMU_GUEST rpms
trident-vm-grub-verity-azl4-testimage vm_amd64_grub-verity_base_azl4_qcow2 AZL4 rpms
trident-vm-grub-verity-testimage vm_amd64_grub-verity_update_azl3_cosi QEMU_GUEST rpms
trident-vm-grub-verity-azl4-testimage vm_amd64_grub-verity_update_azl4_cosi AZL4 rpms
trident-vm-root-verity-testimage vm_amd64_root-verity_base_azl3_qcow2 QEMU_GUEST rpms
trident-vm-root-verity-azl4-testimage vm_amd64_root-verity_base_azl4_qcow2 AZL4 rpms
trident-vm-root-verity-testimage vm_amd64_root-verity_update_azl3_cosi QEMU_GUEST rpms
trident-vm-root-verity-azl4-testimage vm_amd64_root-verity_update_azl4_cosi AZL4 rpms
trident-vm-usr-verity-testimage vm_amd64_usr-verity_base_azl3_qcow2 QEMU_GUEST rpms
trident-vm-usr-verity-azl4-testimage vm_amd64_usr-verity_base_azl4_qcow2 AZL4 rpms
trident-vm-usr-verity-testimage vm_amd64_usr-verity_update_azl3_cosi QEMU_GUEST rpms
trident-vm-usr-verity-azl4-testimage vm_amd64_usr-verity_update_azl4_cosi AZL4 rpms
trident-vm-acl-agent-testimage vm_amd64_acl-agent_base_azl3_qcow2 QEMU_GUEST rpms
trident-vm-acl-agent-azl4-testimage vm_amd64_acl-agent_base_azl4_qcow2 AZL4 rpms
trident-vm-acl-agent-update-testimage vm_amd64_acl-agent_update_azl3_cosi QEMU_GUEST rpms
trident-vm-acl-agent-azl4-update-testimage vm_amd64_acl-agent_update_azl4_cosi AZL4 rpms
trident-vm-grub-verity-azure-testimage vm_amd64_azure-grub-verity_base_azl3_vhd-fixed CORE_SELINUX rpms
trident-vm-grub-verity-azure-azl4-testimage vm_amd64_azure-grub-verity_base_azl4_vhd-fixed AZL4 rpms
trident-vm-grub-verity-azure-testimage vm_amd64_azure-grub-verity_update_azl3_cosi CORE_SELINUX rpms
trident-vm-grub-verity-azure-azl4-testimage vm_amd64_azure-grub-verity_update_azl4_cosi AZL4 rpms
trident-vm-grub-testimage-arm64 vm_arm64_grub_base_azl3_qcow2 CORE_ARM64 rpms
trident-vm-grub-azl4-testimage-arm64 vm_arm64_grub_base_azl4_qcow2 AZL4_ARM64 rpms
trident-vm-grub-testimage-arm64 vm_arm64_grub_update_azl3_cosi CORE_ARM64 rpms
trident-vm-grub-azl4-testimage-arm64 vm_arm64_grub_update_azl4_cosi AZL4_ARM64 rpms
trident-vm-grub-verity-testimage-arm64 vm_arm64_grub-verity_update_azl3_cosi CORE_ARM64 rpms
trident-vm-grub-verity-azl4-testimage-arm64 vm_arm64_grub-verity_update_azl4_cosi AZL4_ARM64 rpms
""".strip().splitlines()
]

ARTIFACTS = ArtifactManifest(
    customizer_version=DEFAULT_IMAGE_CUSTOMIZER_VERSION,
    customizer_container="mcr.microsoft.com/azurelinux/imagecustomizer",
    base_images=[
        PipelineArtifactBaseImageManifest(
            image=BaseImage.ACL_T,
            pipeline_id=5304,
            artifact_name="drop_build_acl_template_amd64_customize_and_sign",
            filename="acl_template_image.vhdx",
            repository_name="acl-pipelines",
            # The pipeline runs on main, independently of its ACL source branch.
            repository_refs={
                "self": "refs/heads/main",
                "azure_container_linux": "refs/heads/aclmain",
            },
        ),
        BaseImageManifest(
            image=BaseImage.BAREMETAL,
            package_name="baremetal_vhdx-3.0-stable",
            version="*",
        ),
        BaseImageManifest(
            image=BaseImage.CORE_ARM64,
            package_name="core_vhdx-arm64-3.0-stable",
            version="*",
        ),
        BaseImageManifest(
            image=BaseImage.CORE_SELINUX,
            package_name="core_selinux_vhdx-3.0-stable",
            version="*",
        ),
        BaseImageManifest(
            image=BaseImage.QEMU_GUEST,
            package_name="qemu_guest_vhdx-3.0-stable",
            version="*",
        ),
        BaseImageManifest(
            image=BaseImage.MINIMAL,
            package_name="minimal_vhdx-3.0-stable",
            version="*",
        ),
    ],
)

if __name__ == "__main__":
    import os

    # Change to the base directory in the trident repo
    os.chdir(Path(__file__).parent.parent.parent)

    # Run the CLI
    cli.init(DEFINED_IMAGES, ARTIFACTS)
