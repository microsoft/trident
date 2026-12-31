---
sidebar_position: 1
---

# Requirements

Trident's dependencies.

## Build Dependencies

### Compilers

- Rust: latest stable
- Go: 1.25+

### Packages

- Ubuntu/Debian:

  ```bash
  sudo apt install build-essential pkg-config libssl-dev libclang-dev protobuf-compiler ca-certificates unzip
  ```

  Go tools consume the checked-in module under `proto/go`; building them does
  not require `protoc` or Go protobuf plugins. To update the bindings, run
  `python3 proto/go/generate.py`, which provisions the pinned generation tools.
  Rust builds still require the protobuf compiler.

  For RPM builds (run inside the Azure Linux build container, not on the
  Ubuntu host), additional packages are needed: `rpmdevtools`, `sed`,
  `perl`, and `selinux-policy-devel`.

- Docker (follow the instructions at [Install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu/))

## Test Dependencies

- Python 3.8+
- Python packages:

  ```bash
  # Use version 26.2 to avoid a breaking change
  # introduced in 26.4.
  sudo pip3 install virt-firmware==26.2
  ```

## Code Coverage Dependencies

- `cargo-llvm-cov`

  ```bash
  cargo install cargo-llvm-cov --locked
  ```

- `cargo-nextest`

  ```bash
  cargo install cargo-nextest --locked
  ```

