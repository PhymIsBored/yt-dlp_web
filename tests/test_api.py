from __future__ import annotations

import asyncio
import http.server
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.config import load_config
from app.models import DownloadJob, PlaylistGroup


def _sid(client: TestClient) -> str:
    raw = client.cookies.get("ytdlp_session")
    assert raw and "." in raw
    return raw.rsplit(".", 1)[0]


@contextmanager
def _session(cfg):
    app = main_mod.create_app(cfg)
    with TestClient(app) as client:
        assert client.get("/api/queue").status_code == 200
        yield app, client, _sid(client), app.state.queue_manager


@pytest.fixture
def api_session(test_config):
    with _session(test_config) as ctx:
        yield ctx


def _seed_job(
    qm, sid: str, job_id: str, *, data: bytes | None = None, file_name: str | None = None, mkdir: bool = True, **kwargs
) -> tuple[DownloadJob, Path]:
    kwargs.setdefault("url", f"https://example.com/{job_id}")
    kwargs.setdefault("site_key", "example.com")
    if data is not None and not file_name:
        kwargs.setdefault("final_size", len(data))
    job = DownloadJob(id=job_id, session_id=sid, **kwargs)
    qm._jobs[job.id] = job
    job_dir = qm.job_dir(job.id)
    if mkdir or data is not None:
        job_dir.mkdir(parents=True, exist_ok=True)
    if data is not None:
        (job_dir / (file_name or job.filename)).write_bytes(data)
    return job, job_dir


def _wait_job(
    client: TestClient, job_id: str, statuses: tuple[str, ...] = ("ready", "failed"), timeout: float = 15.0
) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        job = next(j for j in client.get("/api/queue").json()["jobs"] if j["id"] == job_id)
        if job["status"] in statuses or time.monotonic() >= deadline:
            return job
        time.sleep(0.05)


def _clip(client: TestClient, src_id: str, start: str, end: str | None, **extra):
    return client.post(f"/api/downloads/{src_id}/clip", json={"clip_start": start, "clip_end": end, **extra})


def _post_clip(client: TestClient, src_id: str, start: str, end: str | None, **extra) -> tuple[dict, dict]:
    res = _clip(client, src_id, start, end, **extra)
    assert res.status_code == 201, res.text
    created = res.json()
    done = _wait_job(client, created["id"])
    assert done["status"] == "ready", done
    return created, done


def _upload_cookie(client: TestClient, name: str, data: bytes):
    return client.post("/api/cookies/upload", files=[("files", (name, data, "text/plain"))])


def _stub_public_dns(monkeypatch) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )


def test_session_isolation_and_safe_download_deletion(api_session):
    app, client_a, sid_a, qm = api_session
    client_b = TestClient(app)
    assert client_b.get("/api/queue").status_code == 200
    sid_b = _sid(client_b)
    assert sid_a and sid_b and sid_a != sid_b

    payload = b"0123456789abcdef" * 64
    job, job_dir = _seed_job(
        qm, sid_a, "job-ready-1", url="https://example.com/v1", status="ready",
        title="Test Video", filename="Test Video.mp4", final_size=1024, data=payload,
    )
    file_url, file_path = f"/api/downloads/{job.id}/file", job_dir / job.filename

    assert client_b.get("/api/queue").json()["jobs"] == []
    assert client_b.get(file_url).status_code == 404
    assert client_b.post(f"/api/downloads/{job.id}/cancel").status_code == 404
    assert client_b.delete(f"/api/downloads/{job.id}").status_code == 404

    head_res = client_a.head(file_url)
    assert head_res.status_code == 200 and head_res.headers["content-length"] == str(len(payload))
    assert file_path.is_file() and job.status == "ready"

    range_res = client_a.get(file_url, headers={"Range": "bytes=0-15"})
    assert range_res.status_code == 206 and range_res.content == payload[:16]
    assert file_path.is_file() and job.status == "ready"

    full_res = client_a.get(file_url)
    assert full_res.status_code == 200 and full_res.content == payload
    assert file_path.is_file() and job.status == "downloaded"

    again_res = client_a.get(file_url)
    assert again_res.status_code == 200 and again_res.content == payload and job.status == "downloaded"

    clean_res = client_a.post("/api/session/cleanup-ephemeral")
    assert clean_res.status_code == 200 and clean_res.json()["removed"] == 1
    assert not job_dir.exists()
    assert client_a.get("/api/queue").json()["jobs"] == []


def test_cancelled_resumable_and_reload_cleanup(api_session):
    _, client, sid, qm = api_session
    _, c_dir = _seed_job(
        qm, sid, "job-cancelled-1", status="cancelled", resumable=True,
        file_name="video.mp4.part", data=b"partial-bytes",
    )
    _, r_dir = _seed_job(qm, sid, "job-ready-keep", status="ready", filename="keep.mp4", data=b"0123456789")
    res = client.post("/api/session/cleanup-ephemeral")
    assert res.status_code == 200 and res.json()["removed"] == 1
    assert not c_dir.exists() and r_dir.exists()
    assert [j["id"] for j in client.get("/api/queue").json()["jobs"]] == ["job-ready-keep"]


def test_playlist_zip_download_and_deletion(api_session):
    _, client, sid, qm = api_session
    gid = "pl-group-1"
    qm._playlist_groups[gid] = PlaylistGroup(id=gid, session_id=sid, title="My Mix", url="https://example.com/pl")
    for idx in (1, 2):
        _seed_job(
            qm, sid, f"pl-item-{idx}", url=f"https://example.com/v{idx}", mode="audio", audio_format="opus",
            playlist_group_id=gid, playlist_title="My Mix", playlist_index=idx, status="ready",
            filename=f"Track {idx}.opus", final_size=12, data=f"audio-data-{idx}".encode("utf-8"),
        )

    zip_res = client.get(f"/api/playlists/{gid}/zip")
    assert zip_res.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
        assert zf.testzip() is None
        assert zf.read("Track 1.opus") == b"audio-data-1" and zf.read("Track 2.opus") == b"audio-data-2"

    for jid in ("pl-item-1", "pl-item-2"):
        assert qm._jobs[jid].status == "downloaded" and qm.job_dir(jid).exists()

    assert client.get(f"/api/playlists/{gid}/zip").status_code == 200
    assert client.delete(f"/api/playlists/{gid}").status_code == 200
    assert not qm.job_dir("pl-item-1").exists() and not qm.job_dir("pl-item-2").exists()


def test_cleanup_worker_expires_stale_and_orphans(test_config, api_session):
    app, _, sid, qm = api_session
    stale = time.time() - 5000
    _seed_job(qm, sid, "expired-1", status="ready", filename="old.mp4", updated_at=stale)
    _seed_job(qm, sid, "serving-1", status="ready", filename="serving.mp4", updated_at=stale, active_transfers=1)

    orphan_dir = test_config.downloads_dir / "untracked-orphan"
    orphan_dir.mkdir(parents=True)
    old_ts = time.time() - 300
    os.utime(orphan_dir, (old_ts, old_ts))

    stats = asyncio.run(app.state.cleanup_worker.cleanup_once())
    assert stats["expired_jobs"] == 1 and stats["orphan_dirs"] == 1
    assert "expired-1" not in qm._jobs and not qm.job_dir("expired-1").exists() and not orphan_dir.exists()
    assert "serving-1" in qm._jobs and qm.job_dir("serving-1").exists()


def test_thumbnail_ssrf_blocked(api_session):
    _, client, _, _ = api_session
    for bad_url in (
        "http://127.0.0.1:5000/api/health", "http://169.254.169.254/latest/meta-data/", "file:///etc/passwd",
    ):
        assert client.get("/api/thumbnail", params={"url": bad_url}).status_code == 400


def test_cookies_api_endpoints(test_config, api_session):
    _, client, _, _ = api_session
    (test_config.cookies_dir / "shared_yt.txt").write_text(
        "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1999999999\tA\t1\n", encoding="utf-8"
    )
    res = client.get("/api/cookies")
    assert res.status_code == 200
    shared = res.json()["shared"]
    assert len(shared) == 1 and shared[0]["filename"] == "shared_yt.txt" and shared[0]["readonly"] is True

    up = _upload_cookie(client, "insta.txt", b".instagram.com\tTRUE\t/\tTRUE\t1999999999\tsid\txyz\n")
    assert up.status_code == 200 and len(up.json()["cookies"]["private"]) == 1

    tog = client.patch("/api/cookies/shared:shared_yt.txt", json={"enabled": False})
    assert tog.status_code == 200 and tog.json()["shared"][0]["enabled"] is False

    dele = client.delete("/api/cookies/insta.txt")
    assert dele.status_code == 200 and dele.json()["private"] == []


def test_post_transcode_cancel_restores_original_ready(api_session):
    _, client, sid, qm = api_session
    qm._active_transcodes["blocker"] = None  # type: ignore[assignment]
    job, job_dir = _seed_job(qm, sid, "job-ready-xc", mode="video", status="ready", filename="big.mp4", data=b"X" * 500)
    res = client.post(f"/api/downloads/{job.id}/transcode", json={"preset": "compact"})
    assert res.status_code == 200 and res.json()["status"] == "transcoding"

    c_res = client.post(f"/api/downloads/{job.id}/cancel")
    assert c_res.status_code == 200 and c_res.json()["status"] == "ready"
    assert (job_dir / "big.mp4").is_file()
    qm._active_transcodes.pop("blocker", None)


@pytest.mark.asyncio
async def test_live_ts_finalize_remux(test_config, make_video):
    qm = main_mod.create_app(test_config).state.queue_manager
    job, job_dir = _seed_job(
        qm, "00000000-0000-0000-0000-000000000001", "live-remux-1",
        url="https://example.com/live", mode="video", video_container="mp4", is_live=True,
    )
    raw_ts = make_video(
        job_dir / "Stream Title [live1].ts.part",
        duration=1, rate=15, vcodec="mpeg2video", audio_args=("-c:a", "mp2"), extra=("-f", "mpegts"),
    )
    final_path = await qm._finalize_live_raw_file(job, raw_ts, job_dir)
    assert final_path.is_file() and final_path.stat().st_size > 0 and final_path.suffix in {".mp4", ".mkv"}


def test_downloads_dir_independent_from_data_dir(tmp_path: Path, monkeypatch):
    data_p, nas_dl_p = tmp_path / "local_data", tmp_path / "nas_downloads"
    monkeypatch.setenv("DATA_DIR", str(data_p))
    monkeypatch.setenv("DOWNLOADS_DIR", str(nas_dl_p))
    cfg = load_config()
    assert cfg.data_dir == data_p.resolve() and cfg.downloads_dir == nas_dl_p.resolve()
    assert cfg.downloads_dir.is_dir() and not (cfg.data_dir / "downloads").exists()


def test_retranscode_preserves_original_and_local_clip(api_session, make_video, ffprobe_json):
    _, client, sid, qm = api_session
    job, job_dir = _seed_job(
        qm, sid, "job-full-src", mode="video", status="downloaded", title="Demo Full Video",
        filename="Demo Full Video.mp4", original_filename="Demo Full Video.mp4", duration=5.0,
    )
    src_path = make_video(
        job_dir / job.filename, size="1280x720", extra=("-g", "24", "-q:v", "3", "-movflags", "+faststart")
    )
    orig_bytes = src_path.read_bytes()
    job.final_size = job.original_size = len(orig_bytes)

    assert client.post(f"/api/downloads/{job.id}/transcode", json={"preset": "compact"}).status_code == 200
    cur = _wait_job(client, job.id, statuses=("ready",))
    assert cur["status"] == "ready" and cur["transcoded_preset"] == "compact" and cur["has_original"] is True
    assert src_path.is_file()

    orig_dl = client.get(f"/api/downloads/{job.id}/file", params={"variant": "original"})
    assert orig_dl.status_code == 200 and orig_dl.content == orig_bytes

    fast_created, fcj = _post_clip(client, job.id, "00:01", "00:04", exact_cut=False)
    assert (qm.job_dir(fast_created["id"]) / fcj["filename"]).is_file()

    assert _clip(client, job.id, "00:04", "00:02").status_code == 400
    clip_created, cj = _post_clip(client, job.id, "00:01", "00:03", exact_cut=True, source_variant="original")
    clip_file = qm.job_dir(clip_created["id"]) / cj["filename"]
    assert clip_file.is_file()
    probe = ffprobe_json(clip_file)
    dur = float(probe["format"]["duration"])
    assert 1.5 <= dur <= 2.6, f"Unexpected clip duration: {dur}"
    assert {"hevc", "opus"} <= {s["codec_name"] for s in probe["streams"]}

    assert client.delete(f"/api/downloads/{job.id}").status_code == 200
    assert not job_dir.exists() and clip_file.is_file()
    assert client.get(f"/api/downloads/{clip_created['id']}/file").status_code == 200


def test_expanding_existing_clip_redownloads_and_smaller_trims_locally(
    test_config, monkeypatch, make_video, ffprobe_json, write_script
):
    _stub_public_dns(monkeypatch)
    invocations_log = test_config.data_dir / "ytdlp_invocations.jsonl"
    write_script(
        test_config.ytdlp_bin,
        f"""
        import json, sys
        from pathlib import Path
        if "--version" in sys.argv:
            print("2026.01.01", flush=True)
            sys.exit(0)
        if "--list-impersonate-targets" in sys.argv:
            sys.exit(0)
        with open({str(invocations_log)!r}, "a", encoding="utf-8") as f:
            f.write(json.dumps(sys.argv[1:]) + "\\n")
        out_dir = Path(sys.argv[sys.argv.index("-o") + 1]).parent
        print('YTDLP_META {{"title":"Demo Podcast","thumbnail":null,"duration":600,"is_live":false}}', flush=True)
        (out_dir / "Demo Podcast [abc].mp4").write_bytes(b"REDOWNLOADED_CLIP_DATA" * 64)
        """,
    )

    def _invocations() -> list[list[str]]:
        return [json.loads(line) for line in invocations_log.read_text(encoding="utf-8").splitlines()]

    with _session(test_config) as (_, client, sid, qm):
        clip_src, src_dir = _seed_job(
            qm, sid, "clip-src-1", url="https://youtube.com/watch?v=abc", site_key="youtube.com",
            mode="video", resolution="1080", video_container="mp4", clip_start=60.0, clip_end=65.0,
            status="ready", title="Demo Podcast [Clip 01:00–01:05]",
            filename="Demo Podcast [Clip 01m00s-01m05s].mp4",
            original_filename="Demo Podcast [Clip 01m00s-01m05s].mp4", duration=5.0, source_duration=600.0,
        )
        src_file = make_video(src_dir / clip_src.filename, extra=("-g", "24", "-q:v", "3"))
        clip_src.final_size = clip_src.original_size = src_file.stat().st_size

        sub_created, sj = _post_clip(client, clip_src.id, "01:01", "01:04", exact_cut=False)
        assert sub_created["status"] == "processing"
        assert not invocations_log.exists(), "Local sub-clip should NOT invoke yt-dlp"
        assert sj["clip_start"] == 61.0 and sj["clip_end"] == 64.0 and sj["source_duration"] == 600.0
        assert sj["title"] == "Demo Podcast [Clip 01:01–01:04]"
        assert "[Clip 01m01s-01m04s]" in sj["filename"] and sj["filename"].count("[Clip ") == 1
        assert 2.0 <= float(ffprobe_json(qm.job_dir(sub_created["id"]) / sj["filename"])["format"]["duration"]) <= 4.0

        _, ej = _post_clip(client, clip_src.id, "00:45", "02:00", exact_cut=True)
        assert ej["clip_start"] == 45.0 and ej["clip_end"] == 120.0 and ej["exact_cut"] is True
        assert ej["resolution"] == "1080" and ej["video_container"] == "mp4"
        assert ej["source_duration"] == 600.0 and ej["title"] == "Demo Podcast"

        inv = _invocations()
        assert len(inv) == 1 and "--force-keyframes-at-cuts" in inv[0]
        assert "--download-sections" in inv[0] and inv[0][inv[0].index("--download-sections") + 1] == "*00:45-02:00"

        _post_clip(client, sub_created["id"], "01:00", None, exact_cut=False)
        inv = _invocations()
        assert len(inv) == 2 and inv[1][inv[1].index("--download-sections") + 1] == "*01:00-inf"

        assert _clip(client, clip_src.id, "11:00", "12:00").status_code == 400

        live_parent, lp_dir = _seed_job(
            qm, sid, "live-rec-1", url="https://twitch.tv/streamer", site_key="twitch.tv", mode="video",
            is_live=True, status="ready", title="Live Broadcast", filename="Live Broadcast.mp4",
            original_filename="Live Broadcast.mp4", duration=5.0, source_duration=5.0,
        )
        shutil.copy2(src_file, lp_dir / live_parent.filename)

        lc1_created, j1 = _post_clip(client, live_parent.id, "00:01", "00:03")
        assert j1["from_live"] is True

        _post_clip(client, lc1_created["id"], "00:00", "00:04")
        assert len(_invocations()) == 2

        assert client.delete(f"/api/downloads/{live_parent.id}").status_code == 200
        assert _clip(client, lc1_created["id"], "00:00", "00:04").status_code == 400


def test_livestream_duration_clamping_and_clip_ignored(test_config, api_session, monkeypatch):
    _stub_public_dns(monkeypatch)
    _, client, _, qm = api_session
    settings_res = client.get("/api/settings")
    assert settings_res.status_code == 200
    assert settings_res.json()["max_live_duration_seconds"] == test_config.max_live_duration_seconds

    monkeypatch.setattr(qm, "_schedule_downloads", AsyncMock())
    res = client.post("/api/downloads", json={
        "url": "https://example.com/live-channel", "is_live": True, "live_from_start": True,
        "max_duration_seconds": 100000, "clip_start": "00:10", "clip_end": "01:00", "exact_cut": True,
    })
    assert res.status_code == 201, res.text
    job = res.json()["jobs"][0]
    assert job["is_live"] is True and job["max_duration_seconds"] == test_config.max_live_duration_seconds
    assert job["clip_start"] is None and job["clip_end"] is None and job["exact_cut"] is False


def test_sse_shutdown_closes_streams_and_rejects_new(api_session):
    _, client, _, qm = api_session
    q = qm.subscribe("sess-1")
    for i in range(256):
        q.put_nowait({"event": "job_updated", "data": {"i": i}})
    assert q.full()

    qm.close_sse_streams()
    assert qm.shutting_down is True
    assert [q.get_nowait() for _ in range(q.qsize())][-1] is None

    res = client.get("/api/events")
    assert res.status_code == 503 and res.headers.get("retry-after") == "2"


def test_uvicorn_sigterm_exits_fast_with_open_sse(tmp_path: Path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    env = {
        **os.environ, "DATA_DIR": str(tmp_path / "data"), "DOWNLOADS_DIR": str(tmp_path / "downloads"),
        "COOKIES_DIR": str(tmp_path / "cookies"), "YTDLP_SEED_PATH": "/nonexistent",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(port), "--timeout-graceful-shutdown", "3"],
        cwd=str(Path(__file__).resolve().parents[1]), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    sse_resp, base = None, f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(f"{base}/api/health", timeout=1).read()
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("uvicorn did not become healthy in time")

        sse_resp = urllib.request.urlopen(f"{base}/api/events", timeout=5)
        first_line = sse_resp.readline().decode("utf-8", errors="replace")
        assert first_line.startswith("event: snapshot"), first_line

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=3.0)
        assert (elapsed := time.monotonic() - t0) < 2.5, f"Expected fast SIGTERM shutdown, took {elapsed:.2f}s"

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
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    routes = {
        "/evil.svg": (200, {"Content-Type": "image/svg+xml"}, svg),
        "/ok.png": (200, {"Content-Type": "image/png; charset=binary"}, b"\x89PNG\r\n\x1a\n" + b"\x00" * 32),
        "/redir-private": (302, {"Location": "http://127.0.0.1:5000/api/health"}, b""),
    }

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def do_GET(self):
            status, hdrs, body = routes.get(self.path, (404, {}, b""))
            self.send_response(status)
            for k, v in ({**hdrs, "Content-Length": str(len(body))} if body else hdrs).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    base = f"http://cdn.public.test:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        app = main_mod.create_app(test_config)
        with TestClient(app) as client:
            forged = "11111111-1111-4111-8111-111111111111"
            r = client.get("/api/queue", headers={"Cookie": f"ytdlp_session={forged}"})
            issued = r.cookies.get("ytdlp_session")
            assert r.status_code == 200 and issued and issued != forged and "." in issued
            sid = issued.rsplit(".", 1)[0]
            assert sid != forged

            assert client.get("/api/cookies").status_code == 200
            assert not (test_config.session_cookies_dir / sid).exists()

            for bad_headers in (
                {"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                {"Origin": "http://example.com:99999"}, {"Origin": "http://[::1"},
                {"Origin": "http://testserver.local", "Host": "attacker@testserver.local"},
                {"Origin": "http://testserver.local", "Host": "bad:99999"},
            ):
                assert client.post("/api/settings/update-now", headers=bad_headers).status_code == 403, bad_headers

            for bad_url in (
                "http://127.0.0.1:8080/video.mp4", "http://169.254.169.254/latest/meta-data/",
                "http://192.168.1.10/cam.m3u8", "http://[::1]:5000/api/health",
                "http://[::ffff:127.0.0.1]/secret", "http://224.0.0.1/stream",
            ):
                assert client.post("/api/probe", json={"url": bad_url}).status_code == 400, bad_url
                assert client.post("/api/downloads", json={"url": bad_url}).status_code == 400, bad_url

            orig_validate = main_mod.validate_url_target

            def _mock_validate(url: str, *, allow_private: bool = False):
                return ["127.0.0.1"] if url.startswith(f"{base}/") else orig_validate(url, allow_private=allow_private)

            monkeypatch.setattr(main_mod, "validate_url_target", _mock_validate)
            assert client.get("/api/thumbnail", params={"url": f"{base}/evil.svg"}).status_code == 400
            assert client.get("/api/thumbnail", params={"url": f"{base}/redir-private"}).status_code == 400
            png_res = client.get("/api/thumbnail", params={"url": f"{base}/ok.png"})
            assert png_res.status_code == 200 and png_res.headers["content-type"].startswith("image/png")
            assert png_res.headers["x-content-type-options"] == "nosniff"
            assert "sandbox" in png_res.headers["content-security-policy"]

            age_url = "https://youtube.com/watch?v=age1"
            app.state.probe_cache.put(sid, age_url, {"webpage_url": age_url, "formats": [{"url": "https://cdn/v.mp4"}]})
            assert app.state.probe_cache.get(sid, age_url) is not None
            yt_cookie = b".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tok\n"
            assert _upload_cookie(client, "yt.txt", yt_cookie).status_code == 200
            assert app.state.probe_cache.get(sid, age_url) is None

            app.state.ytdlp_manager._updating = True
            assert client.post("/api/settings/update-now").status_code == 409
            assert client.patch("/api/settings", json={"ytdlp_channel": "nightly"}).status_code == 409
            app.state.ytdlp_manager._updating = False

            qm = app.state.queue_manager
            live_clip, _ = _seed_job(
                qm, sid, "live-clip-fail", url="https://twitch.tv/live", site_key="twitch.tv",
                status="cancelled", from_live=True, clip_start=10.0, clip_end=20.0, mkdir=False,
            )
            busy_done, _ = _seed_job(
                qm, sid, "busy-downloaded", status="downloaded", filename="v.mp4", active_transfers=1, mkdir=False
            )
            assert client.post(f"/api/downloads/{live_clip.id}/resume").status_code == 409
            clean = client.post("/api/session/cleanup-ephemeral")
            assert clean.status_code == 200 and clean.json()["removed"] == 1
            assert busy_done.id in qm._jobs

            active_tmp = test_config.tmp_dir / ".cookies-active.txt"
            active_tmp.write_text("active", encoding="utf-8")
            old_ts = time.time() - 100_000
            os.utime(active_tmp, (old_ts, old_ts))
            qm._active_tmp_names.add(active_tmp.name)
            asyncio.run(app.state.cleanup_worker.cleanup_once())
            assert active_tmp.is_file()
            qm._active_tmp_names.discard(active_tmp.name)

        locked_cfg = replace(test_config, allow_settings_update=False, allow_private_urls=True)
        with _session(locked_cfg) as (_, client2, _, qm2):
            assert client2.get("/api/settings").json()["allow_settings_update"] is False
            assert client2.patch("/api/settings", json={"ytdlp_channel": "nightly"}).status_code == 403
            assert client2.post("/api/settings/update-now").status_code == 403

            monkeypatch.setattr(qm2, "_schedule_downloads", AsyncMock())
            lan = "http://192.168.1.50"
            assert client2.post("/api/downloads", json={"url": f"{lan}:8096/video.mp4"}).status_code == 201

            pl_res = client2.post("/api/downloads", json={
                "url": f"{lan}/pl", "download_playlist": True, "playlist_title": "Test PL",
                "playlist_entries": [{"url": f"{lan}/v1", "index": "bad", "duration": True, "title": "V1"}],
            })
            assert pl_res.status_code == 201
            pl_job = pl_res.json()["jobs"][0]
            assert pl_job["playlist_index"] == 1 and pl_job["duration"] is None
    finally:
        server.shutdown()
        server.server_close()
