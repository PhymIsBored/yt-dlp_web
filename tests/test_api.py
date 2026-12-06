from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.models import DownloadJob, PlaylistGroup


def _sid(client: TestClient) -> str:
    raw = client.cookies.get("ytdlp_session")
    assert raw and "." in raw
    return raw.rsplit(".", 1)[0]


def test_session_isolation_and_safe_download_deletion(test_config):
    app = create_app(test_config)
    with TestClient(app) as client_a:
        client_b = TestClient(app)
        # Obtain distinct session cookies
        r_a = client_a.get("/api/queue")
        r_b = client_b.get("/api/queue")
        assert r_a.status_code == 200 and r_b.status_code == 200
        sid_a = _sid(client_a)
        sid_b = _sid(client_b)
        assert sid_a and sid_b and sid_a != sid_b

        # Seed a ready job for Session A
        qm = app.state.queue_manager
        job = DownloadJob(
            id="job-ready-1",
            session_id=sid_a,
            url="https://example.com/v1",
            site_key="example.com",
            status="ready",
            title="Test Video",
            filename="Test Video.mp4",
            final_size=1024,
        )
        qm._jobs[job.id] = job
        job_dir = qm.job_dir(job.id)
        job_dir.mkdir(parents=True)
        payload = b"0123456789abcdef" * 64
        (job_dir / job.filename).write_bytes(payload)

        # Session B MUST NOT see, cancel, or download Session A's job
        assert client_b.get("/api/queue").json()["jobs"] == []
        assert client_b.get(f"/api/downloads/{job.id}/file").status_code == 404
        assert client_b.post(f"/api/downloads/{job.id}/cancel").status_code == 404
        assert client_b.delete(f"/api/downloads/{job.id}").status_code == 404

        # HEAD request MUST NOT delete the file
        head_res = client_a.head(f"/api/downloads/{job.id}/file")
        assert head_res.status_code == 200
        assert head_res.headers["content-length"] == str(len(payload))
        assert (job_dir / job.filename).is_file()
        assert job.status == "ready"

        # Partial Range request (not reaching EOF) MUST NOT delete the file
        range_res = client_a.get(f"/api/downloads/{job.id}/file", headers={"Range": "bytes=0-15"})
        assert range_res.status_code == 206
        assert range_res.content == payload[:16]
        assert (job_dir / job.filename).is_file()
        assert job.status == "ready"

        # Full GET downloads exact bytes, marks status='downloaded', and RETAINS file until dismiss/reload
        full_res = client_a.get(f"/api/downloads/{job.id}/file")
        assert full_res.status_code == 200
        assert full_res.content == payload
        assert (job_dir / job.filename).is_file()
        assert job.status == "downloaded"

        # User can re-download the same file before dismissing or reloading!
        again_res = client_a.get(f"/api/downloads/{job.id}/file")
        assert again_res.status_code == 200
        assert again_res.content == payload
        assert job.status == "downloaded"

        # Page reload cleanup removes downloaded item AND deletes its directory from disk
        clean_res = client_a.post("/api/session/cleanup-ephemeral")
        assert clean_res.status_code == 200
        assert clean_res.json()["removed"] == 1
        assert not job_dir.exists()
        assert client_a.get("/api/queue").json()["jobs"] == []


def test_cancelled_resumable_and_reload_cleanup(test_config):
    app = create_app(test_config)
    with TestClient(app) as client:
        client.get("/api/queue")
        sid = _sid(client)
        qm = app.state.queue_manager

        # Seed one cancelled job with .part file and one ready job
        c_job = DownloadJob(
            id="job-cancelled-1",
            session_id=sid,
            url="https://example.com/c",
            site_key="example.com",
            status="cancelled",
            resumable=True,
        )
        r_job = DownloadJob(
            id="job-ready-keep",
            session_id=sid,
            url="https://example.com/r",
            site_key="example.com",
            status="ready",
            filename="keep.mp4",
            final_size=10,
        )
        qm._jobs[c_job.id] = c_job
        qm._jobs[r_job.id] = r_job
        c_dir = qm.job_dir(c_job.id)
        c_dir.mkdir(parents=True)
        (c_dir / "video.mp4.part").write_bytes(b"partial-bytes")
        r_dir = qm.job_dir(r_job.id)
        r_dir.mkdir(parents=True)
        (r_dir / "keep.mp4").write_bytes(b"0123456789")

        # Reload triggers ephemeral cleanup -> cancelled + .part removed, ready preserved!
        res = client.post("/api/session/cleanup-ephemeral")
        assert res.status_code == 200
        assert res.json()["removed"] == 1
        assert not c_dir.exists()
        assert r_dir.exists()
        remaining = client.get("/api/queue").json()["jobs"]
        assert [j["id"] for j in remaining] == ["job-ready-keep"]


def test_playlist_zip_download_and_deletion(test_config):
    app = create_app(test_config)
    with TestClient(app) as client:
        client.get("/api/queue")
        sid = _sid(client)
        qm = app.state.queue_manager

        gid = "pl-group-1"
        qm._playlist_groups[gid] = PlaylistGroup(id=gid, session_id=sid, title="My Mix", url="https://example.com/pl")
        for idx in (1, 2):
            jid = f"pl-item-{idx}"
            fname = f"Track {idx}.opus"
            job = DownloadJob(
                id=jid,
                session_id=sid,
                url=f"https://example.com/v{idx}",
                site_key="example.com",
                mode="audio",
                audio_format="opus",
                playlist_group_id=gid,
                playlist_title="My Mix",
                playlist_index=idx,
                status="ready",
                filename=fname,
                final_size=12,
            )
            qm._jobs[jid] = job
            d = qm.job_dir(jid)
            d.mkdir(parents=True)
            (d / fname).write_bytes(f"audio-data-{idx}".encode("utf-8"))

        zip_res = client.get(f"/api/playlists/{gid}/zip")
        assert zip_res.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
            assert zf.testzip() is None
            assert zf.read("Track 1.opus") == b"audio-data-1"
            assert zf.read("Track 2.opus") == b"audio-data-2"

        # Both items marked downloaded AND retained until dismiss/reload so ZIP can be re-downloaded
        assert qm._jobs["pl-item-1"].status == "downloaded"
        assert qm._jobs["pl-item-2"].status == "downloaded"
        assert qm.job_dir("pl-item-1").exists()
        assert qm.job_dir("pl-item-2").exists()

        zip_again = client.get(f"/api/playlists/{gid}/zip")
        assert zip_again.status_code == 200

        # Dismissing playlist deletes all files from disk
        del_res = client.delete(f"/api/playlists/{gid}")
        assert del_res.status_code == 200
        assert not qm.job_dir("pl-item-1").exists()
        assert not qm.job_dir("pl-item-2").exists()


def test_cleanup_worker_expires_stale_and_orphans(test_config):
    import asyncio

    app = create_app(test_config)
    with TestClient(app) as client:
        client.get("/api/queue")
        sid = _sid(client)
        qm = app.state.queue_manager
        cw = app.state.cleanup_worker

        old_job = DownloadJob(
            id="expired-1",
            session_id=sid,
            url="https://example.com/old",
            site_key="example.com",
            status="ready",
            filename="old.mp4",
            updated_at=time.time() - 5000,
        )
        active_transfer_job = DownloadJob(
            id="serving-1",
            session_id=sid,
            url="https://example.com/serving",
            site_key="example.com",
            status="ready",
            filename="serving.mp4",
            updated_at=time.time() - 5000,
            active_transfers=1,
        )
        qm._jobs[old_job.id] = old_job
        qm._jobs[active_transfer_job.id] = active_transfer_job
        qm.job_dir(old_job.id).mkdir(parents=True)
        qm.job_dir(active_transfer_job.id).mkdir(parents=True)

        orphan_dir = test_config.downloads_dir / "untracked-orphan"
        orphan_dir.mkdir(parents=True)
        import os

        old_ts = time.time() - 300
        os.utime(orphan_dir, (old_ts, old_ts))

        stats = asyncio.run(cw.cleanup_once())
        assert stats["expired_jobs"] == 1
        assert stats["orphan_dirs"] == 1
        assert "expired-1" not in qm._jobs
        assert not qm.job_dir("expired-1").exists()
        assert not orphan_dir.exists()
        # Active transfer was protected!
        assert "serving-1" in qm._jobs
        assert qm.job_dir("serving-1").exists()


def test_thumbnail_ssrf_blocked(test_config):
    app = create_app(test_config)
    with TestClient(app) as client:
        assert client.get("/api/thumbnail", params={"url": "http://127.0.0.1:5000/api/health"}).status_code == 400
        assert client.get("/api/thumbnail", params={"url": "http://169.254.169.254/latest/meta-data/"}).status_code == 400
        assert client.get("/api/thumbnail", params={"url": "file:///etc/passwd"}).status_code == 400


def test_cookies_api_endpoints(test_config):
    (test_config.cookies_dir / "shared_yt.txt").write_text(
        "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1999999999\tA\t1\n",
        encoding="utf-8",
    )
    app = create_app(test_config)
    with TestClient(app) as client:
        res = client.get("/api/cookies")
        assert res.status_code == 200
        data = res.json()
        assert len(data["shared"]) == 1
        assert data["shared"][0]["filename"] == "shared_yt.txt"
        assert data["shared"][0]["readonly"] is True

        # Upload private cookie file
        up = client.post(
            "/api/cookies/upload",
            files=[("files", ("insta.txt", b".instagram.com\tTRUE\t/\tTRUE\t1999999999\tsid\txyz\n", "text/plain"))],
        )
        assert up.status_code == 200
        assert len(up.json()["cookies"]["private"]) == 1

        # Toggle shared off
        tog = client.patch("/api/cookies/shared:shared_yt.txt", json={"enabled": False})
        assert tog.status_code == 200
        assert tog.json()["shared"][0]["enabled"] is False

        # Delete private cookie
        dele = client.delete("/api/cookies/insta.txt")
        assert dele.status_code == 200
        assert dele.json()["private"] == []


def test_post_transcode_cancel_restores_original_ready(test_config):
    app = create_app(test_config)
    with TestClient(app) as client:
        client.get("/api/queue")
        sid = _sid(client)
        qm = app.state.queue_manager

        # Occupy the single transcode slot with a dummy placeholder so our job stays queued in transcode_queue
        qm._active_transcodes["blocker"] = None  # type: ignore[assignment]

        job = DownloadJob(
            id="job-ready-xc",
            session_id=sid,
            url="https://example.com/big",
            site_key="example.com",
            mode="video",
            status="ready",
            filename="big.mp4",
            final_size=500,
        )
        qm._jobs[job.id] = job
        d = qm.job_dir(job.id)
        d.mkdir(parents=True)
        (d / "big.mp4").write_bytes(b"X" * 500)

        # Request post-download transcode
        res = client.post(f"/api/downloads/{job.id}/transcode", json={"preset": "compact"})
        assert res.status_code == 200
        assert res.json()["status"] == "transcoding"

        # Cancel while queued for transcode -> MUST restore original file back to ready!
        c_res = client.post(f"/api/downloads/{job.id}/cancel")
        assert c_res.status_code == 200
        assert c_res.json()["status"] == "ready"
        assert (d / "big.mp4").is_file()
        qm._active_transcodes.pop("blocker", None)


def test_live_ts_finalize_remux(test_config):
    import asyncio
    import shutil

    if not shutil.which("ffmpeg"):
        return

    app = create_app(test_config)
    qm = app.state.queue_manager
    job = DownloadJob(
        id="live-remux-1",
        session_id="00000000-0000-0000-0000-000000000001",
        url="https://example.com/live",
        site_key="example.com",
        mode="video",
        video_container="mp4",
        is_live=True,
    )
    d = qm.job_dir(job.id)
    d.mkdir(parents=True)
    raw_ts = d / "Stream Title [live1].ts.part"

    async def _run():
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=320x240:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:v",
            "mpeg2video",
            "-c:a",
            "mp2",
            "-f",
            "mpegts",
            str(raw_ts),
        )
        assert await proc.wait() == 0
        final_path = await qm._finalize_live_raw_file(job, raw_ts, d)
        assert final_path.is_file()
        assert final_path.stat().st_size > 0
        assert final_path.suffix in {".mp4", ".mkv"}

    asyncio.run(_run())


def test_downloads_dir_independent_from_data_dir(tmp_path: Path, monkeypatch):
    from app.config import load_config

    data_p = tmp_path / "local_data"
    nas_dl_p = tmp_path / "nas_downloads"
    monkeypatch.setenv("DATA_DIR", str(data_p))
    monkeypatch.setenv("DOWNLOADS_DIR", str(nas_dl_p))
    cfg = load_config()
    assert cfg.data_dir == data_p.resolve()
    assert cfg.downloads_dir == nas_dl_p.resolve()
    assert cfg.downloads_dir.is_dir()
    assert not (cfg.data_dir / "downloads").exists()


def test_retranscode_preserves_original_and_local_clip(test_config):
    import json
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return

    app = create_app(test_config)
    with TestClient(app) as client:
        client.get("/api/queue")
        sid = _sid(client)
        qm = app.state.queue_manager

        job = DownloadJob(
            id="job-full-src",
            session_id=sid,
            url="https://example.com/demo",
            site_key="example.com",
            mode="video",
            status="downloaded",
            title="Demo Full Video",
            filename="Demo Full Video.mp4",
            original_filename="Demo Full Video.mp4",
            duration=5.0,
        )
        qm._jobs[job.id] = job
        d = qm.job_dir(job.id)
        d.mkdir(parents=True)
        src_path = d / job.filename

        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=5:size=1280x720:rate=24",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                "-c:v", "mpeg4", "-g", "24", "-q:v", "3",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(src_path),
            ],
            check=True,
        )
        orig_bytes = src_path.read_bytes()
        job.final_size = len(orig_bytes)
        job.original_size = len(orig_bytes)

        # 1. Re-transcode an already 'downloaded' video -> keeps original intact!
        xc = client.post(f"/api/downloads/{job.id}/transcode", json={"preset": "compact"})
        assert xc.status_code == 200
        for _ in range(100):
            cur = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == job.id)
            if cur["status"] == "ready":
                break
            time.sleep(0.15)
        assert cur["status"] == "ready"
        assert cur["transcoded_preset"] == "compact"
        assert cur["has_original"] is True
        assert src_path.is_file()  # original still preserved on disk!

        # Can download BOTH the transcoded file and the untouched original
        orig_dl = client.get(f"/api/downloads/{job.id}/file", params={"variant": "original"})
        assert orig_dl.status_code == 200
        assert orig_dl.content == orig_bytes

        # 2a. Fast stream-copy clip (exact_cut=False)
        fast_clip = client.post(
            f"/api/downloads/{job.id}/clip",
            json={"clip_start": "00:01", "clip_end": "00:04", "exact_cut": False},
        )
        assert fast_clip.status_code == 201, fast_clip.text
        fast_id = fast_clip.json()["id"]
        for _ in range(100):
            fcj = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == fast_id)
            if fcj["status"] in {"ready", "failed"}:
                break
            time.sleep(0.1)
        assert fcj["status"] == "ready", fcj
        assert (qm.job_dir(fast_id) / fcj["filename"]).is_file()

        # 2b. Exact-frame clip (exact_cut=True) from preserved original
        bad_clip = client.post(f"/api/downloads/{job.id}/clip", json={"clip_start": "00:04", "clip_end": "00:02"})
        assert bad_clip.status_code == 400

        clip_res = client.post(
            f"/api/downloads/{job.id}/clip",
            json={"clip_start": "00:01", "clip_end": "00:03", "exact_cut": True, "source_variant": "original"},
        )
        assert clip_res.status_code == 201, clip_res.text
        clip_id = clip_res.json()["id"]

        for _ in range(100):
            cj = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == clip_id)
            if cj["status"] in {"ready", "failed"}:
                break
            time.sleep(0.15)
        assert cj["status"] == "ready", cj
        clip_file = qm.job_dir(clip_id) / cj["filename"]
        assert clip_file.is_file()
        probe = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(clip_file)],
                text=True,
            )
        )
        dur = float(probe["format"]["duration"])
        assert 1.5 <= dur <= 2.6, f"Unexpected clip duration: {dur}"
        assert any(s["codec_name"] == "hevc" for s in probe["streams"])
        assert any(s["codec_name"] == "opus" for s in probe["streams"])

        # 3. Dismissing original job deletes BOTH original and transcoded files cleanly
        del_res = client.delete(f"/api/downloads/{job.id}")
        assert del_res.status_code == 200
        assert not d.exists()
        # Clip remains independent & downloadable!
        assert clip_file.is_file()
        assert client.get(f"/api/downloads/{clip_id}/file").status_code == 200


def test_expanding_existing_clip_redownloads_and_smaller_trims_locally(test_config, monkeypatch):
    import json
    import os
    import shutil
    import socket
    import stat
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return

    # Deterministic offline DNS resolution for fake public URLs in this test
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    # Fake yt-dlp records invocations and produces a file whenever re-download is triggered
    invocations_log = test_config.data_dir / "ytdlp_invocations.jsonl"
    fake_yt = test_config.ytdlp_bin
    fake_yt.parent.mkdir(parents=True, exist_ok=True)
    fake_yt.write_text(
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
if "--version" in sys.argv:
    print("2026.01.01", flush=True)
    sys.exit(0)
if "--list-impersonate-targets" in sys.argv:
    sys.exit(0)
with open({str(invocations_log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
out_arg = sys.argv[sys.argv.index("-o") + 1]
out_dir = Path(out_arg).parent
print('YTDLP_META {{"title":"Demo Podcast","thumbnail":null,"duration":600,"is_live":false}}', flush=True)
(out_dir / "Demo Podcast [abc].mp4").write_bytes(b"REDOWNLOADED_CLIP_DATA" * 64)
""",
        encoding="utf-8",
    )
    os.chmod(fake_yt, stat.S_IRWXU)

    app = create_app(test_config)
    with TestClient(app) as client:
        client.get("/api/queue")
        sid = _sid(client)
        qm = app.state.queue_manager

        # Seed a completed 5s partial clip representing 01:00–01:05 of a 10:00 (600s) video
        clip_src = DownloadJob(
            id="clip-src-1",
            session_id=sid,
            url="https://youtube.com/watch?v=abc",
            site_key="youtube.com",
            mode="video",
            resolution="1080",
            video_container="mp4",
            clip_start=60.0,
            clip_end=65.0,
            status="ready",
            title="Demo Podcast [Clip 01:00–01:05]",
            filename="Demo Podcast [Clip 01m00s-01m05s].mp4",
            original_filename="Demo Podcast [Clip 01m00s-01m05s].mp4",
            duration=5.0,
            source_duration=600.0,
        )
        qm._jobs[clip_src.id] = clip_src
        src_dir = qm.job_dir(clip_src.id)
        src_dir.mkdir(parents=True)
        src_file = src_dir / clip_src.filename
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=5:size=320x240:rate=24",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                "-c:v", "mpeg4", "-g", "24", "-q:v", "3",
                "-c:a", "aac", "-b:a", "128k",
                str(src_file),
            ],
            check=True,
        )
        clip_src.final_size = src_file.stat().st_size
        clip_src.original_size = clip_src.final_size

        # 1. Trimming SMALLER within 01:00–01:05 (01:01–01:04) trims locally via offset (NO yt-dlp!)
        sub_res = client.post(
            f"/api/downloads/{clip_src.id}/clip",
            json={"clip_start": "01:01", "clip_end": "01:04", "exact_cut": False},
        )
        assert sub_res.status_code == 201, sub_res.text
        sub_id = sub_res.json()["id"]
        assert sub_res.json()["status"] == "processing"
        for _ in range(100):
            sj = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == sub_id)
            if sj["status"] in {"ready", "failed"}:
                break
            time.sleep(0.05)
        assert sj["status"] == "ready", sj
        assert not invocations_log.exists(), "Local sub-clip should NOT invoke yt-dlp"
        assert sj["clip_start"] == 61.0 and sj["clip_end"] == 64.0
        assert sj["source_duration"] == 600.0
        assert sj["title"] == "Demo Podcast [Clip 01:01–01:04]"
        assert "[Clip 01m01s-01m04s]" in sj["filename"]
        assert sj["filename"].count("[Clip ") == 1
        probe = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", str(qm.job_dir(sub_id) / sj["filename"])],
                text=True,
            )
        )
        assert 2.0 <= float(probe["format"]["duration"]) <= 4.0

        # 2. Making the clip BIGGER (00:45–02:00) re-downloads via yt-dlp with new --download-sections!
        exp_res = client.post(
            f"/api/downloads/{clip_src.id}/clip",
            json={"clip_start": "00:45", "clip_end": "02:00", "exact_cut": True},
        )
        assert exp_res.status_code == 201, exp_res.text
        exp_id = exp_res.json()["id"]
        for _ in range(100):
            ej = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == exp_id)
            if ej["status"] in {"ready", "failed"}:
                break
            time.sleep(0.05)
        assert ej["status"] == "ready", ej
        assert ej["clip_start"] == 45.0 and ej["clip_end"] == 120.0
        assert ej["exact_cut"] is True
        assert ej["resolution"] == "1080" and ej["video_container"] == "mp4"
        assert ej["source_duration"] == 600.0
        assert ej["title"] == "Demo Podcast"

        invocations = [json.loads(line) for line in invocations_log.read_text(encoding="utf-8").splitlines()]
        assert len(invocations) == 1
        cmd = invocations[0]
        assert "--download-sections" in cmd
        assert cmd[cmd.index("--download-sections") + 1] == "*00:45-02:00"
        assert "--force-keyframes-at-cuts" in cmd

        # 3. Expanding from the local sub-clip (01:01–01:04 -> 01:00–end) ALSO re-downloads via yt-dlp
        exp2_res = client.post(
            f"/api/downloads/{sub_id}/clip",
            json={"clip_start": "01:00", "clip_end": None, "exact_cut": False},
        )
        assert exp2_res.status_code == 201, exp2_res.text
        exp2_id = exp2_res.json()["id"]
        for _ in range(100):
            e2 = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == exp2_id)
            if e2["status"] in {"ready", "failed"}:
                break
            time.sleep(0.05)
        assert e2["status"] == "ready", e2
        invocations = [json.loads(line) for line in invocations_log.read_text(encoding="utf-8").splitlines()]
        assert len(invocations) == 2
        assert invocations[1][invocations[1].index("--download-sections") + 1] == "*01:00-inf"

        # 4. Clip start beyond full video duration (600s) is rejected cleanly with 400
        bad_res = client.post(
            f"/api/downloads/{clip_src.id}/clip",
            json={"clip_start": "11:00", "clip_end": "12:00"},
        )
        assert bad_res.status_code == 400

        # 5. Expanding a clip from a livestream uses parent recording if present, else fails cleanly (no yt-dlp!)
        live_parent = DownloadJob(
            id="live-rec-1",
            session_id=sid,
            url="https://twitch.tv/streamer",
            site_key="twitch.tv",
            mode="video",
            is_live=True,
            status="ready",
            title="Live Broadcast",
            filename="Live Broadcast.mp4",
            original_filename="Live Broadcast.mp4",
            duration=5.0,
            source_duration=5.0,
        )
        qm._jobs[live_parent.id] = live_parent
        lp_dir = qm.job_dir(live_parent.id)
        lp_dir.mkdir(parents=True)
        shutil.copy2(src_file, lp_dir / live_parent.filename)

        # Create first local clip 00:01–00:03 from livestream recording
        lc1 = client.post(f"/api/downloads/{live_parent.id}/clip", json={"clip_start": "00:01", "clip_end": "00:03"})
        assert lc1.status_code == 201, lc1.text
        lc1_id = lc1.json()["id"]
        for _ in range(100):
            j1 = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == lc1_id)
            if j1["status"] in {"ready", "failed"}:
                break
            time.sleep(0.05)
        assert j1["status"] == "ready" and j1["from_live"] is True

        # Expand 00:01–00:03 -> 00:00–00:04 while parent livestream recording is still present -> succeeds locally!
        lc2 = client.post(f"/api/downloads/{lc1_id}/clip", json={"clip_start": "00:00", "clip_end": "00:04"})
        assert lc2.status_code == 201, lc2.text
        lc2_id = lc2.json()["id"]
        for _ in range(100):
            j2 = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == lc2_id)
            if j2["status"] in {"ready", "failed"}:
                break
            time.sleep(0.05)
        assert j2["status"] == "ready", j2
        assert len(invocations_log.read_text(encoding="utf-8").splitlines()) == 2  # still no yt-dlp call for live!

        # Dismiss parent livestream recording -> expanding clip now fails with 400
        assert client.delete(f"/api/downloads/{live_parent.id}").status_code == 200
        lc3 = client.post(f"/api/downloads/{lc1_id}/clip", json={"clip_start": "00:00", "clip_end": "00:04"})
        assert lc3.status_code == 400


def test_livestream_duration_clamping_and_clip_ignored(test_config, monkeypatch):
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )
    app = create_app(test_config)
    with TestClient(app) as client:
        # /api/settings exposes the configured MAX_LIVE_DURATION_SECONDS limit
        settings_res = client.get("/api/settings")
        assert settings_res.status_code == 200
        assert settings_res.json()["max_live_duration_seconds"] == test_config.max_live_duration_seconds

        # Prevent scheduler from launching yt-dlp subprocess during API enqueue test
        qm = app.state.queue_manager
        async def _noop_schedule():
            return None
        qm._schedule_downloads = _noop_schedule  # type: ignore[method-assign]

        # Custom duration exceeding both 24h and MAX_LIVE_DURATION_SECONDS is accepted and clamped cleanly,
        # and clip bounds are ignored on livestream jobs.
        res = client.post(
            "/api/downloads",
            json={
                "url": "https://example.com/live-channel",
                "is_live": True,
                "live_from_start": True,
                "max_duration_seconds": 100000,
                "clip_start": "00:10",
                "clip_end": "01:00",
                "exact_cut": True,
            },
        )
        assert res.status_code == 201, res.text
        job = res.json()["jobs"][0]
        assert job["is_live"] is True
        assert job["max_duration_seconds"] == test_config.max_live_duration_seconds
        assert job["clip_start"] is None
        assert job["clip_end"] is None
        assert job["exact_cut"] is False


def test_sse_shutdown_closes_streams_and_rejects_new(test_config):
    app = create_app(test_config)
    with TestClient(app) as client:
        qm = app.state.queue_manager
        q = qm.subscribe("sess-1")
        # Fill the queue completely to verify shutdown sentinel still gets delivered
        for i in range(256):
            q.put_nowait({"event": "job_updated", "data": {"i": i}})
        assert q.full()

        qm.close_sse_streams()
        assert qm.shutting_down is True
        drained = []
        while not q.empty():
            drained.append(q.get_nowait())
        assert drained[-1] is None

        # Subsequent SSE connections return 503 Retry-After cleanly
        res = client.get("/api/events")
        assert res.status_code == 503
        assert res.headers.get("retry-after") == "2"


def test_uvicorn_sigterm_exits_fast_with_open_sse(tmp_path):
    import os
    import signal
    import socket
    import subprocess
    import sys
    import urllib.request
    from pathlib import Path

    # Pick an ephemeral free localhost port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    env = os.environ.copy()
    env["DATA_DIR"] = str(tmp_path / "data")
    env["DOWNLOADS_DIR"] = str(tmp_path / "downloads")
    env["COOKIES_DIR"] = str(tmp_path / "cookies")
    env["YTDLP_SEED_PATH"] = "/nonexistent"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--timeout-graceful-shutdown",
            "3",
        ],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    sse_resp = None
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1).read()
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("uvicorn did not become healthy in time")

        sse_resp = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events", timeout=5)
        first_line = sse_resp.readline().decode("utf-8", errors="replace")
        assert first_line.startswith("event: snapshot"), first_line

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.5, f"Expected fast SIGTERM shutdown, took {elapsed:.2f}s"

        logs = proc.stdout.read() if proc.stdout else ""
        assert "Application shutdown complete." in logs, logs
        assert "timeout graceful shutdown exceeded" not in logs, logs
    finally:
        if sse_resp:
            sse_resp.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_security_hardening_ssrf_xss_csrf_sessions_and_limits(test_config, monkeypatch):
    import asyncio
    import http.server
    import threading
    from dataclasses import replace

    import app.main as main_mod

    # Local HTTP test server serving SVG, PNG, and a redirect to loopback
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            if self.path == "/evil.svg":
                body = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/ok.png":
                body = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
                self.send_response(200)
                self.send_header("Content-Type", "image/png; charset=binary")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/redir-private":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:5000/api/health")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        app = create_app(test_config)
        with TestClient(app) as client:
            # 1. Unsigned / tampered session cookies are rejected and replaced with a signed cookie (SEC-5)
            forged = "11111111-1111-4111-8111-111111111111"
            r = client.get("/api/queue", headers={"Cookie": f"ytdlp_session={forged}"})
            assert r.status_code == 200
            issued = r.cookies.get("ytdlp_session")
            assert issued and issued != forged and "." in issued
            assert issued.rsplit(".", 1)[0] != forged
            sid = issued.rsplit(".", 1)[0]

            # 2. GET /api/cookies does NOT create empty session directories on disk (SEC-3)
            assert client.get("/api/cookies").status_code == 200
            assert not (test_config.session_cookies_dir / sid).exists()

            # 3. Cross-origin & malformed Origin/Host CSRF blocked with 403 (never 500) (SEC-4, SEC-9)
            for bad_headers in (
                {"Origin": "https://evil.example"},
                {"Sec-Fetch-Site": "cross-site"},
                {"Origin": "http://example.com:99999"},
                {"Origin": "http://[::1"},
                {"Origin": "http://testserver.local", "Host": "attacker@testserver.local"},
                {"Origin": "http://testserver.local", "Host": "bad:99999"},
            ):
                assert (
                    client.post("/api/settings/update-now", headers=bad_headers).status_code == 403
                ), bad_headers

            # 4. SSRF blocked on /api/probe and /api/downloads by default (SEC-2)
            for bad_url in (
                "http://127.0.0.1:8080/video.mp4",
                "http://169.254.169.254/latest/meta-data/",
                "http://192.168.1.10/cam.m3u8",
                "http://[::1]:5000/api/health",
                "http://[::ffff:127.0.0.1]/secret",
                "http://224.0.0.1/stream",
            ):
                assert client.post("/api/probe", json={"url": bad_url}).status_code == 400, bad_url
                assert client.post("/api/downloads", json={"url": bad_url}).status_code == 400, bad_url

            # 5. Thumbnail proxy blocks SVG XSS, blocks redirect to private IP, and sets nosniff + CSP (SEC-1, SEC-2)
            orig_validate = main_mod.validate_url_target

            def _mock_validate(url: str, *, allow_private: bool = False):
                if url.startswith(f"http://cdn.public.test:{port}/"):
                    return ["127.0.0.1"]
                return orig_validate(url, allow_private=allow_private)

            monkeypatch.setattr(main_mod, "validate_url_target", _mock_validate)

            svg_res = client.get("/api/thumbnail", params={"url": f"http://cdn.public.test:{port}/evil.svg"})
            assert svg_res.status_code == 400

            redir_res = client.get("/api/thumbnail", params={"url": f"http://cdn.public.test:{port}/redir-private"})
            assert redir_res.status_code == 400

            png_res = client.get("/api/thumbnail", params={"url": f"http://cdn.public.test:{port}/ok.png"})
            assert png_res.status_code == 200
            assert png_res.headers["content-type"].startswith("image/png")
            assert png_res.headers["x-content-type-options"] == "nosniff"
            assert "sandbox" in png_res.headers["content-security-policy"]

            # 6. Cookie mutations invalidate session ProbeInfoCache (BUG-5)
            app.state.probe_cache.put(
                sid,
                "https://youtube.com/watch?v=age1",
                {"webpage_url": "https://youtube.com/watch?v=age1", "formats": [{"url": "https://cdn/v.mp4"}]},
            )
            assert app.state.probe_cache.get(sid, "https://youtube.com/watch?v=age1") is not None
            up = client.post(
                "/api/cookies/upload",
                files=[("files", ("yt.txt", b".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tok\n", "text/plain"))],
            )
            assert up.status_code == 200
            assert app.state.probe_cache.get(sid, "https://youtube.com/watch?v=age1") is None

            # 7. Concurrent update returns 409 (SEC-4)
            app.state.ytdlp_manager._updating = True
            assert client.post("/api/settings/update-now").status_code == 409
            assert client.patch("/api/settings", json={"ytdlp_channel": "nightly"}).status_code == 409
            app.state.ytdlp_manager._updating = False

            # 8. from_live cancelled clip cannot be retried via yt-dlp (BUG-1), active_transfers protected (BUG-3)
            qm = app.state.queue_manager
            live_clip = DownloadJob(
                id="live-clip-fail",
                session_id=sid,
                url="https://twitch.tv/live",
                site_key="twitch.tv",
                status="cancelled",
                from_live=True,
                clip_start=10.0,
                clip_end=20.0,
            )
            busy_done = DownloadJob(
                id="busy-downloaded",
                session_id=sid,
                url="https://example.com/v",
                site_key="example.com",
                status="downloaded",
                filename="v.mp4",
                active_transfers=1,
            )
            qm._jobs[live_clip.id] = live_clip
            qm._jobs[busy_done.id] = busy_done
            assert client.post(f"/api/downloads/{live_clip.id}/resume").status_code == 409
            clean = client.post("/api/session/cleanup-ephemeral")
            assert clean.status_code == 200
            assert clean.json()["removed"] == 1  # live_clip removed, busy_done preserved!
            assert busy_done.id in qm._jobs

            # 9. Active tmp file protected during CleanupWorker sweep (BUG-4)
            import os

            active_tmp = test_config.tmp_dir / ".cookies-active.txt"
            active_tmp.write_text("active", encoding="utf-8")
            old_ts = time.time() - 100_000
            os.utime(active_tmp, (old_ts, old_ts))
            qm._active_tmp_names.add(active_tmp.name)
            asyncio.run(app.state.cleanup_worker.cleanup_once())
            assert active_tmp.is_file()
            qm._active_tmp_names.discard(active_tmp.name)

        # 10. ALLOW_SETTINGS_UPDATE=false blocks PATCH /api/settings and POST /api/settings/update-now,
        #     and ALLOW_PRIVATE_URLS=true permits private targets
        locked_cfg = replace(test_config, allow_settings_update=False, allow_private_urls=True)
        app2 = create_app(locked_cfg)
        with TestClient(app2) as client2:
            assert client2.get("/api/settings").json()["allow_settings_update"] is False
            assert client2.patch("/api/settings", json={"ytdlp_channel": "nightly"}).status_code == 403
            assert client2.post("/api/settings/update-now").status_code == 403

            async def _noop():
                return None

            app2.state.queue_manager._schedule_downloads = _noop  # type: ignore[method-assign]
            lan_res = client2.post("/api/downloads", json={"url": "http://192.168.1.50:8096/video.mp4"})
            assert lan_res.status_code == 201

            # 11. Malformed playlist entry index and boolean duration handled cleanly without orphan group (BUG-14)
            pl_res = client2.post(
                "/api/downloads",
                json={
                    "url": "http://192.168.1.50/pl",
                    "download_playlist": True,
                    "playlist_title": "Test PL",
                    "playlist_entries": [
                        {"url": "http://192.168.1.50/v1", "index": "bad", "duration": True, "title": "V1"},
                    ],
                },
            )
            assert pl_res.status_code == 201
            assert pl_res.json()["jobs"][0]["playlist_index"] == 1
            assert pl_res.json()["jobs"][0]["duration"] is None
    finally:
        server.shutdown()
        server.server_close()
