import json
import os
import shutil
import subprocess
import textwrap
import time

import pytest

from app.config import AppConfig, normalize_site_key
from app.models import DownloadJob

YTDLP_OUT_HDR = (
    'import sys, time\nfrom pathlib import Path\n'
    'out_dir = Path(sys.argv[sys.argv.index("-o") + 1]).parent\n'
)

@pytest.fixture
def cookie_txt():
    return lambda *rows, hdr="# Netscape HTTP Cookie File\n": hdr + "".join(
        f"{r[0]}\tTRUE\t/\tTRUE\t{r[3] if len(r) > 3 else 1999999999}\t{r[1]}\t{r[2]}\n" for r in rows)

@pytest.fixture
def test_config(tmp_path):
    (cookies := tmp_path / "cookies").mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(
        port=5000, data_dir=tmp_path / "data", downloads_dir=tmp_path / "downloads", cookies_dir=cookies,
        ytdlp_seed_path=tmp_path / "seed" / "yt-dlp", default_channel="stable", update_cron="0 4 * * *",
        max_concurrent_downloads=3, max_concurrent_per_site=1, max_concurrent_transcodes=1, transcode_threads=1,
        transcode_recommend_mb=250, max_live_duration_seconds=3600, ready_ttl_seconds=1800,
        cancelled_ttl_seconds=3600, active_ttl_seconds=21600, cleanup_interval_seconds=300,
        session_cookie_ttl_days=30, log_level="WARNING")
    cfg.ensure_directories()
    return cfg

@pytest.fixture
def write_script():
    def _write(path, body, *, mode=0o700, out_dir=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        hdr = YTDLP_OUT_HDR if out_dir else ""
        raw = body if isinstance(body, bytes) else (hdr + textwrap.dedent(body).lstrip("\n")).encode("utf-8")
        path.write_bytes(b"#!/usr/bin/env python3\n" + raw)
        path.chmod(mode)
        return path
    return _write

@pytest.fixture
def make_video():
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    def _make(path, *, duration=5, size="320x240", rate=24, vcodec="mpeg4", audio=True,
              audio_args=("-c:a", "aac", "-b:a", "128k"), extra=(), rotate=None):
        dst = path.with_name(f"_raw_{path.name}") if rotate else path
        ff = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        subprocess.run([*ff, "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={size}:rate={rate}",
                        *(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"] if audio else []),
                        "-c:v", vcodec, *(audio_args if audio else ()), *extra, str(dst)], check=True)
        if rotate:
            subprocess.run([*ff, "-display_rotation", str(rotate), "-i", str(dst), "-c", "copy", str(path)], check=True)
        return path
    return _make

@pytest.fixture
def ffprobe_json():
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe not installed")
    return lambda p: json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(p)], text=True))

@pytest.fixture
def seed_job():
    def _seed(qm, sid, jid, *, data=None, file_name=None, mkdir=True, keep_orig=False, **kw):
        kw.setdefault("site_key", normalize_site_key(kw.setdefault("url", f"https://example.com/{jid}")))
        if keep_orig and "filename" in kw:
            kw.setdefault("original_filename", kw["filename"])
        if data is not None and not file_name:
            kw.setdefault("final_size", len(data))
        qm._jobs[jid] = (job := DownloadJob(id=jid, session_id=sid, **kw))
        job_dir = qm.job_dir(jid)
        if mkdir or data is not None:
            job_dir.mkdir(parents=True, exist_ok=True)
            if data is not None:
                (job_dir / (file_name or job.filename)).write_bytes(data)
        return job, job_dir
    return _seed

@pytest.fixture
def age_path():
    def _age(p, s):
        t = time.time() - s
        for x in ([*p.rglob("*"), p] if p.is_dir() else [p]):
            os.utime(x, (t, t))
    return _age
