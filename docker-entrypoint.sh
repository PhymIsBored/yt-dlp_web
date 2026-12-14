#!/bin/sh
set -eu
: "${DATA_DIR:=/data}" "${DOWNLOADS_DIR:=/downloads}" "${PORT:=5000}" "${PUID:=1000}" "${PGID:=1000}"
for var in PUID PGID; do
    eval "val=\$$var"
    case "$val" in ''|*[!0-9]*) echo "Error: $var must be a non-negative integer (got '$val')" >&2; exit 1 ;; esac
done
for d in config yt-dlp session_cookies tmp/cache tmp/deno home; do mkdir -p "$DATA_DIR/$d"; done
mkdir -p "$DOWNLOADS_DIR" 2>/dev/null || true
export HOME="$DATA_DIR/home" XDG_CACHE_HOME="$DATA_DIR/tmp/cache" DENO_DIR="$DATA_DIR/tmp/deno"
set -- uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$PORT" --proxy-headers --timeout-graceful-shutdown 3
if [ "$(id -u)" = "0" ]; then
    chown -Rh "$PUID:$PGID" "$DATA_DIR"
    chown -h "$PUID:$PGID" "$DOWNLOADS_DIR" 2>/dev/null || true # non-fatal for root_squash NAS mounts
    set -- setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
