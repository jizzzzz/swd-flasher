#!/bin/sh
# Rebuild the prebuilt test image attached to the GitHub release:
# Zephyr's samples/basic/blinky for the nRF54L15 DK, as dist/blinky_nrf54l15dk.hex.
#
# Needs a Zephyr workspace (west) and the Zephyr SDK. The release asset was built
# with Zephyr v4.5.0 (41d10b597304) and Zephyr SDK 1.0.1; the same versions give
# the same SHA-256 (checked on a Raspberry Pi 5 and in GitHub Actions).
#
# Usage: tools/build-blinky.sh [ZEPHYR_WORKSPACE]   (default: ~/zephyr-ws)
set -eu

ws=${1:-"$HOME/zephyr-ws"}
repo=$(cd "$(dirname "$0")/.." && pwd)
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT

cd "$ws"
echo "Zephyr: $(git -C zephyr describe --tags --always) ($(git -C zephyr rev-parse --short=12 HEAD))"
# The boot banner holds BUILD_VERSION, which Zephyr takes from `git describe`: a clone with
# tags gives "v4.5.0", one without gives the commit hash, and the images differ. Pin it to
# the 12-digit commit hash so every clone builds the published image.
west build -p always -b nrf54l15dk/nrf54l15/cpuapp zephyr/samples/basic/blinky -d "$build" \
  -- -DBUILD_VERSION="$(git -C zephyr rev-parse --short=12 HEAD)"

mkdir -p "$repo/dist"
cp "$build/zephyr/zephyr.hex" "$repo/dist/blinky_nrf54l15dk.hex"
cd "$repo/dist"
sha256sum blinky_nrf54l15dk.hex | tee blinky_nrf54l15dk.hex.sha256
