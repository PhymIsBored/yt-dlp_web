from __future__ import annotations

from pathlib import Path

import pytest

from app.config import AppConfig


@pytest.fixture
def test_config(tmp_path: Path) -> AppConfig:
    data_dir = tmp_path / "data"
    downloads_dir = tmp_path / "downloads"
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    seed_path = tmp_path / "seed" / "yt-dlp"
    cfg = AppConfig(
        port=5000,
        data_dir=data_dir,
        downloads_dir=downloads_dir,
        cookies_dir=cookies_dir,
        ytdlp_seed_path=seed_path,
        default_channel="stable",
        update_cron="0 4 * * *",
        max_concurrent_downloads=3,
        max_concurrent_per_site=1,
        max_concurrent_transcodes=1,
        transcode_threads=1,
        transcode_recommend_mb=250,
        max_live_duration_seconds=3600,
        ready_ttl_seconds=1800,
        cancelled_ttl_seconds=3600,
        active_ttl_seconds=21600,
        cleanup_interval_seconds=300,
        session_cookie_ttl_days=30,
        log_level="WARNING",
    )
    cfg.ensure_directories()
    return cfg
