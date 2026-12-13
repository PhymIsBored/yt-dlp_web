from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.config import SettingsStore, format_timestamp, normalize_site_key, parse_timestamp_seconds
from app.cookies import CookieManager
from app.models import DownloadJob
from app.queue_manager import QueueManager, parse_ffmpeg_progress_line
from app.ytdlp_manager import YtdlpManager, should_retry_with_impersonate

YTDLP_HEADER = 'import sys, time\nfrom pathlib import Path\nout_dir = Path(sys.argv[sys.argv.index("-o") + 1]).parent\n'


def _make_qm(cfg, channel: str = "stable") -> tuple[QueueManager, YtdlpManager, CookieManager]:
    ytdlp = YtdlpManager(cfg, SettingsStore(cfg.settings_file, channel))
    cookies = CookieManager(cfg.cookies_dir, cfg.session_cookies_dir)
    return QueueManager(cfg, ytdlp, cookies), ytdlp, cookies


def _job(sid: str, jid: str, url: str, **kw) -> DownloadJob:
    kw.setdefault("site_key", normalize_site_key(url))
    return DownloadJob(id=jid, session_id=sid, url=url, **kw)


async def _run_sim(
    write_script, cfg, qm: QueueManager, sub, job: DownloadJob, out_name: str, steps: list[tuple[str, object]]
) -> tuple[list[dict], list[dict]]:
    body = (
        f"for kind, val in {steps!r}:\n"
        "    if kind == 'sleep':\n"
        "        time.sleep(val)\n"
        "    elif kind == 'err':\n"
        "        sys.stderr.write(val)\n"
        "        sys.stderr.flush()\n"
        "    else:\n"
        "        print(val, flush=True)\n"
        f"(out_dir / {out_name!r}).write_bytes(b'X' * 1024)\n"
    )
    write_script(cfg.ytdlp_bin, body, header=YTDLP_HEADER)
    qm._jobs[job.id] = job
    job.status = "starting"
    await qm._run_download_job(job)
    events = [sub.get_nowait()["data"] for _ in range(sub.qsize())]
    return events, [e for e in events if e["status"] == "downloading"]


def test_normalize_site_key():
    for url, site in (
        ("https://youtu.be/abc", "youtube.com"), ("https://m.youtube.com/watch?v=123", "youtube.com"),
        ("https://www.vimeo.com/12345", "vimeo.com"), ("https://www.ardmediathek.de/video/x", "ardmediathek.de"),
        ("https://x.com/user/status/1", "twitter.com"), ("http://127.0.0.1:8080/video.mp4", "127.0.0.1"),
    ):
        assert normalize_site_key(url) == site


def test_parse_timestamp_seconds():
    for raw, expected in (("90", 90.0), ("01:30", 90.0), ("1:02:03.5", 3723.5), ("", None)):
        assert parse_timestamp_seconds(raw) == expected
    for seconds, expected in ((80.0, "01:20"), (10.1, "00:10.1"), (10.4, "00:10.4"), (3723.5, "01:02:03.5")):
        assert format_timestamp(seconds) == expected
    for invalid in ("01:99", "abc"):
        with pytest.raises(ValueError):
            parse_timestamp_seconds(invalid)


def test_fair_per_site_scheduling(test_config):
    qm, _, _ = _make_qm(test_config)
    sid = str(uuid.uuid4())
    specs = [
        ("yt1", "https://youtube.com/watch?v=1", 1.0), ("yt2", "https://youtu.be/2", 2.0),
        ("yt3", "https://youtube.com/watch?v=3", 3.0), ("vm1", "https://vimeo.com/1", 4.0),
        ("ard1", "https://ardmediathek.de/1", 5.0),
    ]
    jobs = {jid: _job(sid, jid, url, created_at=ts) for jid, url, ts in specs}
    qm._jobs.update(jobs)

    picked = []
    for _ in range(3):
        nxt = qm._pick_next_queued_job()
        assert nxt is not None
        nxt.status = "downloading"
        qm._active_downloads[nxt.id] = None  # type: ignore[assignment]
        picked.append(nxt.site_key)

    assert set(picked) == {"youtube.com", "vimeo.com", "ardmediathek.de"}
    assert qm._pick_next_queued_job() is None

    qm._active_downloads.pop("vm1")
    jobs["vm1"].status = "ready"
    assert qm._pick_next_queued_job() is None

    qm._active_downloads.pop("yt1")
    jobs["yt1"].status = "ready"
    nxt = qm._pick_next_queued_job()
    assert nxt is not None and nxt.id == "yt2"


def test_build_ytdlp_command_variants(test_config, tmp_path: Path):
    qm, _, _ = _make_qm(test_config)
    sid = str(uuid.uuid4())

    def _cmd(job: DownloadJob, cookie: Path | None = None, **kw) -> list[str]:
        return qm.build_ytdlp_command(job, tmp_path, cookie, **kw)

    clip_job = _job(
        sid, "j1", "https://youtube.com/watch?v=abc", mode="video", resolution="1080",
        video_container="mp4", clip_start=80.0, clip_end=225.0, exact_cut=True,
    )
    cmd = _cmd(clip_job, tmp_path / "c.txt")
    assert {
        "--no-playlist", "--continue", "--no-simulate", "--download-sections", "*01:20-03:45",
        "--force-keyframes-at-cuts", "--merge-output-format", "mp4", "--cookies",
    } <= set(cmd)
    assert cmd[-2:] == ["--", clip_job.url]

    live_job = _job(
        sid, "j2", "https://youtube.com/watch?v=live1", mode="video", resolution="720",
        is_live=True, live_from_start=True,
    )
    live_cmd = _cmd(live_job)
    assert {"--hls-use-mpegts", "--live-from-start"} <= set(live_cmd) and "--download-sections" not in live_cmd

    audio_job = _job(sid, "j3", "https://soundcloud.com/a/b", mode="audio", audio_format="opus")
    assert {"-x", "--audio-format", "opus"} <= set(_cmd(audio_job))

    auto_job = _job(sid, "j4", "https://youtube.com/watch?v=auto")
    assert auto_job.video_container == "best" and "--merge-output-format" not in _cmd(auto_job)

    mkv_job = _job(sid, "j5", "https://youtube.com/watch?v=mkv1", video_container="mkv")
    assert {"--merge-output-format", "mkv"} <= set(_cmd(mkv_job))

    cached_cmd = _cmd(auto_job, info_json_path=tmp_path / "cached.info.json")
    assert "--load-info-json" in cached_cmd and auto_job.url not in cached_cmd


def test_parse_ffmpeg_progress_line():
    parsed = parse_ffmpeg_progress_line(
        "frame=  254 fps=169 q=-1.0 size=   10240KiB time=00:01:30.50 bitrate= 925.4kbits/s speed=7.50x"
    )
    assert parsed is not None
    assert parsed["size_bytes"] == 10240 * 1024 and parsed["time_seconds"] == 90.5
    assert parsed["speed_x"] == 7.5 and parsed["bitrate_bps"] > 0
    assert parse_ffmpeg_progress_line("[in#0/hls] Opening segment") is None


@pytest.mark.asyncio
async def test_multiline_dash_and_ffmpeg_cr_progress_streaming(test_config, write_script):
    qm, _, _ = _make_qm(test_config, "nightly")
    sid = str(uuid.uuid4())
    sub = qm.subscribe(sid)

    job = _job(sid, "dash-1", "https://youtube.com/watch?v=id1")
    events, dl_events = await _run_sim(write_script, test_config, qm, sub, job, "Big Video [id1].mkv", [
        ("out", "[youtube] Downloading webpage"),
        ("out", "[youtube] Solving JS challenges using deno"),
        ("out", 'YTDLP_META {"title":"Big Video","thumbnail":null,"duration":100,"is_live":false}'),
        ("out", "1: YTDLP_PROG\tdownloading\t200000000\t600000000\tNA\t20000000\t20\t10\t30\t10"),
        ("out", "2: YTDLP_PROG\tdownloading\t50000000\t100000000\tNA\t5000000\t10\t5\t10\t10"),
        ("sleep", 0.3),
        ("out", "1: YTDLP_PROG\tdownloading\t400000000\t600000000\tNA\t20000000\t10\t20\t30\t20"),
        ("out", "2: YTDLP_PROG\tfinished\t100000000\t100000000\tNA\t5000000\t0\t10\t10\t20"),
    ])
    assert len(dl_events) >= 2, events
    last_dl = dl_events[-1]
    assert last_dl["downloaded_bytes"] == 500_000_000 and last_dl["total_bytes"] == 700_000_000
    assert 70.0 <= last_dl["progress"] <= 72.0
    assert job.status == "ready"

    job2 = _job(sid, "ff-1", "https://example.com/hls.m3u8")
    events2, ff_dl = await _run_sim(write_script, test_config, qm, sub, job2, "HLS Movie [id2].mp4", [
        ("out", 'YTDLP_META {"title":"HLS Movie","thumbnail":null,"duration":100,"is_live":false}'),
        ("err", "  Duration: 00:01:40.00, start: 0.000000\n"),
        ("err", "frame=  100 fps=50 size=  10240KiB time=00:00:25.00 bitrate=3355.0kbits/s speed=4.0x\r"),
        ("sleep", 0.3),
        ("err", "frame=  200 fps=50 size=  20480KiB time=00:00:50.00 bitrate=3355.0kbits/s speed=4.0x\r"),
    ])
    assert len(ff_dl) >= 2, events2
    assert ff_dl[0]["progress"] == 25.0 and ff_dl[-1]["progress"] == 50.0
    assert ff_dl[-1]["downloaded_bytes"] == 20480 * 1024
    assert job2.status == "ready"


@pytest.mark.asyncio
async def test_download_retries_with_impersonate_on_403(test_config, write_script):
    assert should_retry_with_impersonate("ERROR: [generic] xyz: HTTP Error 403: Blocked") is True
    reddit_err = "ERROR: [Reddit] abc: Your IP address is unable to access the Reddit API"
    assert should_retry_with_impersonate(reddit_err) is True
    assert should_retry_with_impersonate("ERROR: Video unavailable") is False

    write_script(
        test_config.ytdlp_bin,
        """
        if "--impersonate" not in sys.argv:
            sys.stderr.write("ERROR: [generic] zv89: Unable to download webpage: HTTP Error 403: Blocked\\n")
            sys.exit(1)
        assert sys.argv[sys.argv.index("--impersonate") + 1] == "chrome"
        assert "--cookies" in sys.argv
        (out_dir / "Reddit Clip [zv89].mp4").write_bytes(b"R" * 512)
        """,
        header=YTDLP_HEADER,
    )
    qm, ytdlp, cookies = _make_qm(test_config, "nightly")
    ytdlp._impersonate_supported = True
    sid = str(uuid.uuid4())
    cookies.save_private_cookie(
        sid, "cookies.txt", b"# Netscape HTTP Cookie File\n.reddit.com\tTRUE\t/\tTRUE\t0\treddit_session\ttok\n"
    )
    job = _job(sid, "rd-403", "https://v.redd.it/zv89")
    qm._jobs[job.id] = job
    job.status = "starting"
    await qm._run_download_job(job)
    assert job.status == "ready", f"Expected ready after impersonate retry, got {job.status}: {job.error}"
    assert job.filename == "Reddit Clip [zv89].mp4"


@pytest.mark.asyncio
async def test_clip_download_progress_uses_clip_duration_and_scaled_estimate(test_config, write_script):
    qm, _, _ = _make_qm(test_config, "nightly")
    sid = str(uuid.uuid4())
    sub = qm.subscribe(sid)

    job = _job(sid, "clip-ff", "https://example.com/long", clip_start=60.0, clip_end=90.0, duration=600.0)
    events, dl_events = await _run_sim(write_script, test_config, qm, sub, job, "Long Video [c1].mp4", [
        ("out", 'YTDLP_META {"title":"Long Video","thumbnail":null,"duration":600,"is_live":false}'),
        ("err", "frame=  450 fps=60 size=   5120KiB time=00:00:15.00 bitrate=2796.0kbits/s speed=2.0x\r"),
        ("sleep", 0.35),
        ("err", "frame=  750 fps=60 size=   8192KiB time=00:00:24.00 bitrate=2796.0kbits/s speed=2.0x\r"),
    ])
    assert len(dl_events) >= 2, events
    assert dl_events[0]["progress"] == 50.0 and dl_events[-1]["progress"] == 80.0
    assert 9_000_000 <= dl_events[-1]["total_bytes"] <= 11_500_000
    assert dl_events[-1]["full_video_bytes"] > dl_events[-1]["total_bytes"] * 10
    assert job.status == "ready"

    job2 = _job(sid, "clip-prog", "https://example.com/long-dash", clip_start=0.0, clip_end=60.0, duration=600.0)
    events2, dl2 = await _run_sim(write_script, test_config, qm, sub, job2, "Long DASH [c2].mp4", [
        ("out", 'YTDLP_META {"title":"Long DASH","thumbnail":null,"duration":600,"is_live":false}'),
        ("out", "YTDLP_PROG\tdownloading\t20000000\t400000000\tNA\t5000000\t76\tNA\tNA\t4"),
        ("sleep", 0.3),
    ])
    assert dl2, events2
    assert dl2[-1]["total_bytes"] == 40_000_000 and dl2[-1]["full_video_bytes"] == 400_000_000
    assert dl2[-1]["progress"] == 50.0
    assert job2.status == "ready"
