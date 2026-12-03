#!/bin/sh
set -eu

DATA_DIR="${DATA_DIR:-/data}"
PORT="${PORT:-5000}"
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

mkdir -p \
    "$DATA_DIR/config" \
    "$DATA_DIR/downloads" \
    "$DATA_DIR/yt-dlp" \
    "$DATA_DIR/session_cookies" \
    "$DATA_DIR/tmp/cache" \
    "$DATA_DIR/tmp/deno" \
    "$DATA_DIR/home"

export HOME="$DATA_DIR/home"
export XDG_CACHE_HOME="$DATA_DIR/tmp/cache"
export DENO_DIR="$DATA_DIR/tmp/deno"

if [ "$(id -u)" = "0" ]; then
    chown -R "$PUID:$PGID" "$DATA_DIR"
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups \
        uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$PORT" --proxy-headers
fi

exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$PORT" --proxy-headers
