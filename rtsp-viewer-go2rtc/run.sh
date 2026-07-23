#!/usr/bin/env sh
set -eu

APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ ! -x "$APP_DIR/bin/rtsp-bridge" ]; then
    "$APP_DIR/build.sh"
fi
exec python3 "$APP_DIR/rtsp-viewer.py" "$@"
