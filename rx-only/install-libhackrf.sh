#!/bin/sh
# Install the RX-only libhackrf in place of Ubuntu's, system-wide.
#   sudo sh rx-only/install-libhackrf.sh
#
# dpkg-divert moves the stock library out of the library path (so ldconfig can't
# pick it) and keeps package upgrades from silently putting it back; apt-mark
# hold stops upgrades to a new library version.
# Undo:  sudo sh rx-only/install-libhackrf.sh --uninstall
set -eu
STOCK_DIR=/var/lib/klippy-rx-only        # outside every library path
WORK=${WORK:-/home/${SUDO_USER:-runner3}/.cache/klippy-rx-only}
FULL_PATH=$(dpkg -L libhackrf0 | grep -E '/libhackrf\.so\.[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true)
[ -n "$FULL_PATH" ] || { echo "cannot find libhackrf in the libhackrf0 package" >&2; exit 1; }
DIR=$(dirname "$FULL_PATH")
NAME=$(basename "$FULL_PATH")
TARGET="$DIR/$NAME"

# Remove any klippy diversion (including the old one that left a .stock file in
# the library path), restoring the stock file to its real name first.
remove_diversion() {
    if dpkg-divert --list "$TARGET" | grep -q klippy-rx-only; then
        rm -f "$TARGET"
        dpkg-divert --package klippy-rx-only --rename --remove "$TARGET"
    fi
}

if [ "${1:-}" = "--uninstall" ]; then
    remove_diversion
    apt-mark unhold hackrf libhackrf0 libhackrf-dev >/dev/null
    ldconfig
    echo "stock libhackrf restored (transmit possible again)"
    exit 0
fi

NEW="$WORK/$NAME"
[ -f "$NEW" ] || { echo "missing $NEW: run build-libhackrf.sh first" >&2; exit 1; }
grep -q "transmit is disabled in this RX-only build" "$NEW" || { echo "$NEW is not the RX-only build" >&2; exit 1; }

remove_diversion
mkdir -p "$STOCK_DIR"
dpkg-divert --package klippy-rx-only --divert "$STOCK_DIR/$NAME" --rename --add "$TARGET"
install -o root -g root -m 0644 "$NEW" "$TARGET"
rm -f "$DIR/$NAME.stock"
ldconfig
apt-mark hold hackrf libhackrf0 libhackrf-dev >/dev/null

# Prove it: the soname link must resolve to the RX-only file, and no other
# libhackrf may be left anywhere in the library path.
[ "$(readlink -f "$DIR/libhackrf.so.0")" = "$TARGET" ] || { echo "libhackrf.so.0 does not point at $TARGET" >&2; exit 1; }
grep -q "transmit is disabled in this RX-only build" "$TARGET"
others=$(ldconfig -p | awk '/libhackrf\.so/{print $NF}' | xargs -r readlink -f | sort -u | grep -v "^$TARGET$" || true)
[ -z "$others" ] || { echo "other libhackrf copies still on the library path: $others" >&2; exit 1; }
echo "RX-only libhackrf installed: $TARGET (stock kept in $STOCK_DIR; hackrf packages held)"
