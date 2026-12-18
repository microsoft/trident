# Agent test harness

`scripts/agent-test/` holds the tooling that lets a coding agent run Trident's
end-to-end tests on the GitHub 1ES runners and report exact results. This
directory currently contains the **harness core library**, which is the
job-side code that runs inside the E2E workflow on a disposable runner. The
`trident-test` CLI, the `agent-e2e.yml` workflow, batch definitions and image
builds are added by later slices.

The library uses only the Python 3.10 standard library (the runner's
version). It never contacts Azure DevOps or uses managed identities. Its only
inputs are public.

## Modules

| Module | What it does |
|---|---|
| `harness/common.py` | Run identity, the job's private root on the data disk (`/mnt/storage/trident-agent-<run>-<attempt>`), process-group commands with timeout and cancel handling, and descriptor-bound cleanup. Also the libvirt search grant on the guest-disk path and the guest-storage directory. |
| `harness/hostguard.py` | Fresh-host checks, before/after mount and loop-device deltas, and cleanup of containers, libvirt domains and pools, and fixed files that a job created. |
| `harness/docker_data.py` | Points Docker's `data-root` at a per-job directory on the data disk, then restores the original `daemon.json` exactly and deletes the directory. |
| `harness/inputs.py` | Downloads digest-pinned MCR base images through a pinned ORAS, verifies Ubuntu cloud images against Canonical's signed checksums, and checks pulled container identities. |
| `harness/publish.py` | Writes a bounded, text-only projection of the job's reports to `published/`, with secret scanning and a refusal manifest. |

`inputs/ubuntu-cloud-images-key.asc` is Canonical's public cloud-image
signing key. `inputs.py` checks its SHA-256 before importing it.

## Safety rules

These rules exist because the runner has `sudo` and the jobs delete files.

- **Owned state only.** A job creates exactly one directory on the data disk
  and records its device, inode, owner and mount in `allocation.json`.
  Cleanup opens every node through directory descriptors and checks it
  against that record before removing it. It refuses symlink swaps, foreign
  owners, other mounts and special files such as sockets, FIFOs and devices.
  The ownership marker is deleted last, so a refused cleanup can be retried.
- **Data disk contract.** `/mnt/storage` must be a separate, root-owned,
  non-shared-writable, read-write ext4 mount with at least 25 GiB free. If it
  is not, nothing is written; there is no root-disk fallback.
- **Process groups.** Each long command runs in its own session. When the
  command finishes, times out or the job is cancelled, the whole group gets
  SIGTERM, then SIGKILL after the grace period. The leader stays unreaped
  until then, so its group ID cannot be reused while it is still being signalled.
- **Host deltas fail closed.** After a job, the only new mounts allowed are
  `debugfs`/`tracefs` and a `/run/qemu` tmpfs bound to the package step that
  created it. Any other new, changed or removed mount, or any loop device
  change, fails cleanup.
- **Docker is restored first.** The original `daemon.json` is restored, or
  removed if there was none, and Docker is restarted on its original root
  before the per-job data is deleted. A config changed by someone else is
  never overwritten.
- **Inputs are pinned.** Every input has a digest and size. Downloads retry
  only on HTTP 429, 5xx and connection resets (4 attempts, 10/30/90 s
  backoff). A digest, size or signature mismatch fails at once.
- **Publication is text only.** Files are scanned for private keys and
  credentials before truncation. Serial logs are redacted line by line and
  rescanned. Binary files and images are never read for publication. Refused
  files are listed by size, hash and rule only.

## Run the tests

From `scripts/agent-test/`, on Linux:

```bash
umask 022
python3 -m unittest discover -s harness/tests -t .
```

The tests do not need root, Docker, libvirt or a data disk. They use
temporary directories and fakes, and never change real host configuration.
The process-group tests start real processes and require an init process
that reaps orphans (systemd on a host; `docker run --init` in a container).

## Origin

This library is a reduced version of `scripts/runner-control/` from the
`user/britel/runner-lifetime-control` qualification branch. That branch's
fixes are kept:

| Fix | Where |
|---|---|
| Docker 29's containerd store reports the manifest digest as the image `Id` | `inputs.image_identity_ok` |
| `systemctl reset-failed` before each Docker start, so the start-rate limit cannot refuse it | `docker_data.Transaction.start_info` |
| `o+x` only, on exactly the guest-disk path, with modes recorded and restored | `common.SearchGrant` |
| Python 3.10 needs `Path.stat`/`Path.lstat` patched in the Docker fixture | `tests/test_docker_data.py` |
| Storm guest disks on the data disk, not the 14 GB root disk | `common.GUEST_STORAGE` |

The Azure DevOps parity code, runner-lifetime observer, coverage replay and
tool provisioning were investigation-only and were not carried over.
