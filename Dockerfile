FROM mwader/static-ffmpeg:latest AS ffmpeg-bin
FROM denoland/deno:bin AS deno-bin

FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=5000 \
    DATA_DIR=/data \
    DOWNLOADS_DIR=/downloads \
    COOKIES_DIR=/cookies \
    YTDLP_SEED_PATH=/opt/yt-dlp/yt-dlp \
    TZ=UTC

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ffmpeg-bin /ffmpeg /ffprobe /usr/local/bin/
COPY --from=deno-bin /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Fetch the official standalone yt-dlp zipimport executable (bundles yt-dlp-ejs)
RUN mkdir -p /opt/yt-dlp /data /downloads /cookies \
    && python3 -c "import urllib.request; urllib.request.urlretrieve('https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp', '/opt/yt-dlp/yt-dlp')" \
    && chmod 755 /opt/yt-dlp/yt-dlp \
    && /opt/yt-dlp/yt-dlp --version

COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && groupadd -g 1000 appuser \
    && useradd -u 1000 -g 1000 -m -s /bin/sh appuser \
    && chown -R 1000:1000 /app /data /downloads /opt/yt-dlp

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"5000\")}/api/health', timeout=3)" || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
