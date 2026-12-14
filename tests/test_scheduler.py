import asyncio
import os
import shutil
import socket
import stat
import uuid

import pytest

import app.queue_manager as qm_mod
from app.config import SettingsStore, format_timestamp, normalize_site_key, parse_timestamp_seconds
from app.cookies import CookieManager
from app.models import CreateDownloadRequest, DownloadJob
from app.probe import ProbeInfoCache
from app.queue_manager import QueueManager, find_payload, has_resumable_parts, parse_ffmpeg_progress_line
from app.ytdlp_manager import YtdlpManager, should_retry_with_impersonate


def _make_qm(cfg, channel="stable", *, probe_cache=None):
    ytdlp = YtdlpManager(cfg, SettingsStore(cfg.settings_file, channel))
    cookies = CookieManager(cfg.cookies_dir, cfg.session_cookies_dir)
    return QueueManager(cfg, ytdlp, cookies, probe_cache=probe_cache), ytdlp, cookies


def _mock_public_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )


@pytest.mark.parametrize("url,site", [
    ("https://youtu.be/abc", "youtube.com"), ("https://m.youtube.com/watch?v=123", "youtube.com"),
    ("https://www.vimeo.com/12345", "vimeo.com"), ("https://www.ardmediathek.de/video/x", "ardmediathek.de"),
    ("https://x.com/user/status/1", "twitter.com"), ("http://127.0.0.1:8080/video.mp4", "127.0.0.1"),
    # Multi-tenant public suffixes must stay isolated per tenant
    ("https://my-app.github.io/v", "my-app.github.io"),
    ("https://attacker.github.io/v", "attacker.github.io"),
    ("https://site.vercel.app/v", "site.vercel.app"),
])
def test_normalize_site_key(url, site):
    assert normalize_site_key(url) == site


def test_parse_timestamp_seconds():
    for raw, exp in (("90", 90.0), ("01:30", 90.0), ("1:02:03.5", 3723.5), ("", None)):
        assert parse_timestamp_seconds(raw) == exp
    for sec, exp in ((80.0, "01:20"), (10.1, "00:10.1"), (10.4, "00:10.4"), (3723.5, "01:02:03.5")):
        assert format_timestamp(sec) == exp
    for bad in ("01:99", "abc", True, False, float("nan"), float("inf"), 999_999_999, "9999999"):
        with pytest.raises(ValueError):
            parse_timestamp_seconds(bad)  # type: ignore[arg-type]


def test_fair_per_site_scheduling(test_config, seed_job):
    qm, _, _ = _make_qm(test_config)
    sid = str(uuid.uuid4())
    specs = [("yt1", "https://youtube.com/watch?v=1", 1.0), ("yt2", "https://youtu.be/2", 2.0),
             ("yt3", "https://youtube.com/watch?v=3", 3.0), ("vm1", "https://vimeo.com/1", 4.0),
             ("ard1", "https://ardmediathek.de/1", 5.0)]
    jobs = {jid: seed_job(qm, sid, jid, url=url, created_at=ts, mkdir=False)[0] for jid, url, ts in specs}
    picked = []
    for _ in range(3):
        assert (nxt := qm._pick_next_queued_job()) is not None
        nxt.status, qm._active_downloads[nxt.id] = "downloading", None  # type: ignore[assignment]
        picked.append(nxt.site_key)
    assert set(picked) == {"youtube.com", "vimeo.com", "ardmediathek.de"} and qm._pick_next_queued_job() is None
    qm._active_downloads.pop("vm1")
    jobs["vm1"].status = "ready"
    assert qm._pick_next_queued_job() is None
    qm._active_downloads.pop("yt1")
    jobs["yt1"].status = "ready"
    assert (nxt := qm._pick_next_queued_job()) is not None and nxt.id == "yt2"


@pytest.mark.parametrize("url,kw,cookie,info_json,present,absent", [
    ("https://youtube.com/watch?v=abc", dict(mode="video", resolution="1080", video_container="mp4",
     clip_start=80.0, clip_end=225.0, exact_cut=True), True, False,
     {"--no-playlist", "--continue", "--no-simulate", "--download-sections", "*01:20-03:45",
      "--force-keyframes-at-cuts", "--merge-output-format", "mp4", "--cookies"}, set()),
    ("https://youtube.com/watch?v=live1", dict(mode="video", resolution="720", is_live=True, live_from_start=True),
     False, False, {"--hls-use-mpegts", "--live-from-start"}, {"--download-sections"}),
    ("https://soundcloud.com/a/b", dict(mode="audio", audio_format="opus"),
     False, False, {"-x", "--audio-format", "opus"}, set()),
    ("https://youtube.com/watch?v=auto", {}, False, False, set(), {"--merge-output-format"}),
    ("https://youtube.com/watch?v=mkv1", dict(video_container="mkv"),
     False, False, {"--merge-output-format", "mkv"}, set()),
    ("https://youtube.com/watch?v=auto", {}, False, True, {"--load-info-json"}, set()),
])
def test_build_ytdlp_command_variants(
    test_config, tmp_path, seed_job, url, kw, cookie, info_json, present, absent
):
    qm, _, _ = _make_qm(test_config)
    job, _ = seed_job(qm, str(uuid.uuid4()), "j", url=url, mkdir=False, **kw)
    if not kw:
        assert job.video_container == "best"
    cmd = qm.build_ytdlp_command(
        job, tmp_path, tmp_path / "c.txt" if cookie else None,
        info_json_path=tmp_path / "cached.info.json" if info_json else None,
    )
    assert present <= set(cmd) and not (absent & set(cmd))
    assert (job.url not in cmd) if info_json else (cmd[-2:] == ["--", job.url])


def test_parse_ffmpeg_progress_line():
    parsed = parse_ffmpeg_progress_line(
        "frame=  254 fps=169 q=-1.0 size=   10240KiB time=00:01:30.50 bitrate= 925.4kbits/s speed=7.50x"
    )
    assert parsed and (parsed["size_bytes"], parsed["time_seconds"], parsed["speed_x"]) == (10240 * 1024, 90.5, 7.5)
    assert parsed["bitrate_bps"] > 0 and parse_ffmpeg_progress_line("[in#0/hls] Opening segment") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("jid,url,kw,out_name,steps,check", [
    ("dash-1", "https://youtube.com/watch?v=id1", {}, "Big Video [id1].mkv", [
        "[youtube] Downloading webpage", "[youtube] Solving JS challenges using deno",
        'YTDLP_META {"title":"Big Video","thumbnail":null,"duration":100,"is_live":false}',
        "1: YTDLP_PROG\tdownloading\t200000000\t600000000\tNA\t20000000\t20\t10\t30\t10",
        "2: YTDLP_PROG\tdownloading\t50000000\t100000000\tNA\t5000000\t10\t5\t10\t10", 0.3,
        "1: YTDLP_PROG\tdownloading\t400000000\t600000000\tNA\t20000000\t10\t20\t30\t20",
        "2: YTDLP_PROG\tfinished\t100000000\t100000000\tNA\t5000000\t0\t10\t10\t20",
    ], lambda dl: len(dl) >= 2 and dl[-1]["downloaded_bytes"] == 500_000_000
        and dl[-1]["total_bytes"] == 700_000_000 and 70.0 <= dl[-1]["progress"] <= 72.0),
    ("ff-1", "https://example.com/hls.m3u8", {}, "HLS Movie [id2].mp4", [
        'YTDLP_META {"title":"HLS Movie","thumbnail":null,"duration":100,"is_live":false}',
        "  Duration: 00:01:40.00, start: 0.000000\n",
        "frame=  100 fps=50 size=  10240KiB time=00:00:25.00 bitrate=3355.0kbits/s speed=4.0x\r", 0.3,
        "frame=  200 fps=50 size=  20480KiB time=00:00:50.00 bitrate=3355.0kbits/s speed=4.0x\r",
    ], lambda dl: len(dl) >= 2 and dl[0]["progress"] == 25.0 and dl[-1]["progress"] == 50.0
        and dl[-1]["downloaded_bytes"] == 20480 * 1024),
    (
        "clip-ff", "https://example.com/long", dict(clip_start=60.0, clip_end=90.0, duration=600.0),
        "Long Video [c1].mp4", [
        'YTDLP_META {"title":"Long Video","thumbnail":null,"duration":600,"is_live":false}',
        "frame=  450 fps=60 size=   5120KiB time=00:00:15.00 bitrate=2796.0kbits/s speed=2.0x\r", 0.35,
        "frame=  750 fps=60 size=   8192KiB time=00:00:24.00 bitrate=2796.0kbits/s speed=2.0x\r",
    ], lambda dl: len(dl) >= 2 and dl[0]["progress"] == 50.0 and dl[-1]["progress"] == 80.0
        and 9_000_000 <= dl[-1]["total_bytes"] <= 11_500_000
        and dl[-1]["full_video_bytes"] > dl[-1]["total_bytes"] * 10),
    ("clip-prog", "https://example.com/long-dash", dict(clip_start=0.0, clip_end=60.0, duration=600.0),
     "Long DASH [c2].mp4", [
        'YTDLP_META {"title":"Long DASH","thumbnail":null,"duration":600,"is_live":false}',
        "YTDLP_PROG\tdownloading\t20000000\t400000000\tNA\t5000000\t76\tNA\tNA\t4", 0.3,
    ], lambda dl: bool(dl) and dl[-1]["total_bytes"] == 40_000_000
        and dl[-1]["full_video_bytes"] == 400_000_000 and dl[-1]["progress"] == 50.0),
])
async def test_download_progress_streaming(
    test_config, monkeypatch, write_script, seed_job, jid, url, kw, out_name, steps, check
):
    _mock_public_dns(monkeypatch)
    qm, _, _ = _make_qm(test_config, "nightly")
    sid = str(uuid.uuid4())
    sub = qm.subscribe(sid)
    write_script(test_config.ytdlp_bin, f"""
        for x in {steps!r}:
            if isinstance(x, float):
                time.sleep(x)
            elif x[-1:] in "\\r\\n":
                sys.stderr.write(x)
                sys.stderr.flush()
            else:
                print(x, flush=True)
        (out_dir / {out_name!r}).write_bytes(b"X" * 1024)
    """, out_dir=True)
    job, _ = seed_job(qm, sid, jid, url=url, status="starting", mkdir=False, **kw)
    await qm._run_download_job(job)
    events = [sub.get_nowait()["data"] for _ in range(sub.qsize())]
    assert check([e for e in events if e["status"] == "downloading"]), events
    assert job.status == "ready"


@pytest.mark.asyncio
async def test_download_retries_with_impersonate_on_403(test_config, monkeypatch, write_script, seed_job, cookie_txt):
    _mock_public_dns(monkeypatch)
    assert should_retry_with_impersonate("ERROR: [generic] xyz: HTTP Error 403: Blocked") is True
    assert should_retry_with_impersonate("ERROR: [Reddit] abc: Your IP address is unable to access the Reddit API")
    assert should_retry_with_impersonate("ERROR: Video unavailable") is False
    write_script(test_config.ytdlp_bin, """
        if "--impersonate" not in sys.argv:
            sys.stderr.write("ERROR: [generic] zv89: Unable to download webpage: HTTP Error 403: Blocked\\n")
            sys.exit(1)
        assert sys.argv[sys.argv.index("--impersonate") + 1] == "chrome" and "--cookies" in sys.argv
        (out_dir / "Reddit Clip [zv89].mp4").write_bytes(b"R" * 512)
    """, out_dir=True)
    qm, ytdlp, cookies = _make_qm(test_config, "nightly")
    ytdlp._impersonate_supported = True
    sid = str(uuid.uuid4())
    cookies.save_private_cookie(sid, "cookies.txt", cookie_txt((".reddit.com", "reddit_session", "tok", 0)).encode())
    job, _ = seed_job(qm, sid, "rd-403", url="https://v.redd.it/zv89", status="starting", mkdir=False)
    await qm._run_download_job(job)
    assert job.status == "ready", f"Expected ready after impersonate retry, got {job.status}: {job.error}"
    assert job.filename == "Reddit Clip [zv89].mp4"


@pytest.mark.asyncio
async def test_dotfile_video_title_and_resumable_part(test_config, monkeypatch, write_script):
    _mock_public_dns(monkeypatch)

    # 1. Video title starting with "." (e.g. ".NET 9 Overview [abc].mp4") must succeed
    write_script(
        test_config.ytdlp_bin,
        '(out_dir / ".NET 9 Overview [abc].mp4").write_bytes(b"M" * 2048)\n',
        out_dir=True,
    )

    qm, _, _ = _make_qm(test_config, "stable")
    sid = str(uuid.uuid4())
    job = DownloadJob(id="dot-1", session_id=sid, url="https://example.com/dotnet", site_key="example.com")
    qm._jobs[job.id] = job
    job.status = "starting"
    await qm._run_download_job(job)

    assert job.status == "ready", job.error
    assert job.filename == ".NET 9 Overview [abc].mp4"

    # 2. Internal temp prefixes remain ignored while dotfile .part is recognized as resumable
    tmp_dir = test_config.downloads_dir / "dot-parts"
    tmp_dir.mkdir(parents=True)
    (tmp_dir / ".transcoding-balanced.mp4").write_bytes(b"T" * 1024)
    assert find_payload(tmp_dir) is None
    (tmp_dir / ".NET 9 Overview [abc].mp4.part").write_bytes(b"P" * 512)
    assert has_resumable_parts(tmp_dir) is True


@pytest.mark.asyncio
async def test_cancel_active_download_reaps_process_and_dismiss_cleans_dir(test_config, monkeypatch, write_script):
    _mock_public_dns(monkeypatch)

    pid_file = test_config.tmp_dir / "active_dl.pid"
    write_script(
        test_config.ytdlp_bin,
        f"""
        import os
        open({str(pid_file)!r}, "w").write(str(os.getpid()))
        (out_dir / "running.mp4.part").write_bytes(b"P" * 1024)
        time.sleep(30)
        """,
        out_dir=True,
    )

    qm, _, _ = _make_qm(test_config, "stable")
    sid = str(uuid.uuid4())
    res = await qm.enqueue(sid, CreateDownloadRequest(url="https://example.com/slow"))
    job_id = res["jobs"][0]["id"]

    # Wait for child process to start and record its PID
    for _ in range(50):
        if pid_file.is_file():
            break
        await asyncio.sleep(0.05)
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text().strip())

    # Dismissing an active job must cancel, reap subprocess, and remove directory without race
    assert await qm.dismiss_job(sid, job_id) is True
    assert not qm.job_dir(job_id).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
    await qm.shutdown()


@pytest.mark.asyncio
async def test_concurrent_enqueue_respects_capacity_and_info_json_permissions(test_config, monkeypatch, write_script):
    monkeypatch.setattr(qm_mod, "MAX_JOBS_PER_SESSION", 5)
    _mock_public_dns(monkeypatch)

    probe_cache = ProbeInfoCache()
    qm, _, _ = _make_qm(test_config, "stable", probe_cache=probe_cache)

    async def _noop():
        return None

    qm._schedule_downloads = _noop  # type: ignore[method-assign]

    sid = str(uuid.uuid4())
    results = await asyncio.gather(
        *(qm.enqueue(sid, CreateDownloadRequest(url=f"https://example.com/v{i}")) for i in range(10)),
        return_exceptions=True,
    )
    ok_count = sum(1 for r in results if isinstance(r, dict))
    err_count = sum(1 for r in results if isinstance(r, ValueError))
    assert ok_count == 5 and err_count == 5
    assert len(qm._jobs) == 5

    # Verify cached probe .info-*.json is written with 0o600 permissions
    mode_log = test_config.tmp_dir / "info_mode.txt"
    write_script(
        test_config.ytdlp_bin,
        f"""
        import os, stat
        info_p = Path(sys.argv[sys.argv.index("--load-info-json") + 1])
        open({str(mode_log)!r}, "w").write(oct(stat.S_IMODE(info_p.stat().st_mode)))
        (out_dir / "Cached [c].mp4").write_bytes(b"X" * 1024)
        """,
        out_dir=True,
    )
    probe_cache.put(
        sid,
        "https://example.com/cached",
        {"webpage_url": "https://example.com/cached", "formats": [{"url": "https://cdn/v.mp4"}]},
    )
    j = DownloadJob(id="info-perm", session_id=sid, url="https://example.com/cached", site_key="example.com")
    qm._jobs[j.id] = j
    j.status = "starting"
    await qm._run_download_job(j)
    assert j.status == "ready"
    assert mode_log.read_text().strip() == "0o600"


@pytest.mark.asyncio
async def test_live_finalize_populates_duration_via_ffprobe(test_config):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return

    qm, _, _ = _make_qm(test_config, "stable")
    sid = str(uuid.uuid4())
    job = DownloadJob(id="live-dur-1", session_id=sid, url="https://example.com/live", site_key="example.com", is_live=True)
    qm._jobs[job.id] = job
    d = qm.job_dir(job.id)
    d.mkdir(parents=True)
    vid = d / "live.mp4"

    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=15",
        "-c:v", "mpeg4", str(vid),
    )
    assert await proc.wait() == 0

    await qm._on_download_payload_ready(job, vid)
    assert job.status == "ready"
    assert job.duration is not None and 1.5 <= job.duration <= 2.5
    assert job.source_duration == job.duration
