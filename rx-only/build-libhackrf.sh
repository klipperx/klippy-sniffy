#!/bin/sh
# Build the RX-only libhackrf (no sudo needed). Run on runner3:
#   sh rx-only/build-libhackrf.sh
# Then install it with:  sudo sh rx-only/install-libhackrf.sh
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
VERSION=v2026.01.3   # must match the installed libhackrf0 package (2026.01.3-1)
WORK=${WORK:-$HOME/.cache/klippy-rx-only}

rm -rf "$WORK" && mkdir -p "$WORK" && cd "$WORK"
git clone -q --depth 1 --branch "$VERSION" https://github.com/greatscottgadgets/hackrf.git
cd hackrf
git apply --verbose "$HERE/libhackrf-rx-only.patch"
cmake -S host/libhackrf -B build -DCMAKE_BUILD_TYPE=Release >/dev/null
cmake --build build -j"$(nproc)" >/dev/null
LIB=$(find build -name 'libhackrf.so.*.*.*' -type f | head -1)
grep -q "transmit is disabled in this RX-only build" "$LIB"
cp "$LIB" "$WORK/"
echo "built $WORK/$(basename "$LIB")"
