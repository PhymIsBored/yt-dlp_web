# yt-dlp Web

A lightweight, self-hosted Docker web frontend for `yt-dlp` built with FastAPI, Server-Sent Events (SSE), and vanilla HTML/CSS/JS.

## Features

- **Instant Paste & Auto-Probe**: Paste any supported URL to automatically inspect title, thumbnail, available resolutions, playlists, and livestreams—or hit **Download** immediately with quick presets without waiting.
- **Per-Browser Queue Isolation**: Multi-user LAN ready—each browser maintains its own isolated download queue via an `HttpOnly` session cookie while sharing server-wide `yt-dlp` update settings.
- **Fair Global & Per-Site Concurrency**: Configurable global limit (`MAX_CONCURRENT_DOWNLOADS`) and per-domain limit (`MAX_CONCURRENT_PER_SITE`) so queuing many links from one website never blocks downloads from other websites.
- **Playlists**: Automatically detects playlists (`watch?v=...&list=...` lets you pick **Single video** vs **Full playlist**), groups items under a collapsible playlist card, and supports zero-overhead streaming **Download ZIP** across ready files.
- **Partial Video Clips (Before or After Download)**: Download specific start/end time ranges directly from a URL, or clip any already-downloaded video/audio right from the queue card using instant stream copy or frame-exact re-encoding.
- **Livestream Recording**: Supports **From now** or **From start (DVR)**, optional max duration caps, crash-safe MPEG-TS capture, and a **Stop & Save** button that cleanly finalizes everything recorded so far.
- **Server-Side HEVC + Opus Transcoding**: Shrink large videos directly on the server before or after downloading—with two pure-CPU modern presets (always encoding from the preserved original to prevent generational quality loss):
  - **HEVC Balanced**: `libx265` CRF 24, `hvc1`, max 1080p, `libopus` 128k (`.mp4`)
  - **HEVC Compact**: `libx265` CRF 29, `hvc1`, max 720p, `libopus` 64k (`.mp4`)
- **Resumable Cancellations**: Cancelling preserves `.part` files so clicking **Resume** continues from where it stopped; dismissing or stale TTL expiration (`CANCELLED_TTL_SECONDS`) cleans up partial files automatically.
- **Smart Retention & Cleanup**: Completed files (including the original when transcoded) remain available across page refreshes for re-downloading, re-transcoding, or clipping until you manually dismiss them or the stale TTL (`READY_TTL_SECONDS`, default 30 min) expires.
- **Automated `yt-dlp` Updates (`stable` / `nightly`)**: Switch channels live in Settings or update on a configurable 5-field cron schedule (`YTDLP_UPDATE_CRON`, default daily at `04:00`) using atomic binary replacement without interrupting running downloads.
- **Hybrid Cookies**: Bind-mount shared read-only `*.txt` Netscape cookie files into `/cookies`, and/or upload private per-browser cookie files via the UI with built-in export instructions.
- **Defense-in-Depth Security**: Built-in loopback SSRF-validating egress proxy (blocks redirects, manifests, and DNS rebinding to private/loopback/NAT64 IPs when `ALLOW_PRIVATE_URLS=false`), HMAC-signed thumbnail proxying with magic-byte verification, strict CSP/frame/MIME headers, per-domain cookie scoping with `0o600` atomic storage, and read-only container hardening.

## Quick Start (Docker Compose)

```bash
mkdir -p cookies data downloads
docker compose up -d --build
```

Then open `http://localhost:5000` (or your LAN host IP).

**Browser support:** Requires a modern browser supporting native CSS Nesting (Chrome/Edge 112+, Firefox 117+, Safari 16.5+).

> **Reverse Proxy & Exposure Guidance**: When deploying behind Caddy, Nginx, or Traefik with HTTPS, bind the container port to `127.0.0.1:5000:5000`, set `FORWARDED_ALLOW_IPS` to your reverse proxy IP/subnet (so `X-Forwarded-Proto: https` enables `Secure` session cookies and HTTPS origin checks), set `ALLOWED_HOSTS` to your public hostname(s) to mitigate DNS rebinding, and consider setting `ALLOW_SETTINGS_UPDATE=false` if untrusted users can reach the app.

### Volumes

| Host Path | Container Path | Purpose |
|---|---|---|
| `./cookies` | `/cookies:ro` | Shared read-only folder for Netscape `*.txt` cookie files |
| `./data` | `/data` | Lightweight persistent app state (settings, auto-updated `yt-dlp` binary, private session cookies) |
| `./downloads` | `/downloads` | Dedicated download & transcode staging directory (can be mounted on a NAS, separate HDD, or `tmpfs`) |

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `PORT` | `5000` | HTTP listen port (`1`–`65535`) |
| `TZ` | `UTC` | Timezone for cron update schedule & logs |
| `PUID` / `PGID` | `1000` | Unprivileged non-zero UID/GID used inside container (`0` is rejected) |
| `DATA_DIR` | `/data` | Persistent config, `yt-dlp` binary, and private session cookies path |
| `DOWNLOADS_DIR` | `/downloads` | Temporary download & transcode directory (separate from `DATA_DIR`) |
| `COOKIES_DIR` | `/cookies` | Shared read-only cookies bind mount |
| `YTDLP_CHANNEL` | `stable` | Initial `yt-dlp` channel (`stable` or `nightly`) |
| `YTDLP_UPDATE_CRON` | `0 4 * * *` | 5-field cron schedule for automatic `yt-dlp` updates |
| `MAX_CONCURRENT_DOWNLOADS` | `4` | Global max simultaneous downloads |
| `MAX_CONCURRENT_PER_SITE` | `2` | Max simultaneous downloads per website domain |
| `MAX_CONCURRENT_TRANSCODES` | `1` | Max simultaneous CPU HEVC transcodes |
| `TRANSCODE_THREADS` | `0` | Optional ffmpeg CPU thread cap (`0` = auto) |
| `TRANSCODE_RECOMMEND_MB` | `250` | Highlight **Shrink (HEVC)** on Ready videos larger than this (MB) |
| `TRANSCODE_TIMEOUT_SECONDS` | `7200` | Maximum duration for a single ffmpeg transcode (2 h) |
| `MAX_DOWNLOAD_FILESIZE_MB` | `16384` | Max file size per non-live download in MB (`0` = unlimited) |
| `MIN_FREE_DISK_MB` | `256` | Minimum free disk space required in `DOWNLOADS_DIR` before starting a download (`0` = disabled) |
| `MAX_LIVE_DURATION_SECONDS` | `14400` | Failsafe max recording cap for livestreams (4 h) |
| `READY_TTL_SECONDS` | `1800` | Max age for ready & downloaded files before auto-cleanup (30 min) |
| `CANCELLED_TTL_SECONDS` | `3600` | Max age for abandoned cancelled/failed partial files (1 h) |
| `ACTIVE_TTL_SECONDS` | `21600` | Safety cap for stuck active jobs (6 h) |
| `CLEANUP_INTERVAL_SECONDS` | `300` | Cleanup worker sweep interval (5 min) |
| `SESSION_COOKIE_TTL_DAYS` | `30` | Expiration for unused private session cookie folders |
| `ALLOW_PRIVATE_URLS` | `false` | Set `true` to allow probing/downloading URLs that resolve to private/LAN/loopback IPs |
| `ALLOW_SETTINGS_UPDATE` | `true` | Set `false` to prevent browsers from changing the `yt-dlp` release channel or triggering manual updates |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Comma-separated proxy IPs/CIDRs trusted for `X-Forwarded-*` headers |
| `ALLOWED_HOSTS` | *(empty)* | Optional comma-separated `Host` allowlist (e.g. `dl.example.com,localhost`) |
| `LOG_LEVEL` | `INFO` | Logging verbosity |

## Development & Tests

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pytest pytest-asyncio httpx
pytest -v
```
