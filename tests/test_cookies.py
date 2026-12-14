import uuid

import pytest

from app.cookies import CookieManager, parse_netscape_cookies, sanitize_cookie_filename


@pytest.fixture
def cookie_env(tmp_path, cookie_txt):
    (shared := tmp_path / "shared").mkdir()
    samples = {
        "yt_shared": cookie_txt(
            (".youtube.com", "SID", "shared_sid"), ("#HttpOnly_.youtube.com", "HSID", "shared_hsid"),
            (".google.com", "NID", "google_nid"), hdr="# Netscape HTTP Cookie File\n# This is a generated file\n",
        ),
        "yt_private": cookie_txt(
            (".youtube.com", "SID", "private_sid_override"), (".youtube.com", "LOGIN_INFO", "private_login"),
        ),
        "vimeo": cookie_txt((".vimeo.com", "vuid", "vimeo_secret")),
    }
    return CookieManager(shared, tmp_path / "sessions"), shared, tmp_path / "sessions", str(uuid.uuid4()), samples


def test_parse_netscape_preserves_httponly(cookie_env):
    entries = parse_netscape_cookies(cookie_env[4]["yt_shared"])
    assert len(entries) == 3
    assert any(e.raw_line.startswith("#HttpOnly_.youtube.com") and e.name == "HSID" for e in entries)


@pytest.mark.parametrize(
    "raw,expected", [("../../evil name!.txt", "evil_name.txt"), ("youtube.cookies", "youtube.txt")],
)
def test_sanitize_filename(raw, expected):
    assert sanitize_cookie_filename(raw) == expected


def test_hybrid_cookie_isolation_and_matching(tmp_path, cookie_env):
    mgr, shared, _, sid_a, samples = cookie_env
    sid_b = str(uuid.uuid4())
    (shared / "youtube.txt").write_text(samples["yt_shared"], encoding="utf-8")
    (shared / "vimeo.txt").write_text(samples["vimeo"], encoding="utf-8")
    saved = mgr.save_private_cookie(sid_a, "my_yt.txt", samples["yt_private"].encode("utf-8"))
    assert saved.scope == "private" and saved.cookie_count == 2
    list_b = mgr.list_cookies(sid_b)
    assert len(list_b["shared"]) == 2 and all(c["readonly"] for c in list_b["shared"]) and list_b["private"] == []
    cfile = mgr.build_job_cookie_file(sid_a, "https://youtu.be/dQw4w9WgXcQ", tmp_path / "job_a")
    assert cfile is not None
    content = cfile.read_text(encoding="utf-8")
    assert "private_sid_override" in content and "google_nid" in content
    assert "shared_sid" not in content and "vimeo_secret" not in content
    assert mgr.set_cookie_enabled(sid_b, "shared:youtube.txt", False) is True
    assert mgr.build_job_cookie_file(sid_b, "https://www.youtube.com/watch?v=abc", tmp_path / "job_b") is None
    assert mgr.delete_private_cookie(sid_a, "my_yt.txt") is True
    assert mgr.delete_private_cookie(sid_a, "my_yt.txt") is False


@pytest.mark.parametrize("name,payload,pattern", [
    ("empty.txt", b"", "empty"), ("bin.txt", b"\x00\x01\x02", "binary"),
    ("bad.txt", b"just some random text\nnot cookies\n", "Netscape"),
])
def test_reject_invalid_cookie_uploads(cookie_env, name, payload, pattern):
    mgr, _, _, sid, _ = cookie_env
    with pytest.raises(ValueError, match=pattern):
        mgr.save_private_cookie(sid, name, payload)


def test_stale_session_cleanup(cookie_env, age_path):
    mgr, _, sess_root, sid_old, samples = cookie_env
    sid_fresh = str(uuid.uuid4())
    for sid in (sid_old, sid_fresh):
        mgr.save_private_cookie(sid, "yt.txt", samples["yt_private"].encode("utf-8"))
    age_path(sess_root / sid_old, 40 * 86400)
    assert mgr.cleanup_stale_sessions(ttl_days=30) == 1
    assert not (sess_root / sid_old).exists() and (sess_root / sid_fresh).is_dir()


def test_parse_netscape_edge_cases_match_ytdlp():
    d, mid = ".reddit.com", "\tTRUE\t/\tTRUE\t"
    cases = [
        (f"{d}{mid}0\tempty_val\t", "empty_val", None),
        (f"#HttpOnly_{d}{mid}\tsession_empty_exp\tabc123", "session_empty_exp", None),
        (f"{d}{mid}1999999999.75\tfloat_exp\tval1", "float_exp", None),
        (f"{d}{mid}-1\tneg_exp\tval2", "neg_exp", f"{d}{mid}0\tneg_exp\tval2"),
        (f"{d}\ttrue\t/\tfalse\t1999999999\tlower_bools\tval3", "lower_bools",
         f"{d}\tTRUE\t/\tFALSE\t1999999999\tlower_bools\tval3"),
        (f"{d}{mid}1999999999\ttoo_many\ta\tb", None, None),
    ]
    raw = "# Netscape HTTP Cookie File\n" + "\n".join(ln for ln, _, _ in cases) + "\n"
    assert {e.name: e.raw_line for e in parse_netscape_cookies(raw)} == {n: exp or ln for ln, n, exp in cases if n}


def test_reddit_and_x_alias_cookie_matching(tmp_path, cookie_env, cookie_txt):
    mgr, _, _, sid, _ = cookie_env
    raw = cookie_txt((".reddit.com", "reddit_session", "secret_tok", 0), (".x.com", "auth_token", "x_tok"))
    mgr.save_private_cookie(sid, "cookies.txt", raw.encode("utf-8"))
    for url in (
        "https://www.reddit.com/r/videos/comments/abc/title/", "https://old.reddit.com/r/videos/comments/abc/title/",
        "https://v.redd.it/zv89llsvexdz", "https://redd.it/abc", "https://www.redditmedia.com/r/test/comments/abc/",
        "https://twitter.com/user/status/123", "https://x.com/user/status/123",
    ):
        out = mgr.build_job_cookie_file(sid, url, tmp_path / "out")
        assert out is not None and "reddit_session" in out.read_text(encoding="utf-8"), url


def test_cookie_security_matching_dotfiles_and_no_empty_dirs(tmp_path, cookie_env):
    mgr, shared, sess_root, sid, samples = cookie_env
    (shared / "youtube.txt").write_text(samples["yt_shared"], encoding="utf-8")
    (shared / "cookies.txt").write_text(samples["vimeo"], encoding="utf-8")
    mgr.list_cookies(sid)
    mgr.build_job_cookie_file(sid, "https://example.com/video", tmp_path / "out")
    assert not (sess_root / sid).exists()
    assert all(
        mgr.build_job_cookie_file(sid, f"https://{h}/v", tmp_path / "out") is None
        for h in ("ook.com", "you.com", "tub.com")
    )
    for bad in ("private:.prefs.json", "shared:.hidden.txt", "private:notes.json", "private:../x.txt"):
        with pytest.raises(ValueError):
            mgr.set_cookie_enabled(sid, bad, False)
    for bad_name in (".prefs.json", "notes.json", "../x.txt"):
        with pytest.raises(ValueError):
            mgr.delete_private_cookie(sid, bad_name)
