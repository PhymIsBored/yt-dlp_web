from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest

from app.cookies import CookieManager, parse_netscape_cookies, sanitize_cookie_filename

SAMPLE_YT_COOKIES = """# Netscape HTTP Cookie File
# This is a generated file
.youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tshared_sid
#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1999999999\tHSID\tshared_hsid
.google.com\tTRUE\t/\tTRUE\t1999999999\tNID\tgoogle_nid
"""

SAMPLE_YT_PRIVATE = """# Netscape HTTP Cookie File
.youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tprivate_sid_override
.youtube.com\tTRUE\t/\tTRUE\t1999999999\tLOGIN_INFO\tprivate_login
"""

SAMPLE_VIMEO_COOKIES = """# Netscape HTTP Cookie File
.vimeo.com\tTRUE\t/\tTRUE\t1999999999\tvuid\tvimeo_secret
"""


def test_parse_netscape_preserves_httponly():
    entries = parse_netscape_cookies(SAMPLE_YT_COOKIES)
    assert len(entries) == 3
    assert any(e.raw_line.startswith("#HttpOnly_.youtube.com") and e.name == "HSID" for e in entries)


def test_sanitize_filename():
    assert sanitize_cookie_filename("../../evil name!.txt") == "evil_name.txt"
    assert sanitize_cookie_filename("youtube.cookies") == "youtube.txt"


def test_hybrid_cookie_isolation_and_matching(tmp_path: Path):
    shared_dir = tmp_path / "shared"
    session_root = tmp_path / "sessions"
    shared_dir.mkdir()
    (shared_dir / "youtube.txt").write_text(SAMPLE_YT_COOKIES, encoding="utf-8")
    (shared_dir / "vimeo.txt").write_text(SAMPLE_VIMEO_COOKIES, encoding="utf-8")

    mgr = CookieManager(shared_dir, session_root)
    sid_a = str(uuid.uuid4())
    sid_b = str(uuid.uuid4())

    # Session A uploads private YouTube override
    saved = mgr.save_private_cookie(sid_a, "my_yt.txt", SAMPLE_YT_PRIVATE.encode("utf-8"))
    assert saved.scope == "private"
    assert saved.cookie_count == 2

    # Session B cannot see Session A's private cookies, only shared
    list_b = mgr.list_cookies(sid_b)
    assert len(list_b["shared"]) == 2
    assert all(c["readonly"] for c in list_b["shared"])
    assert list_b["private"] == []

    # Building per-job cookie file for youtu.be matches youtube.txt + my_yt.txt, excludes vimeo.txt
    out_dir = tmp_path / "job_a"
    cookie_file = mgr.build_job_cookie_file(sid_a, "https://youtu.be/dQw4w9WgXcQ", out_dir)
    assert cookie_file is not None
    content = cookie_file.read_text(encoding="utf-8")
    assert "private_sid_override" in content
    assert "shared_sid" not in content  # overridden by private session cookie
    assert "google_nid" in content  # companion google.com cookie preserved
    assert "vimeo_secret" not in content  # unrelated site NOT leaked

    # Disabling shared youtube.txt for Session B means no cookie file generated for YouTube
    assert mgr.set_cookie_enabled(sid_b, "shared:youtube.txt", False) is True
    assert mgr.build_job_cookie_file(sid_b, "https://www.youtube.com/watch?v=abc", tmp_path / "job_b") is None

    # Session A deleting its private file works; deleting nonexistent returns False
    assert mgr.delete_private_cookie(sid_a, "my_yt.txt") is True
    assert mgr.delete_private_cookie(sid_a, "my_yt.txt") is False


def test_reject_invalid_cookie_uploads(tmp_path: Path):
    mgr = CookieManager(tmp_path / "shared", tmp_path / "sessions")
    sid = str(uuid.uuid4())
    with pytest.raises(ValueError, match="empty"):
        mgr.save_private_cookie(sid, "empty.txt", b"")
    with pytest.raises(ValueError, match="binary"):
        mgr.save_private_cookie(sid, "bin.txt", b"\x00\x01\x02")
    with pytest.raises(ValueError, match="Netscape"):
        mgr.save_private_cookie(sid, "bad.txt", b"just some random text\nnot cookies\n")


def test_stale_session_cleanup(tmp_path: Path):
    mgr = CookieManager(tmp_path / "shared", tmp_path / "sessions")
    sid_old = str(uuid.uuid4())
    sid_fresh = str(uuid.uuid4())
    mgr.save_private_cookie(sid_old, "yt.txt", SAMPLE_YT_PRIVATE.encode("utf-8"))
    mgr.save_private_cookie(sid_fresh, "yt.txt", SAMPLE_YT_PRIVATE.encode("utf-8"))

    old_dir = tmp_path / "sessions" / sid_old
    old_ts = time.time() - 40 * 86400
    for child in old_dir.iterdir():
        os.utime(child, (old_ts, old_ts))
    os.utime(old_dir, (old_ts, old_ts))

    removed = mgr.cleanup_stale_sessions(ttl_days=30)
    assert removed == 1
    assert not old_dir.exists()
    assert (tmp_path / "sessions" / sid_fresh).is_dir()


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
    entries = parse_netscape_cookies(raw)
    by_name = {e.name: e for e in entries}
    assert set(by_name.keys()) == {"empty_val", "session_empty_exp", "float_exp", "neg_exp", "lower_bools"}
    assert by_name["empty_val"].raw_line == ".reddit.com\tTRUE\t/\tTRUE\t0\tempty_val\t"
    assert by_name["session_empty_exp"].raw_line == "#HttpOnly_.reddit.com\tTRUE\t/\tTRUE\t\tsession_empty_exp\tabc123"
    assert by_name["float_exp"].raw_line == ".reddit.com\tTRUE\t/\tTRUE\t1999999999.75\tfloat_exp\tval1"
    assert by_name["neg_exp"].raw_line == ".reddit.com\tTRUE\t/\tTRUE\t0\tneg_exp\tval2"
    assert by_name["lower_bools"].raw_line == ".reddit.com\tTRUE\t/\tFALSE\t1999999999\tlower_bools\tval3"


def test_reddit_and_x_alias_cookie_matching(tmp_path: Path):
    mgr = CookieManager(tmp_path / "shared", tmp_path / "sessions")
    sid = str(uuid.uuid4())

    # Default filename "cookies.txt" from Firefox cookies.txt extension containing multiple sites
    mixed_cookies = (
        "# Netscape HTTP Cookie File\n"
        ".reddit.com\tTRUE\t/\tTRUE\t0\treddit_session\tsecret_tok\n"
        ".x.com\tTRUE\t/\tTRUE\t1999999999\tauth_token\tx_tok\n"
    )
    mgr.save_private_cookie(sid, "cookies.txt", mixed_cookies.encode("utf-8"))

    for url in (
        "https://www.reddit.com/r/videos/comments/abc/title/",
        "https://old.reddit.com/r/videos/comments/abc/title/",
        "https://v.redd.it/zv89llsvexdz",
        "https://redd.it/abc",
        "https://www.redditmedia.com/r/test/comments/abc/",
    ):
        out = mgr.build_job_cookie_file(sid, url, tmp_path / "out")
        assert out is not None, f"Expected cookies to match {url}"
        text = out.read_text(encoding="utf-8")
        assert "reddit_session" in text
        assert "auth_token" not in text  # X/Twitter cookie must NOT leak to Reddit!

    for url in (
        "https://twitter.com/user/status/123",
        "https://x.com/user/status/123",
    ):
        out = mgr.build_job_cookie_file(sid, url, tmp_path / "out")
        assert out is not None, f"Expected cookies to match {url}"
        text = out.read_text(encoding="utf-8")
        assert "auth_token" in text
        assert "reddit_session" not in text  # Reddit cookie must NOT leak to X/Twitter!


def test_cookie_tld_spoofing_psl_domain_validation_and_permissions(tmp_path: Path):
    import concurrent.futures
    import stat

    shared_dir = tmp_path / "shared"
    session_root = tmp_path / "sessions"
    shared_dir.mkdir()
    (shared_dir / "youtube.txt").write_text(SAMPLE_YT_COOKIES, encoding="utf-8")

    mgr = CookieManager(shared_dir, session_root)
    sid = str(uuid.uuid4())

    # 1. TLD spoofing via filename stem MUST NOT leak youtube.txt to youtube.xyz
    assert mgr.build_job_cookie_file(sid, "https://youtube.xyz/watch?v=1", tmp_path / "out") is None

    # 2. Multi-tenant public suffix isolation (my-app.github.io must NOT leak to attacker.github.io)
    gh_cookies = "# Netscape HTTP Cookie File\nmy-app.github.io\tFALSE\t/\tTRUE\t1999999999\tsess\tpriv\n"
    mgr.save_private_cookie(sid, "gh.txt", gh_cookies.encode("utf-8"))
    assert mgr.build_job_cookie_file(sid, "https://my-app.github.io/v", tmp_path / "out") is not None
    assert mgr.build_job_cookie_file(sid, "https://attacker.github.io/v", tmp_path / "out") is None

    # 3. Malformed / bare-TLD / public-suffix cookie domains are rejected
    bad_cookie_file = (
        "# Netscape HTTP Cookie File\n"
        ".com\tTRUE\t/\tTRUE\t1999999999\ta\t1\n"
        ".github.io\tTRUE\t/\tTRUE\t1999999999\tb\t2\n"
        "user@youtube.com\tTRUE\t/\tTRUE\t1999999999\tc\t3\n"
        "youtube.com/evil\tTRUE\t/\tTRUE\t1999999999\td\t4\n"
    )
    assert parse_netscape_cookies(bad_cookie_file) == []

    # 4. Strict 0o700 session dir and 0o600 private/prefs/job cookie file permissions
    sess_dir = session_root / sid
    assert stat.S_IMODE(sess_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((sess_dir / "gh.txt").stat().st_mode) == 0o600
    assert stat.S_IMODE((sess_dir / ".prefs.json").stat().st_mode) == 0o600

    job_cookie = mgr.build_job_cookie_file(sid, "https://www.youtube.com/watch?v=1", tmp_path / "out")
    assert job_cookie is not None
    assert stat.S_IMODE(job_cookie.stat().st_mode) == 0o600

    # 5. Concurrent toggle updates do not lose preferences
    for idx in range(6):
        (shared_dir / f"site{idx}.txt").write_text(
            f"# Netscape HTTP Cookie File\n.site{idx}.example\tTRUE\t/\tTRUE\t1999999999\tk\tv\n",
            encoding="utf-8",
        )

    def _toggle(i: int) -> None:
        assert mgr.set_cookie_enabled(sid, f"shared:site{i}.txt", False) is True

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_toggle, range(6)))

    listed = {item["id"]: item["enabled"] for item in mgr.list_cookies(sid)["shared"]}
    for idx in range(6):
        assert listed[f"shared:site{idx}.txt"] is False


def test_cookie_toggle_enforces_session_quota_and_skips_symlinks(tmp_path: Path, monkeypatch):
    import app.cookies as cookies_mod

    shared_dir = tmp_path / "shared"
    session_root = tmp_path / "sessions"
    shared_dir.mkdir()
    (shared_dir / "youtube.txt").write_text(SAMPLE_YT_COOKIES, encoding="utf-8")

    # Symlink inside shared_dir must be ignored
    secret_outside = tmp_path / "outside.txt"
    secret_outside.write_text(SAMPLE_YT_COOKIES, encoding="utf-8")
    (shared_dir / "link.txt").symlink_to(secret_outside)

    monkeypatch.setattr(cookies_mod, "MAX_TOTAL_COOKIE_SESSIONS", 2)
    mgr = CookieManager(shared_dir, session_root)

    sid1, sid2, sid3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    # Symlink file is neither listed nor toggleable
    assert [c["filename"] for c in mgr.list_cookies(sid1)["shared"]] == ["youtube.txt"]
    assert mgr.set_cookie_enabled(sid1, "shared:link.txt", False) is False

    # First two sessions can create prefs; 3rd new session hits MAX_TOTAL_COOKIE_SESSIONS cap
    assert mgr.set_cookie_enabled(sid1, "shared:youtube.txt", False) is True
    assert mgr.set_cookie_enabled(sid2, "shared:youtube.txt", False) is True
    with pytest.raises(ValueError, match="capacity"):
        mgr.set_cookie_enabled(sid3, "shared:youtube.txt", False)
    assert not (session_root / sid3).exists()
    # Existing session sid1 can still update its own prefs
    assert mgr.set_cookie_enabled(sid1, "shared:youtube.txt", True) is True


def test_cookie_security_matching_dotfiles_and_no_empty_dirs(tmp_path: Path):
    shared_dir = tmp_path / "shared"
    session_root = tmp_path / "sessions"
    shared_dir.mkdir()
    (shared_dir / "youtube.txt").write_text(SAMPLE_YT_COOKIES, encoding="utf-8")
    (shared_dir / "cookies.txt").write_text(SAMPLE_VIMEO_COOKIES, encoding="utf-8")

    mgr = CookieManager(shared_dir, session_root)
    sid = str(uuid.uuid4())

    # Read-only list & build must NOT create an empty session directory
    mgr.list_cookies(sid)
    mgr.build_job_cookie_file(sid, "https://example.com/video", tmp_path / "out")
    assert not (session_root / sid).exists()

    # Substring stem false positives must NOT match unrelated sites
    assert mgr.build_job_cookie_file(sid, "https://ook.com/v", tmp_path / "out") is None
    assert mgr.build_job_cookie_file(sid, "https://you.com/v", tmp_path / "out") is None
    assert mgr.build_job_cookie_file(sid, "https://tub.com/v", tmp_path / "out") is None

    # Dotfiles and non-.txt files rejected in toggle and delete
    for bad in ("private:.prefs.json", "shared:.hidden.txt", "private:notes.json", "private:../x.txt"):
        with pytest.raises(ValueError):
            mgr.set_cookie_enabled(sid, bad, False)
    for bad_name in (".prefs.json", "notes.json", "../x.txt"):
        with pytest.raises(ValueError):
            mgr.delete_private_cookie(sid, bad_name)
