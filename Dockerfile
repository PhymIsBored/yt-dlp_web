FROM mwader/static-ffmpeg:latest AS ffmpeg-bin
FROM denoland/deno:bin AS deno-bin
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PORT=5000 TZ=UTC \
    DATA_DIR=/data DOWNLOADS_DIR=/downloads COOKIES_DIR=/cookies YTDLP_SEED_PATH=/opt/yt-dlp/yt-dlp
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tzdata && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1000 appuser && useradd -u 1000 -g 1000 -m -s /bin/sh appuser \
    && mkdir -p /opt/yt-dlp /data /downloads /cookies && chown 1000:1000 /data /downloads
COPY --from=ffmpeg-bin /ffmpeg /ffprobe /usr/local/bin/
COPY --from=deno-bin /deno /usr/local/bin/deno
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
RUN python3 -c "import hashlib, pathlib, urllib.request as req; \
base, dst = 'https://github.com/yt-dlp/yt-dlp/releases/latest/download', pathlib.Path('/opt/yt-dlp/yt-dlp'); \
req.urlretrieve(f'{base}/yt-dlp', dst); dst.chmod(0o755); \
sums = req.urlopen(f'{base}/SHA2-256SUMS', timeout=30).read().decode().splitlines(); \
exp = next(p[0] for ln in sums if len(p := ln.split()) >= 2 and p[1] == 'yt-dlp'); \
assert hashlib.sha256(dst.read_bytes()).hexdigest() == exp, 'yt-dlp checksum mismatch'" && /opt/yt-dlp/yt-dlp --version
COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh && chmod -R a+rX /app /opt/yt-dlp
EXPOSE 5000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request as r; r.urlopen('http://127.0.0.1:${PORT:-5000}/api/health',timeout=3)"
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
