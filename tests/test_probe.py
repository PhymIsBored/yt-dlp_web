from __future__ import annotations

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
