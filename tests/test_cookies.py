from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest

from app.cookies import CookieManager, parse_netscape_cookies, sanitize_cookie_filename

SAMPLE_YT_COOKIES = (
    "# Netscape HTTP Cookie File\n# This is a generated file\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tshared_sid\n"
    "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1999999999\tHSID\tshared_hsid\n"
    ".google.com\tTRUE\t/\tTRUE\t1999999999\tNID\tgoogle_nid\n"
)
SAMPLE_YT_PRIVATE = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tprivate_sid_override\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\tLOGIN_INFO\tprivate_login\n"
)
SAMPLE_VIMEO_COOKIES = "# Netscape HTTP Cookie File\n.vimeo.com\tTRUE\t/\tTRUE\t1999999999\tvuid\tvimeo_secret\n"


@pytest.fixture
def cookie_env(tmp_path: Path):
    shared_dir, session_root = tmp_path / "shared", tmp_path / "sessions"
    shared_dir.mkdir()
    return CookieManager(shared_dir, session_root), shared_dir, session_root


def test_parse_netscape_preserves_httponly():
    entries = parse_netscape_cookies(SAMPLE_YT_COOKIES)
    assert len(entries) == 3
    assert any(e.raw_line.startswith("#HttpOnly_.youtube.com") and e.name == "HSID" for e in entries)


def test_sanitize_filename():
    assert sanitize_cookie_filename("../../evil name!.txt") == "evil_name.txt"
    assert sanitize_cookie_filename("youtube.cookies") == "youtube.txt"


def test_hybrid_cookie_isolation_and_matching(tmp_path: Path, cookie_env):
    mgr, shared_dir, _ = cookie_env
    (shared_dir / "youtube.txt").write_text(SAMPLE_YT_COOKIES, encoding="utf-8")
    (shared_dir / "vimeo.txt").write_text(SAMPLE_VIMEO_COOKIES, encoding="utf-8")

    sid_a, sid_b = str(uuid.uuid4()), str(uuid.uuid4())
    saved = mgr.save_private_cookie(sid_a, "my_yt.txt", SAMPLE_YT_PRIVATE.encode("utf-8"))
    assert saved.scope == "private" and saved.cookie_count == 2

    list_b = mgr.list_cookies(sid_b)
    assert len(list_b["shared"]) == 2 and all(c["readonly"] for c in list_b["shared"])
    assert list_b["private"] == []

    cookie_file = mgr.build_job_cookie_file(sid_a, "https://youtu.be/dQw4w9WgXcQ", tmp_path / "job_a")
    assert cookie_file is not None
    content = cookie_file.read_text(encoding="utf-8")
    assert "private_sid_override" in content and "google_nid" in content
    assert "shared_sid" not in content and "vimeo_secret" not in content

    assert mgr.set_cookie_enabled(sid_b, "shared:youtube.txt", False) is True
    assert mgr.build_job_cookie_file(sid_b, "https://www.youtube.com/watch?v=abc", tmp_path / "job_b") is None

    assert mgr.delete_private_cookie(sid_a, "my_yt.txt") is True
    assert mgr.delete_private_cookie(sid_a, "my_yt.txt") is False


def test_reject_invalid_cookie_uploads(cookie_env):
    mgr, _, _ = cookie_env
    sid = str(uuid.uuid4())
    for name, payload, pattern in (
        ("empty.txt", b"", "empty"), ("bin.txt", b"\x00\x01\x02", "binary"),
        ("bad.txt", b"just some random text\nnot cookies\n", "Netscape"),
    ):
        with pytest.raises(ValueError, match=pattern):
            mgr.save_private_cookie(sid, name, payload)


def test_stale_session_cleanup(cookie_env):
    mgr, _, session_root = cookie_env
    sid_old, sid_fresh = str(uuid.uuid4()), str(uuid.uuid4())
    for sid in (sid_old, sid_fresh):
        mgr.save_private_cookie(sid, "yt.txt", SAMPLE_YT_PRIVATE.encode("utf-8"))

    old_dir = session_root / sid_old
    old_ts = time.time() - 40 * 86400
    for target in (*old_dir.iterdir(), old_dir):
        os.utime(target, (old_ts, old_ts))

    assert mgr.cleanup_stale_sessions(ttl_days=30) == 1
    assert not old_dir.exists() and (session_root / sid_fresh).is_dir()


def test_parse_netscape_edge_cases_match_ytdlp():
    raw = (
        "# Netscape HTTP Cookie File\n"
        ".reddit.com\tTRUE\t/\tTRUE\t0\tempty_val\t\n"
        "#HttpOnly_.reddit.com\tTRUE\t/\tTRUE\t\tsession_empty_exp\tabc123\n"
        ".reddit.com\tTRUE\t/\tTRUE\t1999999999.75\tfloat_exp\tval1\n"
        ".reddit.com\tTRUE\t/\tTRUE\t-1\tneg_exp\tval2\n"
        ".reddit.com\ttrue\t/\tfalse\t1999999999\tlower_bools\tval3\n"
        ".reddit.com\tTRUE\t/\tTRUE\t1999999999\ttoo_many\ta\tb\n"
    )
    assert {e.name: e.raw_line for e in parse_netscape_cookies(raw)} == {
        "empty_val": ".reddit.com\tTRUE\t/\tTRUE\t0\tempty_val\t",
        "session_empty_exp": "#HttpOnly_.reddit.com\tTRUE\t/\tTRUE\t\tsession_empty_exp\tabc123",
        "float_exp": ".reddit.com\tTRUE\t/\tTRUE\t1999999999.75\tfloat_exp\tval1",
        "neg_exp": ".reddit.com\tTRUE\t/\tTRUE\t0\tneg_exp\tval2",
        "lower_bools": ".reddit.com\tTRUE\t/\tFALSE\t1999999999\tlower_bools\tval3",
    }


def test_reddit_and_x_alias_cookie_matching(tmp_path: Path, cookie_env):
    mgr, _, _ = cookie_env
    sid = str(uuid.uuid4())
    reddit_cookies = (
        "# Netscape HTTP Cookie File\n"
        ".reddit.com\tTRUE\t/\tTRUE\t0\treddit_session\tsecret_tok\n"
        ".x.com\tTRUE\t/\tTRUE\t1999999999\tauth_token\tx_tok\n"
    )
    mgr.save_private_cookie(sid, "cookies.txt", reddit_cookies.encode("utf-8"))

    urls = (
        "https://www.reddit.com/r/videos/comments/abc/title/", "https://old.reddit.com/r/videos/comments/abc/title/",
        "https://v.redd.it/zv89llsvexdz", "https://redd.it/abc",
        "https://www.redditmedia.com/r/test/comments/abc/",
        "https://twitter.com/user/status/123", "https://x.com/user/status/123",
    )
    for url in urls:
        out = mgr.build_job_cookie_file(sid, url, tmp_path / "out")
        assert out is not None, f"Expected cookies to match {url}"
        assert "reddit_session" in out.read_text(encoding="utf-8")


def test_cookie_security_matching_dotfiles_and_no_empty_dirs(tmp_path: Path, cookie_env):
    mgr, shared_dir, session_root = cookie_env
    (shared_dir / "youtube.txt").write_text(SAMPLE_YT_COOKIES, encoding="utf-8")
    (shared_dir / "cookies.txt").write_text(SAMPLE_VIMEO_COOKIES, encoding="utf-8")
    sid = str(uuid.uuid4())

    mgr.list_cookies(sid)
    mgr.build_job_cookie_file(sid, "https://example.com/video", tmp_path / "out")
    assert not (session_root / sid).exists()

    for url in ("https://ook.com/v", "https://you.com/v", "https://tub.com/v"):
        assert mgr.build_job_cookie_file(sid, url, tmp_path / "out") is None

    for bad in ("private:.prefs.json", "shared:.hidden.txt", "private:notes.json", "private:../x.txt"):
        with pytest.raises(ValueError):
            mgr.set_cookie_enabled(sid, bad, False)
    for bad_name in (".prefs.json", "notes.json", "../x.txt"):
        with pytest.raises(ValueError):
            mgr.delete_private_cookie(sid, bad_name)
