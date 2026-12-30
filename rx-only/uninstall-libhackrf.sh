#!/bin/sh
# Reverse everything rx-only/install-libhackrf.sh does:
#   - remove the dpkg-divert, putting the packaged (stock) libhackrf back
#   - unhold the hackrf packages so apt can upgrade them again
#   - refresh the linker cache
# This is the exact inverse of the install script (it also accepts the old
# in-place .stock diversion, which install-libhackrf.sh --uninstall removes
# the same way).
#   sudo sh rx-only/uninstall-libhackrf.sh
set -eu
STOCK_DIR=/var/lib/klippy-rx-only        # where install-libhackrf.sh stashed the stock library
FULL_PATH=$(dpkg -L libhackrf0 | grep -E '/libhackrf\.so\.[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true)
[ -n "$FULL_PATH" ] || { echo "cannot find libhackrf in the libhackrf0 package" >&2; exit 1; }
TARGET="$FULL_PATH"

# Same removal install-libhackrf.sh uses: drop the RX-only file that sits at
# the real name, then let dpkg-divert move the stock file back to it (this
# also covers the old diversion that left a .stock file in the library path).
if dpkg-divert --list "$TARGET" | grep -q klippy-rx-only; then
    rm -f "$TARGET"
    dpkg-divert --package klippy-rx-only --rename --remove "$TARGET"
    echo "diversion removed; stock library restored to $TARGET"
else
    echo "no klippy-rx-only diversion on $TARGET (already uninstalled?)"
fi

apt-mark unhold hackrf libhackrf0 libhackrf-dev >/dev/null
ldconfig
rmdir "$STOCK_DIR" 2>/dev/null || true  # the install script created it; only remove if empty

# Prove it: the real library is back and is no longer the RX-only build.
[ -f "$TARGET" ] || { echo "libhackrf was not restored to $TARGET" >&2; exit 1; }
if grep -q "transmit is disabled in this RX-only build" "$TARGET"; then
    echo "$TARGET is still the RX-only build" >&2; exit 1
fi
echo "stock libhackrf restored (transmit possible again)"