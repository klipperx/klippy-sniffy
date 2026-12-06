#!/bin/sh
# One-time setup for klippy-sniffy on runner3. Run with sudo:
#   sudo sh ~/sdr-fun/rx-only/setup-runner3.sh
#
#  1. installs the decoder tools (welle.io, readsb, ffmpeg, scipy, GNU Radio for TV), support for
#     other radios (RTL-SDR, Airspy via SoapySDR) and build tools
#  2. stops the readsb package's own service (it would grab the HackRF)
#  3. builds the RX-only libhackrf as the normal user and installs it system-wide
#  4. builds redsea (FM RDS decoder) into the user's ~/.local/bin
set -eu
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
USER_NAME=${SUDO_USER:?run with sudo from the normal account}
HERE=$(cd "$(dirname "$0")" && pwd)
as_user() { sudo -u "$USER_NAME" -H sh -c "$1"; }

echo "== 1. packages"
apt-get update
apt-get install -y welle.io readsb ffmpeg python3-scipy gnuradio gr-osmosdr git build-essential cmake pkg-config \
    rtl-sdr airspy python3-soapysdr soapysdr-tools soapysdr-module-rtlsdr soapysdr-module-airspy soapysdr-module-hackrf \
    libusb-1.0-0-dev libfftw3-dev meson ninja-build libsndfile1-dev libliquid-dev nlohmann-json3-dev

echo "== 2. readsb's own service off"
systemctl disable --now readsb 2>/dev/null || true

echo "== 3. RX-only libhackrf"
LIBNAME=$(dpkg -L libhackrf0 | sed -n 's|.*/\(libhackrf\.so\.[0-9]*\.[0-9]*\.[0-9]*\)$|\1|p' | head -1)
[ -f "/home/$USER_NAME/.cache/klippy-rx-only/$LIBNAME" ] || as_user "sh '$HERE/build-libhackrf.sh'"
WORK="/home/$USER_NAME/.cache/klippy-rx-only" sh "$HERE/install-libhackrf.sh"

echo "== 4. redsea (RDS decoder)"
as_user 'set -e; d=$HOME/.cache/redsea; rm -rf "$d"; git clone -q --depth 1 https://github.com/windytan/redsea.git "$d";
         cd "$d"; meson setup build >/dev/null; meson compile -C build >/dev/null;
         mkdir -p $HOME/.local/bin; cp build/redsea $HOME/.local/bin/; echo "redsea installed in $HOME/.local/bin"'

echo "== done. transmit is now refused by libhackrf on this machine."
