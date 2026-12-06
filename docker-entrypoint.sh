#!/bin/sh
set -eu

DATA_DIR="${DATA_DIR:-/data}"
DOWNLOADS_DIR="${DOWNLOADS_DIR:-/downloads}"
PORT="${PORT:-5000}"
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

case "$PUID" in
    ''|*[!0-9]*) echo "Error: PUID must be a non-negative integer (got '$PUID')" >&2; exit 1 ;;
esac
case "$PGID" in
    ''|*[!0-9]*) echo "Error: PGID must be a non-negative integer (got '$PGID')" >&2; exit 1 ;;
esac

mkdir -p \
    "$DATA_DIR/config" \
    "$DATA_DIR/yt-dlp" \
    "$DATA_DIR/session_cookies" \
    "$DATA_DIR/tmp/cache" \
    "$DATA_DIR/tmp/deno" \
    "$DATA_DIR/home"

mkdir -p "$DOWNLOADS_DIR" 2>/dev/null || true

export HOME="$DATA_DIR/home"
export XDG_CACHE_HOME="$DATA_DIR/tmp/cache"
export DENO_DIR="$DATA_DIR/tmp/deno"

if [ "$(id -u)" = "0" ]; then
    chown -Rh "$PUID:$PGID" "$DATA_DIR"
    # Non-fatal chown on DOWNLOADS_DIR so NFS/SMB NAS mounts with root_squash still start cleanly
    chown -h "$PUID:$PGID" "$DOWNLOADS_DIR" 2>/dev/null || true
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups \
        uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$PORT" --proxy-headers --timeout-graceful-shutdown 3
fi

exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$PORT" --proxy-headers --timeout-graceful-shutdown 3
