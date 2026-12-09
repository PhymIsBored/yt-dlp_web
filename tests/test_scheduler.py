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
    # Multi-tenant public suffixes must stay isolated per tenant
    assert normalize_site_key("https://my-app.github.io/v") == "my-app.github.io"
    assert normalize_site_key("https://attacker.github.io/v") == "attacker.github.io"
    assert normalize_site_key("https://site.vercel.app/v") == "site.vercel.app"


def test_parse_timestamp_seconds():
    from app.config import format_timestamp

    assert parse_timestamp_seconds("90") == 90.0
    assert parse_timestamp_seconds("01:30") == 90.0
    assert parse_timestamp_seconds("1:02:03.5") == 3723.5
    assert parse_timestamp_seconds("") is None
    assert format_timestamp(80.0) == "01:20"
    assert format_timestamp(10.1) == "00:10.1"
    assert format_timestamp(10.4) == "00:10.4"
    assert format_timestamp(3723.5) == "01:02:03.5"
    for bad in ("01:99", "abc", True, False, float("nan"), float("inf"), 999_999_999, "9999999"):
        with pytest.raises(ValueError):
            parse_timestamp_seconds(bad)  # type: ignore[arg-type]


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
    assert cmd[-2:] == ["--", clip_job.url]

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


def test_parse_ffmpeg_progress_line():
    from app.queue_manager import parse_ffmpeg_progress_line

    parsed = parse_ffmpeg_progress_line(
        "frame=  254 fps=169 q=-1.0 size=   10240KiB time=00:01:30.50 bitrate= 925.4kbits/s speed=7.50x"
    )
    assert parsed is not None
    assert parsed["size_bytes"] == 10240 * 1024
    assert parsed["time_seconds"] == 90.5
    assert parsed["speed_x"] == 7.5
    assert parsed["bitrate_bps"] > 0
    assert parse_ffmpeg_progress_line("[in#0/hls] Opening segment") is None


@pytest.mark.asyncio
async def test_multiline_dash_and_ffmpeg_cr_progress_streaming(test_config, monkeypatch):
    import os
    import socket
    import stat

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    # Fake yt-dlp emitting dual-stream DASH ("1: YTDLP_PROG...", "2: YTDLP_PROG...")
    fake_dash = test_config.ytdlp_bin
    fake_dash.write_text(
        """#!/usr/bin/env python3
import sys, time
from pathlib import Path
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
print("[youtube] Downloading webpage", flush=True)
print("[youtube] Solving JS challenges using deno", flush=True)
print('YTDLP_META {"title":"Big Video","thumbnail":null,"duration":100,"is_live":false}', flush=True)
print("1: YTDLP_PROG\\tdownloading\\t200000000\\t600000000\\tNA\\t20000000\\t20\\t10\\t30\\t10", flush=True)
print("2: YTDLP_PROG\\tdownloading\\t50000000\\t100000000\\tNA\\t5000000\\t10\\t5\\t10\\t10", flush=True)
time.sleep(0.3)
print("1: YTDLP_PROG\\tdownloading\\t400000000\\t600000000\\tNA\\t20000000\\t10\\t20\\t30\\t20", flush=True)
print("2: YTDLP_PROG\\tfinished\\t100000000\\t100000000\\tNA\\t5000000\\t0\\t10\\t10\\t20", flush=True)
(out_dir / "Big Video [id1].mkv").write_bytes(b"X" * 1024)
""",
        encoding="utf-8",
    )
    os.chmod(fake_dash, stat.S_IRWXU)

    store = SettingsStore(test_config.settings_file, "nightly")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

    sid = str(uuid.uuid4())
    sub = qm.subscribe(sid)
    job = DownloadJob(id="dash-1", session_id=sid, url="https://youtube.com/watch?v=id1", site_key="youtube.com")
    qm._jobs[job.id] = job
    job.status = "starting"

    await qm._run_download_job(job)

    events = []
    while not sub.empty():
        events.append(sub.get_nowait()["data"])

    dl_events = [e for e in events if e["status"] == "downloading"]
    assert len(dl_events) >= 2, events
    # Aggregated across stream 1 (400MB/600MB) + stream 2 (100MB/100MB) = 500MB/700MB (~71.4%)
    last_dl = dl_events[-1]
    assert last_dl["downloaded_bytes"] == 500_000_000
    assert last_dl["total_bytes"] == 700_000_000
    assert 70.0 <= last_dl["progress"] <= 72.0
    assert job.status == "ready"

    # Now test FFmpegFD \r-delimited stderr progress lines (without YTDLP_PROG)
    fake_dash.write_text(
        """#!/usr/bin/env python3
import sys, time
from pathlib import Path
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
print('YTDLP_META {"title":"HLS Movie","thumbnail":null,"duration":100,"is_live":false}', flush=True)
sys.stderr.write("  Duration: 00:01:40.00, start: 0.000000\\n")
sys.stderr.write("frame=  100 fps=50 size=  10240KiB time=00:00:25.00 bitrate=3355.0kbits/s speed=4.0x\\r")
sys.stderr.flush()
time.sleep(0.3)
sys.stderr.write("frame=  200 fps=50 size=  20480KiB time=00:00:50.00 bitrate=3355.0kbits/s speed=4.0x\\r")
sys.stderr.flush()
(out_dir / "HLS Movie [id2].mp4").write_bytes(b"Y" * 1024)
""",
        encoding="utf-8",
    )
    os.chmod(fake_dash, stat.S_IRWXU)

    job2 = DownloadJob(id="ff-1", session_id=sid, url="https://example.com/hls.m3u8", site_key="example.com")
    qm._jobs[job2.id] = job2
    job2.status = "starting"
    await qm._run_download_job(job2)

    events2 = []
    while not sub.empty():
        events2.append(sub.get_nowait()["data"])
    ff_dl = [e for e in events2 if e["status"] == "downloading"]
    assert len(ff_dl) >= 2, events2
    assert ff_dl[0]["progress"] == 25.0
    assert ff_dl[-1]["progress"] == 50.0
    assert ff_dl[-1]["downloaded_bytes"] == 20480 * 1024
    assert job2.status == "ready"


@pytest.mark.asyncio
async def test_download_retries_with_impersonate_on_403(test_config, monkeypatch):
    import os
    import socket
    import stat

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    from app.ytdlp_manager import should_retry_with_impersonate

    assert should_retry_with_impersonate("ERROR: [generic] xyz: HTTP Error 403: Blocked") is True
    assert should_retry_with_impersonate("ERROR: [Reddit] abc: Your IP address is unable to access the Reddit API") is True
    assert should_retry_with_impersonate("ERROR: Video unavailable") is False

    # Fake yt-dlp that returns 403 unless --impersonate is passed (and checks --cookies is still passed)
    fake_yt = test_config.ytdlp_bin
    fake_yt.write_text(
        """#!/usr/bin/env python3
import sys
from pathlib import Path
if "--impersonate" not in sys.argv:
    sys.stderr.write("ERROR: [generic] zv89: Unable to download webpage: HTTP Error 403: Blocked\\n")
    sys.exit(1)
imp_val = sys.argv[sys.argv.index("--impersonate") + 1]
assert imp_val == "chrome", f"Unexpected impersonate target: {imp_val!r}"
assert "--cookies" in sys.argv, f"Expected --cookies in {sys.argv}"
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
(out_dir / "Reddit Clip [zv89].mp4").write_bytes(b"R" * 512)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)

    store = SettingsStore(test_config.settings_file, "nightly")
    ytdlp = YtdlpManager(test_config, store)
    # Force impersonate support True for this unit test regardless of optional curl_cffi
    ytdlp._impersonate_supported = True
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

    sid = str(uuid.uuid4())
    cookies.save_private_cookie(
        sid,
        "cookies.txt",
        b"# Netscape HTTP Cookie File\n.reddit.com\tTRUE\t/\tTRUE\t0\treddit_session\ttok\n",
    )
    job = DownloadJob(id="rd-403", session_id=sid, url="https://v.redd.it/zv89", site_key="reddit.com")
    qm._jobs[job.id] = job
    job.status = "starting"

    await qm._run_download_job(job)
    assert job.status == "ready", f"Expected ready after impersonate retry, got {job.status}: {job.error}"
    assert job.filename == "Reddit Clip [zv89].mp4"


@pytest.mark.asyncio
async def test_clip_download_progress_uses_clip_duration_and_scaled_estimate(test_config, monkeypatch):
    import os
    import socket
    import stat

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    # 1. FFmpegFD clip progress: 30s clip (01:00-01:30) of a 600s (10 min) video
    # At time=00:00:15.00, progress should be 50% of the clip (NOT 2.5% of the full video!)
    fake_yt = test_config.ytdlp_bin
    fake_yt.write_text(
        """#!/usr/bin/env python3
import sys, time
from pathlib import Path
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
print('YTDLP_META {"title":"Long Video","thumbnail":null,"duration":600,"is_live":false}', flush=True)
sys.stderr.write("frame=  450 fps=60 size=   5120KiB time=00:00:15.00 bitrate=2796.0kbits/s speed=2.0x\\r")
sys.stderr.flush()
time.sleep(0.35)
sys.stderr.write("frame=  750 fps=60 size=   8192KiB time=00:00:24.00 bitrate=2796.0kbits/s speed=2.0x\\r")
sys.stderr.flush()
(out_dir / "Long Video [c1].mp4").write_bytes(b"C" * 1024)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)

    store = SettingsStore(test_config.settings_file, "nightly")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

    sid = str(uuid.uuid4())
    sub = qm.subscribe(sid)
    job = DownloadJob(
        id="clip-ff",
        session_id=sid,
        url="https://example.com/long",
        site_key="example.com",
        clip_start=60.0,
        clip_end=90.0,
        duration=600.0,
    )
    qm._jobs[job.id] = job
    job.status = "starting"
    await qm._run_download_job(job)

    events = []
    while not sub.empty():
        events.append(sub.get_nowait()["data"])
    dl_events = [e for e in events if e["status"] == "downloading"]
    assert len(dl_events) >= 2, events
    assert dl_events[0]["progress"] == 50.0
    assert dl_events[-1]["progress"] == 80.0
    # Estimated clip total at 80% for 8 MiB is ~10 MiB; full video estimate ~200 MiB (20x clip)
    assert 9_000_000 <= dl_events[-1]["total_bytes"] <= 11_500_000
    assert dl_events[-1]["full_video_bytes"] > dl_events[-1]["total_bytes"] * 10
    assert job.status == "ready"

    # 2. Native YTDLP_PROG clip: yt-dlp reports full-file 400 MB total while downloading a 60s clip (10%) of 600s video
    fake_yt.write_text(
        """#!/usr/bin/env python3
import sys, time
from pathlib import Path
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
print('YTDLP_META {"title":"Long DASH","thumbnail":null,"duration":600,"is_live":false}', flush=True)
print("YTDLP_PROG\\tdownloading\\t20000000\\t400000000\\tNA\\t5000000\\t76\\tNA\\tNA\\t4", flush=True)
time.sleep(0.3)
(out_dir / "Long DASH [c2].mp4").write_bytes(b"D" * 1024)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)

    job2 = DownloadJob(
        id="clip-prog",
        session_id=sid,
        url="https://example.com/long-dash",
        site_key="example.com",
        clip_start=0.0,
        clip_end=60.0,
        duration=600.0,
    )
    qm._jobs[job2.id] = job2
    job2.status = "starting"
    await qm._run_download_job(job2)

    events2 = []
    while not sub.empty():
        events2.append(sub.get_nowait()["data"])
    dl2 = [e for e in events2 if e["status"] == "downloading"]
    assert dl2, events2
    # Scaled total = 400MB * (60/600) = 40MB; 20MB / 40MB = 50%
    assert dl2[-1]["total_bytes"] == 40_000_000
    assert dl2[-1]["full_video_bytes"] == 400_000_000
    assert dl2[-1]["progress"] == 50.0
    assert job2.status == "ready"


@pytest.mark.asyncio
async def test_dotfile_video_title_and_resumable_part(test_config, monkeypatch):
    import os
    import socket
    import stat

    from app.queue_manager import find_payload, has_resumable_parts

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    # 1. Video title starting with "." (e.g. ".NET 9 Overview [abc].mp4") must succeed
    fake_yt = test_config.ytdlp_bin
    fake_yt.write_text(
        """#!/usr/bin/env python3
import sys
from pathlib import Path
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
(out_dir / ".NET 9 Overview [abc].mp4").write_bytes(b"M" * 2048)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)

    store = SettingsStore(test_config.settings_file, "stable")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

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
async def test_cancel_active_download_reaps_process_and_dismiss_cleans_dir(test_config, monkeypatch):
    import os
    import socket
    import stat

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    pid_file = test_config.tmp_dir / "active_dl.pid"
    fake_yt = test_config.ytdlp_bin
    fake_yt.write_text(
        f"""#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
open({str(pid_file)!r}, "w").write(str(os.getpid()))
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
(out_dir / "running.mp4.part").write_bytes(b"P" * 1024)
time.sleep(30)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)

    store = SettingsStore(test_config.settings_file, "stable")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

    sid = str(uuid.uuid4())
    from app.models import CreateDownloadRequest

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
async def test_concurrent_enqueue_respects_capacity_and_info_json_permissions(test_config, monkeypatch):
    import os
    import socket
    import stat

    import app.queue_manager as qm_mod
    from app.models import CreateDownloadRequest
    from app.probe import ProbeInfoCache

    monkeypatch.setattr(qm_mod, "MAX_JOBS_PER_SESSION", 5)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    store = SettingsStore(test_config.settings_file, "stable")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    probe_cache = ProbeInfoCache()
    qm = QueueManager(test_config, ytdlp, cookies, probe_cache=probe_cache)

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
    fake_yt = test_config.ytdlp_bin
    fake_yt.write_text(
        f"""#!/usr/bin/env python3
import os, stat, sys
from pathlib import Path
info_p = Path(sys.argv[sys.argv.index("--load-info-json") + 1])
open({str(mode_log)!r}, "w").write(oct(stat.S_IMODE(info_p.stat().st_mode)))
out_dir = Path(sys.argv[sys.argv.index("-o") + 1]).parent
(out_dir / "Cached [c].mp4").write_bytes(b"X" * 1024)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)
    probe_cache.put(sid, "https://example.com/cached", {"webpage_url": "https://example.com/cached", "formats": [{"url": "https://cdn/v.mp4"}]})
    j = DownloadJob(id="info-perm", session_id=sid, url="https://example.com/cached", site_key="example.com")
    qm._jobs[j.id] = j
    j.status = "starting"
    await qm._run_download_job(j)
    assert j.status == "ready"
    assert mode_log.read_text().strip() == "0o600"


@pytest.mark.asyncio
async def test_live_finalize_populates_duration_via_ffprobe(test_config):
    import shutil

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return

    store = SettingsStore(test_config.settings_file, "stable")
    ytdlp = YtdlpManager(test_config, store)
    cookies = CookieManager(test_config.cookies_dir, test_config.session_cookies_dir)
    qm = QueueManager(test_config, ytdlp, cookies)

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
