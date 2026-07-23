#!/usr/bin/env sh
set -eu

APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$APP_DIR/bin"
cd "$APP_DIR/bridge"
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" \
    -o "$APP_DIR/bin/rtsp-bridge" .
printf 'Built %s\n' "$APP_DIR/bin/rtsp-bridge"
