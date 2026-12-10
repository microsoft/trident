"""Previously approved Storm prerequisites on disposable 1ES hosts only."""

from pathlib import Path

PACKAGES = (
    "bridge-utils",
    "virt-manager",
    "qemu-efi",
    "qemu-kvm",
    "libvirt-daemon-system",
    "libvirt-clients",
    "python3-libvirt",
    "ovmf",
    "openssl",
    "python3-netifaces",
    "python3-docker",
    "python3-bcrypt",
    "python3-jinja2",
    "zstd",
    "imagemagick",
    "qemu-utils",
    "swtpm",
    "swtpm-tools",
    "xorriso",
    "python3-pip",
)


def prepare(root, env, command):
    command(
        "vm-host-packages",
        [
            "sudo",
            "-n",
            "env",
            "NEEDRESTART_MODE=a",
            "apt-get",
            "-y",
            "install",
            *PACKAGES,
        ],
    )
    command(
        "vm-host-firmware",
        [
            "sudo",
            "-n",
            "-E",
            "pip3",
            "install",
            "--retries",
            "5",
            "--timeout",
            "60",
            "virt-firmware==26.2",
        ],
    )
    username = command("job-user", ["id", "-un"]).strip()
    if not username or any(char.isspace() for char in username):
        raise RuntimeError("Cannot identify the current disposable-runner user")
    command("vm-host-group", ["sudo", "-n", "usermod", "-aG", "libvirt", username])
    directory = Path(env["HOME"]) / ".config/libvirt"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "libvirt.conf").write_text('uri_default = "qemu:///system"')
    override = root / "tmp/libvirt-socket-override.conf"
    override.write_text("[Socket]\nSocketMode=0666\n")
    command(
        "vm-host-override-directory",
        ["sudo", "-n", "mkdir", "-p", "/etc/systemd/system/libvirtd.socket.d"],
    )
    command(
        "vm-host-override",
        [
            "sudo",
            "-n",
            "cp",
            str(override),
            "/etc/systemd/system/libvirtd.socket.d/mode.conf",
        ],
    )
    for verb, unit in (
        ("daemon-reload", None),
        ("stop", "libvirtd.service"),
        ("restart", "libvirtd.socket"),
        ("start", "libvirtd.service"),
    ):
        command(
            f"vm-host-{verb}",
            ["sudo", "-n", "systemctl", verb, *([unit] if unit else [])],
        )
