#!/usr/bin/env bash
# Builds everything a storm e2e suite needs from this checkout, so each suite can run on its own on
# a fresh host and never reuses another suite's (or an older revision's) product code:
# the Trident RPMs, storm and tailor binaries, SSH key, recipe inputs and the base installer ISO.
#
# Usage: prepare-storm-e2e.sh <host|container> [--regular-images]
#   --regular-images  also builds the plain test image as regular.cosi and regular_v2.cosi.
#
# Prints the test-image directory to use with storm's --test-image-dir. Host and container images
# go to different directories, because both use the regular.cosi names.
set -euo pipefail

runtime=${1:?usage: prepare-storm-e2e.sh <host|container> [--regular-images]}
regular=false
[[ ${2:-} == --regular-images ]] && regular=true
manifest=tests/images/tailor/tailor.yaml

case "$runtime" in
host) image_dir=artifacts/test-image ;;
container) image_dir=artifacts/test-image-container ;;
*)
    echo "unsupported runtime: $runtime" >&2
    exit 2
    ;;
esac

targets=(bin/trident-rpms.tar.gz bin/storm-trident bin/tailor)
[[ $runtime == container ]] && targets+=(docker-build artifacts/test-image/trident-container.tar.gz)
# -B: the Makefile does not list every source file these targets are built from (the release
# binaries depend only on .cargo/config), so a plain make can package stale code.
make -B "${targets[@]}" >&2
make artifacts/id_rsa artifacts/id_rsa.pub >&2
"$(dirname "$0")/prepare-recipe-inputs.sh" azl3 amd64 --rcp >&2

# Tailor runs as the session user (its janitor hands Image Customizer's root-owned outputs back),
# so images, aliases and build state stay writable for later steps and suites.
mkdir -p "$image_dir"
# The container installer downloads the Trident container image from the served directory.
[[ $runtime == container ]] && cp artifacts/test-image/trident-container.tar.gz "$image_dir/"

bin/tailor --manifest "$manifest" bases download minimal_os_amd64 >&2
bin/tailor --manifest "$manifest" build --force trident-installer \
    -s "arch=amd64,distro=azl3,runtime=$runtime,scenario=base" --output-dir artifacts >&2

if $regular; then
    bin/tailor --manifest "$manifest" build --force trident-testimage \
        -s "arch=amd64,distro=azl3,runtime=$runtime,scenario=base,variant=plain" \
        --output-dir "$image_dir" --clones 2 >&2
    # Storm keeps existing derived update aliases (v3 and later), so drop any from earlier runs.
    rm -f "$image_dir"/regular_v*.cosi
    prefix="$image_dir/trident-testimage_amd64_base_${runtime}_plain_azl3_cosi"
    mv "${prefix}_clone0.cosi" "$image_dir/regular.cosi"
    mv "${prefix}_clone1.cosi" "$image_dir/regular_v2.cosi"
fi

echo "$image_dir"
