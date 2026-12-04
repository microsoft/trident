---
sidebar_position: 5
---

# Functional Tests

The pytest suite in `tests/functional_tests/` runs Python cases and Rust
functional tests inside an Azure Linux VM. Use an isolated environment:
these tests modify disks, filesystems, mounts and OS configuration.

## Prerequisites

Use a Linux host with libvirt/QEMU, Docker, [oras](https://oras.land/),
Go 1.24+ and Python 3.8+. Image building and guest tests require root access.

```bash
pip3 install -r tests/functional_tests/requirements.txt
```

## Build and run

Build the Azure Linux 3 QCOW2 image using Image Customizer:

```bash
./tests/images/testimages.py download-image baremetal
sudo ./tests/images/testimages.py build trident-functest --output-dir ./artifacts
```

The download supplies the MCR base image. Configuration
`tests/images/trident-functest/base/baseimg.yaml` produces
`artifacts/trident-functest.qcow2`.

```bash
make functional-test
make patch-functional-test  # Update binaries and rerun on the existing VM
make functional-test FILTER="custom/test_trident_e2e.py -k test_name"
```

The full target builds dependencies, creates a VM, uploads binaries and runs
pytest. To build dependencies individually:

```bash
make bin/virtdeploy
make build-functional-test-cc
make generate-functional-test-manifest
```

### VM selection

Pass fixture options through `FUNCTIONAL_TEST_EXTRA_PARAMS`:

| Option | Default for a new environment |
| --- | --- |
| `--virtdeploy-namespace` | `virtdeploy` |
| `--virtdeploy-network` | `192.168.242.0/24` |
| `--functional-base-image` | Repository `artifacts/trident-functest.qcow2` |

An explicit image path must exist; it expands `~` and resolves relative to
the caller's working directory. Make still builds its normal prerequisites.

```bash
make functional-test \
  FUNCTIONAL_TEST_EXTRA_PARAMS="--virtdeploy-namespace functional-run --virtdeploy-network 192.168.243.0/24 --functional-base-image /path/to/trident-functest.qcow2"
```

### Reuse and cleanup

Creation caches the VM address, namespace, network and resolved image path.
`--reuse-environment` restores that selection. Explicit options must match
cached values, including the exact network string; missing or mismatched
metadata requires recreating the environment.

Retain the pytest cache and pass `--test-dir` pointing to the existing test
directory, including `known_hosts`. Both Make targets default to
`/tmp/trident-test` and pass `--keep-environment`; the patch target also
passes `--reuse-environment`. Legacy caches without namespace metadata work
with the default namespace when selection options are omitted, with a warning.

The fixture downloads coverage before cleanup. Without `--keep-environment`,
it runs `bin/virtdeploy clean --namespace <selected-namespace>` and clears
cached metadata after success. Cleanup errors propagate and retain the cache.
With `--keep-environment`, the caller owns subsequent VM cleanup.

Use namespaces that do not prefix another namespace followed by `-`;
the current cleanup implementation selects resources by namespace prefix.

## Adding tests

Python cases live in `tests/functional_tests/custom` and use the `vm` fixture
from `conftest.py`.

Put Rust cases in a `functional_test` module behind the `functional-test`
feature and annotate each case with `#[functional_test]` from `pytest_gen`:

```rust
#[cfg(feature = "functional-test")]
#[cfg_attr(not(test), allow(unused_imports, dead_code))]
mod functional_test {
    #[functional_test]
    fn test_case() {
        // Exercise the behavior under test.
    }
}
```

The macro registers `pytest::TestCaseMetadata` through `inventory`.
Trident's `pytest` subcommand, enabled by `pytest-generator`, collects this
metadata into `tests/functional_tests/ft.json`.

The pytest `pytest_collect_file` hook reads the manifest. `FuncTestCollector`
and `RustModule` traverse its crate/module tree and create pytest functions.
Each function uses `RunnerTool(vm).run(crate, module_path_and_test_case)` to
execute the selected Rust case inside the VM.
