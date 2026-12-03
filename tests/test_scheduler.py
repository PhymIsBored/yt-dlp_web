from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

from app.config import SettingsStore, normalize_site_key, parse_timestamp_seconds
from app.cookies import CookieManager
from app.models import DownloadJob
from app.queue_manager import QueueManager
from app.ytdlp_manager import YtdlpManager


def test_normalize_site_key():
    assert normalize_site_key("https://youtu.be/abc") == "youtube.com"
    assert normalize_site_key("https://m.youtube.com/watch?v=123") == "youtube.com"
    assert normalize_site_key("https://www.vimeo.com/12345") == "vimeo.com"
    assert normalize_site_key("https://www.ardmediathek.de/video/x") == "ardmediathek.de"
    assert normalize_site_key("https://x.com/user/status/1") == "twitter.com"
    assert normalize_site_key("http://127.0.0.1:8080/video.mp4") == "127.0.0.1"


def test_parse_timestamp_seconds():
    assert parse_timestamp_seconds("90") == 90.0
    assert parse_timestamp_seconds("01:30") == 90.0
    assert parse_timestamp_seconds("1:02:03.5") == 3723.5
    assert parse_timestamp_seconds("") is None
    with pytest.raises(ValueError):
        parse_timestamp_seconds("01:99")
    with pytest.raises(ValueError):
        parse_timestamp_seconds("abc")


def test_fair_per_site_scheduling(test_config):
    store = SettingsStore(test_config.settings_file, "stable")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

    sid = str(uuid.uuid4())
    # Queue 3 YouTube jobs first, then 1 Vimeo and 1 ARD job
    yt1 = DownloadJob(id="yt1", session_id=sid, url="https://youtube.com/watch?v=1", site_key="youtube.com", created_at=1.0)
    yt2 = DownloadJob(id="yt2", session_id=sid, url="https://youtu.be/2", site_key="youtube.com", created_at=2.0)
    yt3 = DownloadJob(id="yt3", session_id=sid, url="https://youtube.com/watch?v=3", site_key="youtube.com", created_at=3.0)
    vm1 = DownloadJob(id="vm1", session_id=sid, url="https://vimeo.com/1", site_key="vimeo.com", created_at=4.0)
    ard1 = DownloadJob(id="ard1", session_id=sid, url="https://ardmediathek.de/1", site_key="ardmediathek.de", created_at=5.0)
    for j in (yt1, yt2, yt3, vm1, ard1):
        qm._jobs[j.id] = j

    # With max_concurrent_downloads=3 and max_concurrent_per_site=1,
    # picking 3 jobs should pick 1 from each distinct site (not 3 YouTube jobs!)
    picked = []
    for _ in range(3):
        nxt = qm._pick_next_queued_job()
        assert nxt is not None
        nxt.status = "downloading"
        qm._active_downloads[nxt.id] = None  # type: ignore[assignment]
        picked.append(nxt.site_key)

    assert set(picked) == {"youtube.com", "vimeo.com", "ardmediathek.de"}
    # Global cap (3) reached -> next pick is None
    assert qm._pick_next_queued_job() is None

    # Free vimeo slot -> YouTube is still at per-site cap (1), so yt2 still waits!
    qm._active_downloads.pop("vm1")
    vm1.status = "ready"
    assert qm._pick_next_queued_job() is None

    # Free YouTube slot -> yt2 can now run!
    qm._active_downloads.pop("yt1")
    yt1.status = "ready"
    nxt = qm._pick_next_queued_job()
    assert nxt is not None and nxt.id == "yt2"


def test_build_ytdlp_command_variants(test_config, tmp_path: Path):
    store = SettingsStore(test_config.settings_file, "stable")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

    # 1. Partial clip video with exact cut
    clip_job = DownloadJob(
        id="j1",
        session_id=str(uuid.uuid4()),
        url="https://youtube.com/watch?v=abc",
        site_key="youtube.com",
        mode="video",
        resolution="1080",
        video_container="mp4",
        clip_start=80.0,
        clip_end=225.0,
        exact_cut=True,
    )
    cmd = qm.build_ytdlp_command(clip_job, tmp_path, tmp_path / "c.txt")
    assert "--no-playlist" in cmd
    assert "--continue" in cmd
    assert "--no-simulate" in cmd
    assert "--download-sections" in cmd
    assert "*01:20-03:45" in cmd
    assert "--force-keyframes-at-cuts" in cmd
    assert "--merge-output-format" in cmd and "mp4" in cmd
    assert "--cookies" in cmd

    # 2. Livestream with DVR
    live_job = DownloadJob(
        id="j2",
        session_id=str(uuid.uuid4()),
        url="https://youtube.com/watch?v=live1",
        site_key="youtube.com",
        mode="video",
        resolution="720",
        is_live=True,
        live_from_start=True,
    )
    live_cmd = qm.build_ytdlp_command(live_job, tmp_path, None)
    assert "--hls-use-mpegts" in live_cmd
    assert "--live-from-start" in live_cmd
    assert "--download-sections" not in live_cmd

    # 3. Audio-only Opus
    audio_job = DownloadJob(
        id="j3",
        session_id=str(uuid.uuid4()),
        url="https://soundcloud.com/a/b",
        site_key="soundcloud.com",
        mode="audio",
        audio_format="opus",
    )
    audio_cmd = qm.build_ytdlp_command(audio_job, tmp_path, None)
    assert "-x" in audio_cmd
    assert "--audio-format" in audio_cmd and "opus" in audio_cmd

    # 4. Default Auto (Best) omits --merge-output-format; MKV includes it
    auto_job = DownloadJob(
        id="j4",
        session_id=str(uuid.uuid4()),
        url="https://youtube.com/watch?v=auto",
        site_key="youtube.com",
    )
    assert auto_job.video_container == "best"
    assert "--merge-output-format" not in qm.build_ytdlp_command(auto_job, tmp_path, None)

    mkv_job = DownloadJob(
        id="j5",
        session_id=str(uuid.uuid4()),
        url="https://youtube.com/watch?v=mkv1",
        site_key="youtube.com",
        video_container="mkv",
    )
    mkv_cmd = qm.build_ytdlp_command(mkv_job, tmp_path, None)
    assert "--merge-output-format" in mkv_cmd and "mkv" in mkv_cmd

    # 5. Cached probe info JSON replaces live URL with --load-info-json
    cached_cmd = qm.build_ytdlp_command(auto_job, tmp_path, None, info_json_path=tmp_path / "cached.info.json")
    assert "--load-info-json" in cached_cmd
    assert auto_job.url not in cached_cmd
