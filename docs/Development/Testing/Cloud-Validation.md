# Cloud build and unit validation

B.1 validates a clean candidate checkout on a fresh disposable Linux runner.
It is not the functional-image, guest E2E, or full-parity milestone. The
checklist below maps the recipes at baseline
`9089f7dccc6fd1bc4d78cfe86c9012e5f7822903`; it is not an execution result.
Record the actual candidate SHA, clean initial status, runner/task URL,
architecture, tool versions, exact commands and ordinary results for each run.
Missing required steps mean incomplete, not passed.

## Cargo feeds

`scripts/cloud-agent/setup.sh` accepts `TRIDENT_CARGO_FEED_MODE`:

| Mode | Behavior |
| --- | --- |
| `public` (temporary cloud-test default) | Uses crates.io through the existing Make `OVERRIDE_RUST_FEED=true` behavior. Requires neither `ADO_UMI_CLIENT_ID` nor Azure CLI; does not initialize the ADO token helper, authenticate to ADO, or access an Azure Artifacts feed. Errors stop setup without fallback. |
| `azure-artifacts` (explicit opt-in) | Preserves managed-identity login using `ADO_UMI_CLIENT_ID` and the existing narrow Cargo token helper. Authentication errors stop setup; there is no fallback. |
| `azure-artifacts-anonymous` | Uses the same checked-in Azure Artifacts source without login or token-helper installation. Requires an isolated Cargo home without configuration, credentials or Cargo token/provider environment variables. Setup supplies `$HOME/.cache/trident-cloud-agent/cargo-anonymous` when `CARGO_HOME` is unset. Anonymous access and availability of every locked version must be verified; this remains Azure Artifacts service-dependent. |

The workflow explicitly selects `public`, matching the user's temporary
cloud-test choice. This records that choice, not a formal corporate-policy
exception. Official release/pipeline feed settings and permissions are unchanged.
To select the retained authenticated path explicitly, set
`TRIDENT_CARGO_FEED_MODE=azure-artifacts` and supply the existing runner identity.

Run `bash scripts/cloud-agent/configure-cargo.sh --check` from the repository
root to validate mode prerequisites without changing files or authenticating.
The helper without `--check` regenerates the ignored `.cargo/config` through
the existing Make target. It does not change `.cargo/config.toml` or official
pipeline configuration. Use it only in the owned runner checkout, not a shared
developer checkout with a custom generated config.

Run `bash scripts/cloud-agent/test-configure-cargo.sh` for isolated mocked
selection/authentication-error regressions. These tests do not demonstrate
real feed authentication or package availability.
`bash scripts/cloud-agent/test-validate-go.sh` checks that both Go modules
record results even when one fails, without invoking the real Go toolchain.

Registry-based `cargo install` ignores project-local Cargo configuration.
The B.1 workflow therefore passes the absolute generated `.cargo/config`
explicitly with `cargo --config ... install` for each Rust build/test tool,
including its source replacement and credential provider.

Existing setup additionally requires Go, rustup, `GITHUB_PATH`, sudo-capable
package installation and a mounted `/mnt/storage`. Selecting a feed alone
does not make an arbitrary host a supported or disposable cloud runner.

## Initial x86_64 Linux parity checklist

All rows remain **not demonstrated by the consolidated baseline**. Reuse
these targets; do not download prebuilt candidate binaries or candidate images.

| Required work | Existing commands and inputs | Pass criterion / evidence |
| --- | --- | --- |
| Source formatting and Rust feature checks | `make check`, plus pipeline `cargo check --locked` and `cargo check --locked --all-features`; Black 24.1.0 `python3 -m black -v --check . --exclude "azure-linux-image-tools"`; `gofmt -l -s` for Go sources | Zero exit; no formatting drift. `make check` covers four Clippy default/all-feature/test combinations and all-feature client rustdoc. See `trident_rpms/check.yml`. |
| API schema | `make validate-api-schema` with the selected generated Cargo configuration | Generated schema matches the checked-in schema. |
| Unit tests and LLVM coverage | `make coverage-llvm`; install `cargo-nextest --locked --version 0.9.97` and `cargo-llvm-cov --locked --version 0.6.16` through the selected source | Actual nextest CI execution passes, `target/nextest/ci/trident_unit_tests.xml`, `target/lcov.info` and `target/coverage.json` exist; PR amd64 line coverage is **at least 70%**. Missing/invalid coverage is not a pass. |
| Coverage selection | Existing target uses workspace defaults, `--profile ci`, `--exclude pytest_gen`, and `COVERAGE_EXCLUDED_FILES_REGEX` | Preserve those selections and report exclusions. No all-features unit execution is implied. CI still executes this target when its separate coverage-publication/gate boolean is false. |
| Additional source-only test targets | `make test`; existing `scripts/cloud-agent/validate.sh` groups | Covers the ordinary workspace and all-feature `trident-client` test invocations. The existing full validator also includes the separate Tailor workspace; this is not evidence that Tailor is a Trident pipeline dependency. |
| License / NOTICE | `cargo deny --all-features --workspace check licenses` with cargo-deny 0.16.2; `make validate-notice` with cargo-about 0.9.2, `--features cli` | License and generated NOTICE checks pass. Install tools from the explicitly selected source, without fallback. |
| Shell / configuration source checks | `make check-sh`; `make validate-configs` | Every selected check executes successfully. Do not equate shell parsing with build or runtime success. |
| Candidate binaries | `make build` | Source-builds Trident, ACL agent and installer with `dangerous-options,grpc-preview` in release profile. Record toolchain, version and SHA256 for produced files. Pipeline uses internal `ms-prod-1.93`; existing cloud setup pins public 1.93.1. This difference is visible, not assumed equivalent. |
| Local-test RPMs | `make bin/trident-rpms.tar.gz` | Build from those source-built binaries using existing Azure Linux packaging; record base image digest, output RPM names/versions/architectures and SHA256. This fast local packaging injects host-built binaries and is **not** the official in-distro release build or attestation. |
| Go tools | `make go-tools bin/liveinstaller bin/attendedinstaller-simulator` | Existing targets build both modules and generate required protobuf/TLS inputs. `go-tools` includes isopatch. Record Go/protoc/plugin versions and produced file identities. |
| Go module source/unit tests | Existing validator generates protobuf/TLS inputs, runs `go test -mod=readonly ./...` in `tools`, then `go test -mod=readonly -vet=off ./...` in `tools/installer` | No package exclusions in the current validator. Installer vet remains an explicit existing deviation awaiting a separate product fix; disabling it is not full vet parity. Do not silently import unrelated fixes or report this gap as green. |

Both Go modules are attempted even if the first fails, with failure preserved.
The workflow also runs strict installer vet independently of module-test
failures, saves `installer-vet.log` and records its separate non-blocking
diagnostic outcome in `summary.json`; it is not included in the eight required
step totals. The mapped installer pipeline
(`azl_installer/build-installer-tools.yml:45,54`) calls
`make bin/liveinstaller` and `make bin/attendedinstaller-simulator`, whose
Make recipes use `CGO_ENABLED=0 go build`, not `go test` or `go vet`.
The existing source validator at baseline `9089f7d` explicitly uses
`go test -mod=readonly -vet=off ./...` for the installer module.
Keep that required invocation and the known separate #921 strict-vet issue
distinct; a failed probe is not a strict-vet pass or a new parity gate.
The cloud run records Go 1.25.5; the mapped installer job does not pin a Go
version in its YAML, so no baked-in toolchain equivalence is assumed. The opt-in
`TestFailureArtifactsSurviveVMCleanup` requires `TRIDENT_TEST_FAILURE_VM=1`
and local libvirt; its normal source/unit-run skip is visible, not evidence
of a failure-artifact VM pass or a full runtime-matrix pass.

Pipeline source paths in this table are under
`.pipelines/templates/stages/`. Unit coverage commands and the 70% assertion
are in `trident_rpms/unit-test.yml` and `trident_rpms/build-source.yml`.
`make coverage-llvm` reports the number but does not itself enforce the
pipeline's 70% assertion; a caller must execute that same gate explicitly.
The **78%** unit-plus-functional gate in
`common_tasks/coverage.yml` / `testing_functional/functional-testing.yml`
belongs to later functional validation, not unit-only B.1.

## Entry points and visible remaining gaps

- PR (`trident-pr.yml`) selects amd64 checks/unit/build, ARM64 build,
  Makefile validation and both Go tool modules. YAML has `trigger: none`;
  branch-policy invocation must be established separately.
- CI (`trident-ci.yml`) batches `main` pushes. Full validation
  (`trident-full-validation.yml`) is weekly and normally consumes staged RPMs;
  that historical artifact behavior is not used to obtain this candidate.
- ARM64, azl4 in-distro release RPMs, internal production toolchain, pipeline
  template service validation, CodeQL and path-filtered COSI schema/website/
  Tailor jobs require explicit applicability/results. An x86_64 source run
  does not stand in for them.
- Container preparation is inventoried for the later container milestone:
  existing `make docker-build`, release build containers, containerized E2E,
  and ACL-agent PostgreSQL/container support. Local-test RPM packaging already
  needs Docker. Record legitimate base/tool inputs and digests.
- Functional image production/VM fixtures, update/rollback, generated Storm
  VM/host/container matrices, ARM streaming, Azure resource integration and
  bare-metal lab runs remain separate milestones or specialized environments.
  Do not silently omit them from a final full-parity claim.

A milestone handoff must include expected/executed/pass/fail/skip/not-run
counts, named setup/build/source/unit/coverage results, JUnit and coverage
artifacts, input/output identities, feed mode and cleanup outcome. If feed
access or fresh-run provenance is blocked, record that blocker and preserve
the worktree and evidence. A successful wrapper is not acceptance evidence.

The first [B.1 run](https://github.com/microsoft/trident/actions/runs/47238253320)
selected authenticated Azure Artifacts, contrary to the temporary crates.io
choice, and stopped during managed-identity login with `AADSTS53003`. It
demonstrated clean candidate provenance but no build, unit or coverage pass.
That failed run remains historical evidence; it does not establish a failure
of public-mode execution. Complete B.1 acceptance remains pending.

The [first public-mode run](https://github.com/microsoft/trident/actions/runs/47241685261)
passed setup, source checks, license/NOTICE, candidate builds, config checks
and unit coverage (1,429 nextest cases passed; 78.49% unit line coverage).
It failed `TestUefiFallbackScriptMatchesLegacy`: the embedded copy lacked
three explanatory comments added to the authoritative legacy script in #934.
No shell behavior differed. The copy is synchronized without weakening the
verbatim-drift assertion. That run did not reach installer module tests or
strict vet; it is not a complete B.1 pass.
