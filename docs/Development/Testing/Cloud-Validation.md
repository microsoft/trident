# Cloud build and unit validation

The B.1 workflow builds a clean source checkout and runs x86_64 source, unit
and coverage checks on the disposable `trident-github-runner-ubuntu2204-amd64`
1ES pool. Runs have a 120-minute timeout and per-branch concurrency.

## Running

Push to `user/britel/trident-test-baseline` to run
`.github/workflows/cloud-build-validation.yml`. Validation starts
when the push changes a selected workflow/build file and includes `[b1-run]` in the
commit message. Manual dispatch becomes available once the workflow is on
the default branch. Check the Actions budget before triggering a run.

Use `[b2-run]` for the functional profile (or dispatch profile `functional`).
It builds the repository QCOW2 recipe from a digest-recorded public MCR base,
runs the full functional set, collects combined unit/functional coverage at
the pipeline's 78% gate, and runs `make patch-functional-test` on the retained VM.
The collected-case manifest includes every enabled Rust and Python case;
`custom/test_trident_e2e.py` currently contains only disabled reference code.
Artifacts separate first/rerun JUnit, VM identity, coverage, and failure/signal
cleanup probes. The 150-minute job requires nested KVM on a fresh disposable
host; each phase takes a host lock and checks its run-owned state.
Actions checkpoints preserve image, first-pass, coverage and rerun evidence
before the next phase. Bounded host/resource and route/link snapshots identify
the last completed phase if a runner disconnects.
Build output, reports and guest storage use run-owned directories on `/mnt/storage`;
`target` is bind-mounted before source validation.
The profile explicitly passes `virtdeploy create-one --storage-directory`
through `--virtdeploy-storage-directory` to the functional fixture. Its two
namespace pools live under the run's `guest-storage` directory, directly on
the data disk. Without this option, virtdeploy retains its `/var/lib` defaults.
Custom storage requires an existing canonical directory and absent namespace
targets; reuse rejects a changed selection before touching the VM. Cleanup
checks the exact recorded pool targets, not just their names.
Custom creation rejects an existing namespace before teardown. Native
`virtdeploy clean` must receive the same `--storage-directory`; libvirt removes
the owned pool directories. The profile verifies raw CLI storage-switch
rejection on the retained VM and reuses its namespace for both cleanup probes,
exercising create, clean and create again without changing the functional cases.

The checked-in SSH helpers supply the functional calls. Compared with
`platform-tests` main `63dc0a49612e4526e1d16ee787ac9f161dc56a05`, the upstream
copies add an unused `encoding` argument; no functional caller supplies it.
The cloud profile uses the repository copies without an ADO overlay.

Setup requires Go, rustup, Docker, `GITHUB_PATH`, sudo-capable package
installation and a mounted `/mnt/storage`.

### Cargo source

Set `TRIDENT_CARGO_FEED_MODE` for `scripts/cloud-agent/setup.sh`:

| Mode | Setup |
| --- | --- |
| `public` (temporary default) | Uses crates.io through Make's `OVERRIDE_RUST_FEED=true`. The workflow explicitly selects this mode. |
| `azure-artifacts` | Set `ADO_UMI_CLIENT_ID` to the runner identity. Setup logs in and installs the Cargo token helper. |
| `azure-artifacts-anonymous` | Uses the checked-in feed with an isolated Cargo home. Setup defaults to `$HOME/.cache/trident-cloud-agent/cargo-anonymous`; existing config, credentials and token/provider variables are rejected. Locked package versions must already be available anonymously. |

Each mode stops on errors. The helper regenerates the ignored `.cargo/config`;
use an owned checkout because this replaces any custom generated configuration.
Official release/pipeline feed settings remain unchanged.

```bash
bash scripts/cloud-agent/configure-cargo.sh --check  # Check prerequisites
bash scripts/cloud-agent/configure-cargo.sh          # Configure selected source
bash scripts/cloud-agent/test-configure-cargo.sh     # Mocked source/auth cases
bash scripts/cloud-agent/test-validate-go.sh         # Mocked module-failure cases
```

Registry-based `cargo install` ignores project-local configuration. Pass the
generated file explicitly: `cargo --config "$PWD/.cargo/config" install ...`.

## Pipeline mapping

Pipeline templates below are under `.pipelines/templates/stages/`.

| Checks/builds | Commands | Pipeline reference |
| --- | --- | --- |
| Formatting and Rust features | `validate.sh format`, `make check`, `cargo check --locked`, `cargo check --locked --all-features` | `trident_rpms/check.yml` |
| Schema and Rust tests | `make validate-api-schema`, `make test` | Existing source-validator recipes; includes all-feature client tests |
| Unit coverage | `make coverage-llvm` | `trident_rpms/unit-test.yml`, `trident_rpms/build-source.yml` |
| License / NOTICE | `cargo deny --all-features --workspace check licenses`, `make validate-notice` | Existing license/NOTICE recipes |
| Shell / configuration | `make check-sh`, `make validate-configs` | Existing source/configuration recipes |
| Binaries / local-test RPMs | `make build`, `make bin/trident-rpms.tar.gz` | Release profile with `dangerous-options,grpc-preview`; host-built binaries packaged for local tests |
| Go tools | `make go-tools bin/liveinstaller bin/attendedinstaller-simulator` | `building_tools/building-tools.yml`, `azl_installer/build-installer-tools.yml` |
| Go modules | In `tools`: `go test -mod=readonly ./...`; in `tools/installer`: `go test -mod=readonly -vet=off ./...` | Source validator; attempts both modules and retains failures |
| Tailor | `bash scripts/cloud-agent/validate.sh tailor` | Separate workspace source checks |

Run validator groups with `bash scripts/cloud-agent/validate.sh <group>`;
omit the group to run all. Coverage uses nextest 0.9.97, llvm-cov 0.6.16,
the CI profile, workspace defaults, `--exclude pytest_gen` and
`COVERAGE_EXCLUDED_FILES_REGEX`. The workflow enforces **70% unit line coverage**;
the later combined unit/functional gate is 78%.

Strict installer `go vet ./...` runs as a separate diagnostic and saves
`installer-vet.log`. Its known `Errorf` failure is tracked in #921. The installer
pipeline builds with `CGO_ENABLED=0 go build`; its source-test baseline uses
`-vet=off`. The VM fixture `TestFailureArtifactsSurviveVMCleanup` requires
`TRIDENT_TEST_FAILURE_VM=1` and local libvirt, so ordinary unit runs skip it.

## Current result and remaining work

[Run 47247743391](https://github.com/microsoft/trident/actions/runs/47247743391)
passed all eight required B.1 steps at
`d368f455515bcf89791968c7b211cce186500789`: 1,429 Rust tests, 425 tools Go
passes plus the opt-in VM skip, 64 installer Go passes, and **78.49% unit line
coverage**. The separate strict-vet diagnostic failed as described above.
That run also included the cleanup-safety fix in
[microsoft/trident#1033](https://github.com/microsoft/trident/pull/1033).

The [artifact](https://github.com/microsoft/trident/actions/runs/47247743391/artifacts/15802306020)
contains candidate/toolchain/base-image/output/RPM identities, both Go JSON
streams, JUnit, coverage and diagnostic results. The run used Rust 1.93.1,
Tailor Rust 1.98.1 and Go 1.25.5. Official builds use the internal
`ms-prod-1.93` toolchain and in-distro packaging.

[Run 47592455676](https://github.com/microsoft/trident/actions/runs/47592455676)
passed B.2 at `161fd34969636d624e74c8b50b1148a6b8bf42d8`: all 204 cases
passed in both first execution and the same-VM rerun, with **84.45% combined
line coverage** against the unchanged 78% gate. Raw CLI storage-switch rejection,
native normal/failure/SIGTERM cleanup and final unmount passed. Guest files
remained on data; root free space never fell below 6,120,517,632 bytes through
coverage and rerun. The historical 37m03s runner-loss cause remains unproven.

B.3 preparation adds optional Storm scenario arguments `--namespace`,
`--network` and `--storage-directory`. Omitted arguments retain the existing
namespace, IPv4 subnet and storage behavior. Cloud callers must select a
unique run-and-scenario namespace, a route-checked IPv4 subnet and an owned
directory on the data disk; cleanup carries the same storage selection.

`scripts/cloud-agent/build-e2e-cohort.py` prepares the initial installer ISO
and two distinct regular COSI clones from the current clean candidate.
It pins public base/customizer/builder image digests, builds Azure Linux 3
binaries and RPMs, disables producer downloads, and records output hashes,
package identity and clone filesystem UUIDs. Its output directory is
`/mnt/storage/trident-e2e-RUN-ATTEMPT/cohort`; only the sibling `reports`
directory is intended for report publication. Image-builder outputs may
contain private test keys and must not be uploaded wholesale.
Before candidate RPM compilation, a stock COSI probe from the same pinned base
rebuilds its policy store and records the actual base policy package version.
This probe is not a guest cohort or container-validation result.
Cloud-only derived configs preserve that policy version instead of installing
the legacy installer policy/devel additions. Original image definitions and
recipes are unchanged; copied config files, scripts and derived YAML are
hashed in the cohort record. No installer hook compiles policy from devel files.
The candidate's packaged Trident module is explicitly installed and the store
rebuilt with failures propagated. A finalization hook verifies expected and
actual executable labels after MIC's normal `setfiles`, before output conversion.
The cohort selects `TRIDENT_IMAGE_BUILD_DIRECTORY` and `TMPDIR` beneath that
run directory. Image Customizer receives distinct data-backed build directories
for each output; when the optional setting is absent its `/tmp` default is
unchanged. This does not move global Docker storage.
The root Docker context excludes generated `target` and `artifacts` directories;
otherwise Docker copies their data-disk contents into its root-disk cache.
A native Docker bind-context probe verifies those exclusions and required Cargo
inputs before the RPM builder; packaged binaries/RPMs under `bin` remain inputs.
Packaging derives from the freshly built current-run compiler image rather than
installing a duplicate toolchain on root. Admission rejects existing run tags and
checks source/context/toolchain provenance labels, image IDs and shared layers.
Native missing/mismatched-label controls precede binary compilation; normal RPM
dependency checks remain enabled.
The optional `--phase rpms` and `--phase images` boundary allows a small RPM
checkpoint before image generation. Continuation verifies this exact run and
attempt, clean candidate source, recipe/RPM/binary/base hashes and an empty
cohort output directory; it cannot consume a prior run's cached cohort.
Storm no longer publishes its private VM access key on failure; the explicit
`--dump-ssh-key` local debugging option is unchanged and must point outside
published reports. Failure disk images are also local debugging outputs, not
allowlisted cloud reports.
`scripts/cloud-agent/run-e2e.py` runs `base_vm-host` with the CI ring,
`--pipeline-run`, no case filter and explicit owned resources.
It stages exclusive, byte-verified COSI copies in the owned data directory;
root-owned MIC outputs stay immutable without protected-hardlink exceptions.
Acceptance requires all 32 source-selected nonoptional cases to pass and all four
conditional diagnostics to be accounted for; pending/not-run cases fail.
Its `--verify-secure-boot` scenario argument additionally checks the installed
guest's `SecureBoot=1`, `SetupMode=0` EFI variables and TPM resource-manager
device without changing default scenario behavior. Only bounded JUnit,
console and explicitly prefixed installer-loop diagnostics enter published
reports; raw serial/configuration and broker disk/key outputs remain local.
Host setup installs pinned `virt-firmware` for the privileged interpreter,
checks its root-owned executable/version/help through actual sudo resolution,
and initializes a private copy of the selected stock OVMF NVRAM template before
image expense. This does not relax sudo PATH or modify the stock template.
The optional image-scoped diagnostic checks policy/module presence and executable
labels without creating or formatting files from the service shell domain.
Its exec wrapper preserves the service PID and a bounded child directly observes
that PID's executable and SELinux context. The wrapper captures kernel process
start ticks before exec; sampling verifies that identity and systemd's
`ExecMainPID` before accepting a single matching PID/start/context record.
Missing, changed or contradictory observations fail diagnostic quality.
Diagnostic acceptance requires the
actual `trident_t` context, not an inference from a mount child or shell context.
Stock image admission checks the RPM-owned `mkswap` path, mode and build-context
availability before RPM compilation. Final MIC admission checks the helper's
expected and actual label after normal relabeling. Neither is proof of runtime
lookup or execution permission. Rejected RPM match counts retain up to four
sanitized records plus fixed-alias canonical file/owner identities, so zero
matches and merged-/usr aliases remain distinguishable without relaxing the
exact-one admission check. The matched util-linux RPM's regular `100644`
`/usr/share/bash-completion/completions/mkswap` record is classified as data,
not a helper; changed modes/layouts, unsupported records and multiple helper
records still reject without deduplication. A failed stock image command is recorded before
propagating its original exit status.
The bounded observer separately records the
actual Trident/repart PID, start identity and parent linkage, and streams only
PATH values restricted to standard system binary directories. Other environment
entries are never published. Targeted repart/mkswap audit queries retain only
allowlisted access fields, with record/byte/time bounds and explicit query/filter
status. Missing/raced identities, redacted PATH values and failed audit queries
fail observation quality without changing the primary Trident invocation.
Canonical helper/repart device, inode, mode and actual/expected labels are
retained, with repart's file identity tied to the sampled executable/PID/start.
Existing libselinux-utils `selinuxexeccon` and `compute_av` query the loaded
kernel's transition and narrow helper/loop-control access decisions without
changing contexts or adding packages. Installed package versions remain
separate from those loaded-policy observations. Query failure is not a denied
permission result. Raw ausearch no-match is genuinely empty output/exit 1;
only that query status with the empty-input filter status is accepted.
Timeouts, unexpected stderr, malformed records and empty successful queries
remain failed quality. No helper execution or guest acceptance is inferred.
Computed loaded-kernel evidence is a separate, explicitly expected track:
it requalifies the actual Trident PID/start/MainPID/domain and canonical
repart/mkswap file identities and labels before and after the queries.
`computedPolicyObservationPassed` cannot satisfy `helperObservationPassed`,
which still requires a complete observed child snapshot. The computed worker
runs independently so its tool queries do not postpone the child scan.
Child observation failures retain a bounded category (`not-seen`, `raced`,
`parent-exited` or `query-failed`), not an inferred policy defect.
The exact no-added-package base first runs external Bash query fixtures
(empty exits 0/1/2 and multiwrite stderr/exit 7), recording Bash and installed
tool versions before policy/RPM/image expense. Stock scope explicitly leaves
the audit contract unqualified because the pinned stock image has no audit
package. The derived installer requires the full installed scope at final
MIC customization, after its unchanged normal audit package installation and
relabeling and before final policy/label admission. That scope fails if audit
is missing and checks real ausearch with controlled `/dev/null` input; no
package, policy or default recipe is changed. The stderr descriptor holds its
process substitution open; its PID is captured before invoking any external
query. These controlled-input contracts are not guest audit absence or loaded-policy
proof.
An optional formatter-only fixture first checks the existing native compiler
and SELinux headers during source preflight. No dependency is installed:
missing headers/compiler or failed public 3.6 ABI checks explicitly record
`not-qualified`, leaving the loaded-query path capture-only with unchanged
strict acceptance. Compilation alone is not formatter qualification.
When available, the no-added-package stock probe checks the exact installed
3.6 utility/library package owners, ELF ABI and SHA-256 identities before and
after invoking the real utility with controlled API decisions. Injection is
process-local to fixture children; their class/permission files are privately
owned scratch and removed with the fixture files. Neither host policy nor
Trident queries receive the injection. Nonzero vectors, literal `null`, auxiliary
records, unknown bits and real utility error statuses exercise the installed
formatter, not loaded decisions. Literal-null normalization is fixture-only:
runtime capture still rejects it until separately qualified acceptance is
reviewed. Bounded query-output shapes and safe values survive parser rejection;
unexpected stderr is identified as a wrapper marker, not raw utility output.
Actual loaded vectors and complete before/after identity qualification remain
separate requirements, regardless of fixture success.
The computed worker still attempts after-query input requalification when a
query/parser fails, without turning that failed query into passed quality.
Libmount/loop-device diagnostics and mount audit records remain observations of
Trident's own mount invocation. No security policy is relaxed.
Probe failures remain explicit and prevent diagnostic acceptance, but do not
stop Trident's own invocation. Debug output is enabled only for Trident,
not the separate pre/post shell probes.
The cloud COSI producer opts into sequential clone builds. Default builder
parallelism is unchanged. Raw clone metadata is saved before strict UUID,
package and OS-cohort validation, so rejected input identities remain
available without publishing image bytes or relaxing acceptance.
This preparation is not an enabled-profile acceptance result. New-source
Linux validation, installed CLI contracts, image builds and B.3 VM matrices
remain pending.

The optional `bin/storm-trident script e2e-matrix ci --catalog-file NEW.json`
exports the installed binary's selected VM scenarios, runtime/installer choices
and registered case identities without executing the cases. The default command
without this option still emits the existing Azure DevOps variables. Catalog
generation rejects unknown rings, empty or duplicate selections and existing
output files. The selected CI contract is 16 host and 14 container scenarios,
729 registered cases; PR selection is 11 host and 13 container scenarios,
579 registered cases. Registration is not evidence that those cases ran.
The cloud driver's installed-CLI preflight saves both catalogs and their
producer binary hash, rejecting profile-selection/installer mismatches and
missing or duplicate registrations before building the cohort.

Later milestones cover container preparation and E2E execution.
Full parity also requires ARM64, official release builds,
applicable CodeQL/schema/website/template checks, Azure integration and lab
profiles. PR jobs are selected by `trident-pr.yml`; CI batches `main` pushes,
and `trident-full-validation.yml` runs weekly.

Runs retain their results as Actions artifacts. B.2 removes its guests after
execution; the 1ES pool owns runner disposal.
