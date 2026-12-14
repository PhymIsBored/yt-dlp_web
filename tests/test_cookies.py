import concurrent.futures
import stat
import uuid

import pytest

import app.cookies as cookies_mod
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
    mixed_cookies = cookie_txt((".reddit.com", "reddit_session", "secret_tok", 0), (".x.com", "auth_token", "x_tok"))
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


def test_cookie_tld_spoofing_psl_domain_validation_and_permissions(tmp_path, cookie_env):
    mgr, shared_dir, session_root, sid, samples = cookie_env
    (shared_dir / "youtube.txt").write_text(samples["yt_shared"], encoding="utf-8")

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


def test_cookie_toggle_enforces_session_quota_and_skips_symlinks(tmp_path, cookie_env, monkeypatch):
    _, shared_dir, session_root, _, samples = cookie_env
    (shared_dir / "youtube.txt").write_text(samples["yt_shared"], encoding="utf-8")

    # Symlink inside shared_dir must be ignored
    secret_outside = tmp_path / "outside.txt"
    secret_outside.write_text(samples["yt_shared"], encoding="utf-8")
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
