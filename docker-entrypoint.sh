#!/bin/sh
set -eu

DATA_DIR="${DATA_DIR:-/data}"
DOWNLOADS_DIR="${DOWNLOADS_DIR:-/downloads}"
PORT="${PORT:-5000}"
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

for var in PUID PGID; do
    eval "val=\$$var"
    case "$val" in
        ''|*[!0-9]*) echo "Error: $var must be a non-negative integer (got '$val')" >&2; exit 1 ;;
    esac
done

mkdir -p "$DATA_DIR/config" "$DATA_DIR/yt-dlp" "$DATA_DIR/session_cookies" \
    "$DATA_DIR/tmp/cache" "$DATA_DIR/tmp/deno" "$DATA_DIR/home"
mkdir -p "$DOWNLOADS_DIR" 2>/dev/null || true

export HOME="$DATA_DIR/home" XDG_CACHE_HOME="$DATA_DIR/tmp/cache" DENO_DIR="$DATA_DIR/tmp/deno"

set -- uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$PORT" --proxy-headers --timeout-graceful-shutdown 3
if [ "$(id -u)" = "0" ]; then
    chown -Rh "$PUID:$PGID" "$DATA_DIR"
    # Non-fatal chown on DOWNLOADS_DIR so NFS/SMB NAS mounts with root_squash still start cleanly
    chown -h "$PUID:$PGID" "$DOWNLOADS_DIR" 2>/dev/null || true
    set -- setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
