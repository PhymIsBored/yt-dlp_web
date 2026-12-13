from __future__ import annotations

from app.probe import (
    ProbeInfoCache, _extract_resolutions, _looks_like_video_in_playlist,
    _normalize_playlist_entries, _normalize_single_video,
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
            {"vcodec": "vp9", "acodec": "none", "height": 2160, "fps": 30, "tbr": 12000,
             "filesize_approx": 150_000_000},
            {"vcodec": "avc1", "acodec": "mp4a", "height": 720, "fps": 30, "tbr": 1500, "filesize": 20_000_000},
        ],
    }
    res, audio_size = _extract_resolutions(info)
    assert audio_size == 1_600_000 and [r["height"] for r in res] == [2160, 1080, 720]
    assert res[0]["label"] == "2160p (4K)" and res[0]["estimated_size"] == 151_600_000
    assert res[1]["fps"] == 60 and res[2]["estimated_size"] == 20_000_000


def test_normalize_single_video_live():
    url = "https://www.youtube.com/watch?v=live123"
    info = {
        "webpage_url": url, "title": "24/7 Lofi Beats", "uploader": "Lofi Channel",
        "is_live": True, "live_status": "is_live",
        "thumbnail": "https://i.ytimg.com/vi/live123/maxresdefault.jpg", "formats": [],
    }
    norm = _normalize_single_video(info, url)
    assert norm["is_live"] is True and norm["site_key"] == "youtube.com" and norm["duration"] is None


def test_normalize_playlist_entries_youtube_ids():
    info = {
        "extractor_key": "YoutubeTab",
        "entries": [
            {"url": "vidA", "title": "First", "ie_key": "Youtube", "duration": 120},
            {"webpage_url": "https://www.youtube.com/watch?v=vidB", "title": "Second"},
        ],
    }
    assert [e["url"] for e in _normalize_playlist_entries(info)] == [
        "https://www.youtube.com/watch?v=vidA", "https://www.youtube.com/watch?v=vidB",
    ]


def test_probe_info_cache_isolation_and_filtering():
    cache = ProbeInfoCache(ttl_seconds=60, max_items=10)
    short_url, canon_url = "https://youtu.be/abc123", "https://www.youtube.com/watch?v=abc123"
    info = {
        "webpage_url": canon_url, "title": "Sample",
        "formats": [{"format_id": "18", "url": "https://cdn.example/18.mp4"}],
    }
    cache.put("sess-a", short_url, info)
    assert cache.get("sess-a", short_url) == info and cache.get("sess-a", canon_url) == info
    assert cache.get("sess-b", short_url) is None

    for url, uncached in (
        ("https://youtube.com/live", {"is_live": True, "formats": [{"url": "x"}]}),
        ("https://youtube.com/pl", {"_type": "playlist", "entries": []}),
    ):
        cache.put("sess-a", url, uncached)
        assert cache.get("sess-a", url) is None

    cache.evict("sess-a", short_url)
    assert cache.get("sess-a", short_url) is None and cache.get("sess-a", canon_url) is None

    cache.put("sess-a", short_url, info)
    cache.put("sess-b", short_url, info)
    cache.evict_session("sess-a")
    assert cache.get("sess-a", short_url) is None and cache.get("sess-b", short_url) == info
