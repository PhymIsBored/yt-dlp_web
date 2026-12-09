from __future__ import annotations

import pytest

from app.probe import (
    _extract_resolutions,
    _looks_like_video_in_playlist,
    _normalize_playlist_entries,
    _normalize_single_video,
)


def test_looks_like_video_in_playlist():
    assert _looks_like_video_in_playlist("https://www.youtube.com/watch?v=abc123&list=PL999") is True
    assert _looks_like_video_in_playlist("https://youtu.be/abc123?list=PL999") is True
    assert _looks_like_video_in_playlist("https://www.youtube.com/playlist?list=PL999") is False
    assert _looks_like_video_in_playlist("https://www.youtube.com/watch?v=abc123") is False


def test_extract_resolutions_and_sizes():
    info = {
        "duration": 100,
        "formats": [
            {"vcodec": "none", "acodec": "opus", "abr": 128, "filesize": 1_600_000},
            {"vcodec": "avc1", "acodec": "none", "height": 1080, "fps": 60, "tbr": 4000, "filesize": 50_000_000},
            {"vcodec": "vp9", "acodec": "none", "height": 2160, "fps": 30, "tbr": 12000, "filesize_approx": 150_000_000},
            {"vcodec": "avc1", "acodec": "mp4a", "height": 720, "fps": 30, "tbr": 1500, "filesize": 20_000_000},
        ],
    }
    res, audio_size = _extract_resolutions(info)
    assert audio_size == 1_600_000
    assert [r["height"] for r in res] == [2160, 1080, 720]
    assert res[0]["label"] == "2160p (4K)"
    assert res[0]["estimated_size"] == 151_600_000
    assert res[1]["fps"] == 60
    assert res[2]["estimated_size"] == 20_000_000  # combined muxed stream, audio not double-counted


def test_normalize_single_video_live():
    info = {
        "webpage_url": "https://www.youtube.com/watch?v=live123",
        "title": "24/7 Lofi Beats",
        "uploader": "Lofi Channel",
        "is_live": True,
        "live_status": "is_live",
        "thumbnail": "https://i.ytimg.com/vi/live123/maxresdefault.jpg",
        "formats": [],
    }
    norm = _normalize_single_video(info, info["webpage_url"])
    assert norm["is_live"] is True
    assert norm["site_key"] == "youtube.com"
    assert norm["duration"] is None


def test_normalize_playlist_entries_youtube_ids():
    info = {
        "extractor_key": "YoutubeTab",
        "entries": [
            {"url": "vidA", "title": "First", "ie_key": "Youtube", "duration": 120},
            {"webpage_url": "https://www.youtube.com/watch?v=vidB", "title": "Second"},
        ],
    }
    entries = _normalize_playlist_entries(info)
    assert len(entries) == 2
    assert entries[0]["url"] == "https://www.youtube.com/watch?v=vidA"
    assert entries[1]["url"] == "https://www.youtube.com/watch?v=vidB"


def test_probe_info_cache_isolation_and_filtering():
    from app.probe import ProbeInfoCache

    cache = ProbeInfoCache(ttl_seconds=60, max_items=10)
    info = {
        "webpage_url": "https://www.youtube.com/watch?v=abc123",
        "title": "Sample",
        "formats": [{"format_id": "18", "url": "https://cdn.example/18.mp4"}],
    }
    cache.put("sess-a", "https://youtu.be/abc123", info)

    # Accessible by both pasted URL and canonical webpage_url for same session
    assert cache.get("sess-a", "https://youtu.be/abc123") == info
    assert cache.get("sess-a", "https://www.youtube.com/watch?v=abc123") == info
    # Isolated from other sessions
    assert cache.get("sess-b", "https://youtu.be/abc123") is None

    # Livestreams and playlists are NOT cached
    cache.put("sess-a", "https://youtube.com/live", {"is_live": True, "formats": [{"url": "x"}]})
    assert cache.get("sess-a", "https://youtube.com/live") is None
    cache.put("sess-a", "https://youtube.com/pl", {"_type": "playlist", "entries": []})
    assert cache.get("sess-a", "https://youtube.com/pl") is None

    # Eviction clears both alias URL and canonical webpage_url
    cache.evict("sess-a", "https://youtu.be/abc123")
    assert cache.get("sess-a", "https://youtu.be/abc123") is None
    assert cache.get("sess-a", "https://www.youtube.com/watch?v=abc123") is None

    # Session-wide eviction clears only the target session
    cache.put("sess-a", "https://youtu.be/abc123", info)
    cache.put("sess-b", "https://youtu.be/abc123", info)
    cache.evict_session("sess-a")
    assert cache.get("sess-a", "https://youtu.be/abc123") is None
    assert cache.get("sess-b", "https://youtu.be/abc123") == info


def test_probe_cache_byte_budget_and_oversized_skip():
    from app.probe import ProbeInfoCache

    cache = ProbeInfoCache(ttl_seconds=60, max_items=50, max_entry_bytes=2048, max_total_bytes=3500)
    # Oversized entry (> max_entry_bytes) is skipped
    huge = {"webpage_url": "https://example.com/huge", "formats": [{"url": "x" * 3000}]}
    cache.put("s1", "https://example.com/huge", huge)
    assert cache.get("s1", "https://example.com/huge") is None
    assert cache.total_bytes == 0

    # Adding 4 entries of ~1 KB each evicts oldest to stay under max_total_bytes (3500)
    for i in range(4):
        info = {"webpage_url": f"https://example.com/v{i}", "formats": [{"url": f"https://cdn/{i}/" + "a" * 900}]}
        cache.put("s1", f"https://example.com/v{i}", info)
        assert cache.total_bytes <= 3500

    assert cache.get("s1", "https://example.com/v0") is None
    assert cache.get("s1", "https://example.com/v3") is not None


@pytest.mark.asyncio
async def test_probe_url_timeout_size_cap_and_impersonate_retry(test_config, monkeypatch):
    import asyncio
    import os
    import socket
    import stat
    import uuid

    import app.probe as probe_mod
    from app.config import SettingsStore
    from app.cookies import CookieManager
    from app.probe import probe_url
    from app.ytdlp_manager import YtdlpManager

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    store = SettingsStore(test_config.settings_file, "stable")
    ytdlp = YtdlpManager(test_config, store)
    ytdlp._impersonate_supported = True
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    sid = str(uuid.uuid4())

    # 1. Impersonate retry succeeds after 403
    fake_yt = test_config.ytdlp_bin
    fake_yt.write_text(
        """#!/usr/bin/env python3
import json, sys
if "--impersonate" not in sys.argv:
    sys.stderr.write("ERROR: HTTP Error 403: Blocked\\n")
    sys.exit(1)
print(json.dumps({
    "webpage_url": "https://example.com/ok",
    "title": "Recovered Video",
    "duration": 42,
    "formats": [{"height": 720, "vcodec": "avc1", "acodec": "mp4a", "filesize": 12345}],
}), flush=True)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)
    res = await probe_url(ytdlp, cookies, test_config.tmp_dir, sid, "https://example.com/ok")
    assert res["type"] == "video"
    assert res["single"]["title"] == "Recovered Video"

    # 2. Exceeding MAX_PROBE_STDOUT_BYTES raises RuntimeError and terminates subprocess
    monkeypatch.setattr(probe_mod, "MAX_PROBE_STDOUT_BYTES", 4096)
    fake_yt.write_text(
        """#!/usr/bin/env python3
import sys
sys.stdout.write("A" * 20000)
sys.stdout.flush()
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)
    with pytest.raises(RuntimeError, match="maximum size"):
        await probe_url(ytdlp, cookies, test_config.tmp_dir, sid, "https://example.com/big")

    # 3. Timeout kills & reaps subprocess cleanly
    monkeypatch.setattr(probe_mod, "PROBE_TIMEOUT_SECONDS", 0.5)
    pid_file = test_config.tmp_dir / "probe_hang.pid"
    fake_yt.write_text(
        f"""#!/usr/bin/env python3
import os, time
open({str(pid_file)!r}, "w").write(str(os.getpid()))
time.sleep(30)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)
    with pytest.raises(asyncio.TimeoutError):
        await probe_url(ytdlp, cookies, test_config.tmp_dir, sid, "https://example.com/slow")
    if pid_file.is_file():
        pid = int(pid_file.read_text().strip())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
