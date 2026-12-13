from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from app.config import AppConfig


@pytest.fixture
def test_config(tmp_path: Path) -> AppConfig:
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(
        port=5000, data_dir=tmp_path / "data", downloads_dir=tmp_path / "downloads",
        cookies_dir=cookies_dir, ytdlp_seed_path=tmp_path / "seed" / "yt-dlp",
        default_channel="stable", update_cron="0 4 * * *",
        max_concurrent_downloads=3, max_concurrent_per_site=1, max_concurrent_transcodes=1,
        transcode_threads=1, transcode_recommend_mb=250, max_live_duration_seconds=3600,
        ready_ttl_seconds=1800, cancelled_ttl_seconds=3600, active_ttl_seconds=21600,
        cleanup_interval_seconds=300, session_cookie_ttl_days=30, log_level="WARNING",
    )
    cfg.ensure_directories()
    return cfg


@pytest.fixture
def write_script():
    def _write(path: Path, body: str | bytes, *, mode: int = 0o700, header: str = "") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = body if isinstance(body, bytes) else (header + textwrap.dedent(body).lstrip("\n")).encode("utf-8")
        path.write_bytes(b"#!/usr/bin/env python3\n" + payload)
        path.chmod(mode)
        return path

    return _write


@pytest.fixture
def make_video():
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    def _make(
        path: Path, *, duration: int = 5, size: str = "320x240", rate: int = 24, vcodec: str = "mpeg4",
        audio: bool = True, audio_args: tuple[str, ...] = ("-c:a", "aac", "-b:a", "128k"),
        extra: tuple[str, ...] = (),
    ) -> Path:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={size}:rate={rate}",
            *(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"] if audio else []),
            "-c:v", vcodec, *(audio_args if audio else ()), *extra, str(path),
        ]
        subprocess.run(cmd, check=True)
        return path

    return _make


@pytest.fixture
def ffprobe_json():
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe not installed")

    def _probe(path: Path) -> dict:
        cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
        return json.loads(subprocess.check_output(cmd, text=True))

    return _probe
