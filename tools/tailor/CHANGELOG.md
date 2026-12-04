# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Recursive conditional matrix axes, scoped fragments, and declaration-order
  child merging. Missing conditional coordinates do not match selectors;
  nested skip opt-in requires a local coordinate, exact cell, or paired dependency.

### Changed

- Matrix leaf labels must be YAML strings. Quote numeric, boolean, and null
  labels that earlier versions implicitly converted, for example `['3.0']`.

- `tailor lock`, `tailor update`, and `tailor build --locked` are now gated behind
  a new `lock-preview` Cargo feature and are **absent from default builds**.
  Lockfile *enforcement* (`--locked` failing on missing entries or drift) is not
  yet implemented, so the surface is held as a compile-time preview; build with
  `--features lock-preview` to opt in. (A build still reads an existing
  `tailor.lock` and honors its pinned digests.)

### Security

- Bump `rustls` 0.23.40 → 0.23.45 to clear
  [RUSTSEC-2026-0285](https://rustsec.org/advisories/RUSTSEC-2026-0285) (TLS 1.3
  handshake messages accepted across encryption-level boundaries).

### Fixed

- Exact cell lookup rejects ambiguous slug ownership, and dependency pins must
  be present on a conditional producer cell rather than silently ignored.

- The build-directory safety guard now resolves **symlinks** on existing path
  components before its checks. Previously a symlinked build/scratch dir (e.g.
  `/tmp/tailor-build -> /`) passed the root/system-directory/`$HOME` checks
  lexically, then `create_dir_all` and the read-write bind followed the symlink —
  letting Image Customizer's recursive delete target the real location. The guard
  now tests the symlink's true target.
- A `base: { image }` that resolves to a **compressed** producer output
  (`compression:`, a `.zst` artifact) is now rejected with a clear error instead
  of handing Image Customizer a base it cannot read. (`${inputs.*}`, which embeds
  the artifact as a plain file, is unaffected.)
- A registry (`oci`/`azureLinux`) base image now honors its **locked digest** at
  build time. Previously `tailor build` after `tailor lock` re-resolved the
  (possibly moving) tag and used the fresh digest, defeating the lockfile's base
  pin; the plan now uses the locked digest when one is recorded.

### Removed

- The unused `outputs[].name` field. It was accepted and documented as an
  output-basename template but never implemented (a no-op since the first
  release) and set by no known config. Because `outputs` rejects unknown fields,
  a config that still sets `name:` now gets a clear error instead of a silent
  no-op. It can be reintroduced as a real feature later.

## [1.2.0] - 2026-09-15

### Fixed

- `${inputs.<name>}` now resolves to a container-namespace path in the Image
  Customizer working copy tailor runs, so a consuming cell's `additionalFiles`
  (etc.) can `stat` the producer artifact inside the container. Previously the
  host path was written into the config and IC failed at build time with
  "no such file or directory" — while `validate`/`render`/`--dry-run` passed. The
  `render`/`export` golden keeps portable host paths for external pipelines.

### Added

- `validate` (the `✓` per image) and `list` (its section headings) now colorize
  their status output, matching the build status lines. As before, color follows
  `NO_COLOR` / `CLICOLOR_FORCE` / TTY detection — set `CLICOLOR_FORCE=1` to force
  colored output in CI logs (e.g. Azure DevOps, which renders ANSI). Documented
  under [CLI reference → Color output](docs/reference/cli.md).

## [1.1.0] - 2026-09-15

### Added

- `images.autoDiscover` in `tailor.yaml`: a list of workspace-root-relative
  directories whose `*/image.yaml` are also auto-discovered (e.g.
  `autoDiscover: [subproject/]` picks up `subproject/*/image.yaml`), on top of the
  default depth-1 scan. Paths must stay within the workspace root — `..` and
  absolute paths are rejected.

## [1.0.2] - 2026-09-11

### Added

- `tailor build <slug>` now accepts a cell slug as a positional argument: it
  builds exactly that cell of its owning image, as shorthand for
  `tailor build <image> --cell <slug>`. Positionals may still be image names, and
  an unrecognized positional gives a clear "no matching image or cell slug" error.

### Fixed

- `tailor validate` (and other non-build verbs) no longer reject a tools-dir
  image when `runtime.buildDirBase` is unset. The build path already defaults
  `buildDirBase` to `<output>/.tailor/build`; the validate-time check was a stale
  leftover of the old "buildDirBase is required" rule.

## [1.0.1] - 2026-09-11

### Changed

- `runtime.buildDirBase` is now optional: it defaults to `<output>/.tailor/build`,
  so tools-dir images (which need a writable scratch dir) build with no
  host-specific path. The build-directory guard no longer requires a separate
  filesystem — it rejects `/`, system directories, and `$HOME` instead — since
  Image Customizer keeps its overlays and mounts within `--build-dir`/`--tools-dir`.

## [1.0.0] - 2026-09-10

First stable release. The `tailor` CLI is now covered by the
[compatibility policy](COMPATIBILITY.md); the library crates remain internal.

### Added

- Compatibility policy (`COMPATIBILITY.md`) and threat model
  (`docs/explanation/threat-model.md`).
- Workspace-level `previewFeatures` opt-in for not-yet-stable features; signing
  is gated behind `previewFeatures: [signing]`.
- `tailor notice` prints tailor's MIT license and the embedded third-party
  license notices for every linked dependency.
- Documented exit-code taxonomy: `2` usage error, `1` build failure, `130`
  interrupted (SIGINT).
- `--clones` now produces distinct artifacts (`<slug>_clone<n>`), each with its
  own stamp, and always rebuilds.
- Crash-safe atomic writes for build stamps, the hash cache, and published
  artifacts.
- Single-build-per-output-directory advisory lock.

### Changed

- `tailor lock` freezes the current pins (idempotent); `tailor update`
  re-resolves every input to its latest digest. The configured janitor image is
  now pinned in `tailor.lock`.
- `schemaVersion` is enforced: a version newer than tailor supports is rejected.
- The build fingerprint folds in a build-schema version, so artifacts correctly
  rebuild after a tailor upgrade that changes build semantics.

### Fixed

- A `-s`/`--cell` selection meant for a consumer no longer excludes (or errors
  on) a transitively required producer cell.

### Removed

- The inert `injectFiles` image field (rejected if used).

## [0.8.0] - 2026-09-09

### Added

- Inter-image `inputs:` embedding and interpolation.

## [0.7.0] - 2026-09-09

### Added

- Inter-image dependencies with image-as-base references and build ordering.

## [0.6.0] - 2026-09-09

### Added

- zstd post-build output compression via `compression:`.

## [0.5.0] - 2026-09-09

### Added

- `tailor convert` for workspace-free Image Customizer conversion.
- Extra parameter passthrough for Image Customizer flags.

### Fixed

- RPM source fingerprinting and writable RPM farm handling.
- Same-device build directory defaults for conversion.

## [0.4.0] - 2026-07-20

### Added

- `tailor export` for configs-only exports, including `--check`.
- `--build-dir-base` support for builds.

## [0.3.0] - 2026-07-14

### Fixed

- Cleanup container target binding and native-architecture execution.

## [0.2.0] - 2026-07-10

### Added

- Managed tools directory support.
- Local container image support through pull policy.
- End-to-end signing flow and signing executor support.

### Changed

- Hardened Image Customizer container mounts and host path handling.
- Improved base hashing performance and observability.

## [0.1.0] - 2026-06-23

### Added

- Initial tailor CLI, runtime, documentation, and tests.

