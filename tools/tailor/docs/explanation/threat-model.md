# Threat model

This document states what tailor defends against, and — just as importantly —
what it does not. It bounds the scope of the safety guards in the codebase so
contributors know which risks are in scope for a fix and which are explicitly
out of scope.

## Trust boundary

tailor is a developer/CI build tool. It runs on a **trusted host**, under a
**trusted operator**, against **trusted configuration** authored by that
operator or their team. It builds OS images by driving Image Customizer (IC)
inside a container runtime, and it performs a small number of privileged
filesystem operations (chowning and removing build artifacts that IC writes as
root inside the container).

The security posture follows from that boundary:

- **In scope:** preventing *accidents* — a misconfiguration, a bad path, or a
  bug in tailor turning a routine build into destructive action against the
  host. The motivating example is a cleanup step that, given a pathological
  build directory, could `rm -rf` an unintended location.
- **Out of scope:** defending against a **malicious operator** or **hostile
  configuration**. Someone who can edit `tailor.yaml`/`image.yaml`, pass
  arbitrary flags, or run arbitrary commands on the host can already do anything
  tailor could; tailor does not attempt to sandbox them from themselves. In
  particular, tailor does not defend against symlink/TOCTOU races engineered by
  an attacker who already controls the build directory, nor against a
  deliberately malicious base image or IC toolchain image.

If your deployment does not fit "trusted host, trusted operator, trusted
config" — for example, if you build attacker-controlled configuration on shared
infrastructure — you need an additional isolation layer (a disposable VM or
container per build) around tailor; tailor alone is not that boundary.

## What tailor guards against

These guards defend against the accident class above and are considered
load-bearing — treat a regression in them as a serious bug:

- **Never operate on the filesystem root or a system directory.** Before any
  build directory, writable tools directory, or writable RPM source is bound
  into the privileged container, tailor refuses paths that resolve to `/`, to a
  well-known system directory (`/usr`, `/etc`, `/home`, `/var`, …) or `$HOME`, or
  that contain the current working directory. The janitor likewise refuses to
  bind `/` to reclaim a child. This is what stops a stray build directory from
  exposing the whole host to a recursive delete. See
  `crates/tailor-exec/src/guard.rs`.
- **Single build per output directory.** A build takes an advisory lock on its
  output directory, so two concurrent builds cannot race on the shared stamp,
  hash-cache, and artifact writes. See `crates/tailor-exec/src/lock.rs`.
- **Atomic state writes.** Build stamps, the hash cache, and the published
  artifact are written to a temporary file and renamed into place, so an
  interrupted build cannot leave torn state a later run would trust. See
  `crates/tailor-core/src/atomic.rs`.
- **Scoped cleanup.** The janitor binds a target for chown or its parent for
  removal; removal refuses a parent resolving to `/`. A bound parent can still
  contain unrelated files. On SELinux hosts, janitors request `label=disable`
  without relabeling host files; IC is unchanged and janitors remain
  `Privileged: false`. A Fedora 43/Docker 29.8.2 probe with the janitor image
  ran as `system_u:system_r:spc_t:s0`, not `unconfined_t`; other engines may
  assign a different type. With a rootful daemon, container root can override
  ordinary file permissions within these writable binds; use a trusted janitor
  image. Tailor does not check for live loop devices or mounts before removal;
  do not clean live build trees.

## Supply-chain pinning

Because a moving tag is a reproducibility hazard, a normal build resolves
registry inputs to digests for that run and can reuse pins in an existing
`tailor.lock`. Writing/refreshing the lock with `tailor lock`/`update` requires
a binary built with the optional `lock-preview` feature. Named toolchains,
tools-dir sources, registry bases, and an **explicitly configured** janitor
image can be pinned; the built-in janitor and inline sources are not recorded.
Registry bases are still resolved before existing pins are reused, and strict
`build --locked` enforcement is not implemented. Digest pinning improves
consistency; it does not defend against a compromised registry account or
guarantee an offline build.

## Reporting

If you find a way for tailor to damage the host *from within its intended
trust boundary* — that is, an accident-class escape that a normal operator with
ordinary configuration could trigger — please report it. Findings that require
a malicious operator or hostile configuration are, by the boundary above,
outside tailor's model.
