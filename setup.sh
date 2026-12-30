#!/bin/sh
# Create a Python venv for klippy-sniffy and install the pinned dependencies
# from requirements.txt, so the app doesn't depend on system pip state.
#
#   sh setup.sh [venv-dir]     (default: .venv next to this script)
#
# Then run the server with:  .venv/bin/python klippy-sniffy/server.py
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
VENV=${1:-$HERE/.venv}

python3 -m venv "$VENV" || {
    echo "python3 -m venv failed: on Debian/Ubuntu first run: sudo apt install python3-venv" >&2
    exit 1
}
"$VENV/bin/python" -m pip install -q -r "$HERE/requirements.txt"

echo "venv ready: $VENV"
echo "run the server with: $VENV/bin/python klippy-sniffy/server.py --port 8080"