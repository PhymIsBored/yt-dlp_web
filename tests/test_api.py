import asyncio
import base64
import http.server
import io
import ipaddress
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import app.egress_proxy as egress_mod
import app.main as main_mod
from app.config import (
    is_public_ip,
    is_public_suffix,
    load_config,
    sanitize_error_text,
    validate_url_target_async as real_validate_async,
)
from app.egress_proxy import ValidatingEgressProxy
from app.main import create_app
from app.models import DownloadJob, PlaylistGroup


def _sid(client):
    raw = client.cookies.get("ytdlp_session")
    assert raw and "." in raw
    return raw.rsplit(".", 1)[0]


class _Api:
    def __init__(self, app, client, seed_fn):
        self.app, self.client, self.qm = app, client, app.state.queue_manager
        self.sid, self._seed = _sid(client), seed_fn

    def __getattr__(self, name):
        return getattr(self.client, name)

    def req(self, method, path, status=200, **kw):
        res = getattr(self.client, method)(path, **kw)
        assert res.status_code == status, res.text
        return res

    def seed(self, jid, **kw):
        return self._seed(self.qm, self.sid, jid, **kw)

    def seed_video(self, jid, make_video, *, vkw=None, **kw):
        job, job_dir = self.seed(jid, mode="video", keep_orig=True, **kw)
        src = make_video(job_dir / job.filename, **(vkw or {}))
        job.final_size = job.original_size = src.stat().st_size
        return job, job_dir, src

    def jobs(self):
        return self.req("get", "/api/queue").json()["jobs"]

    def wait(self, jid, statuses=("ready", "failed"), timeout=15.0):
        deadline = time.monotonic() + timeout
        while (job := next(j for j in self.jobs() if j["id"] == jid))["status"] not in statuses:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        return job

    def clip(self, src_id, start, end, **extra):
        return self.post(f"/api/downloads/{src_id}/clip", json={"clip_start": start, "clip_end": end, **extra})

    def post_clip(self, src_id, start, end, **extra):
        res = self.clip(src_id, start, end, **extra)
        assert res.status_code == 201, res.text
        assert (done := self.wait((created := res.json())["id"]))["status"] == "ready", done
        return created, done

    def upload_cookie(self, name, data):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        return self.req("post", "/api/cookies/upload", files=[("files", (name, raw, "text/plain"))])


@contextmanager
def _session(cfg, seed_fn):
    with TestClient(app := create_app(cfg)) as client:
        assert client.get("/api/queue").status_code == 200
        yield _Api(app, client, seed_fn)


@pytest.fixture
def api(test_config, seed_job):
    with _session(test_config, seed_job) as ctx:
        yield ctx


def _stub_public_dns(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )


@contextmanager
def _http_server(routes):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_GET(self):
            status, hdrs, body = routes.get(self.path, (404, {}, b""))
            self.send_response(status)
            for k, v in ({**hdrs, "Content-Length": str(len(body))} if body else hdrs).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            yield f"http://cdn.public.test:{port}", port
        finally:
            srv.shutdown()


def test_session_isolation_and_safe_download_deletion(api):
    client_b = TestClient(api.app)
    assert client_b.get("/api/queue").status_code == 200 and api.sid != _sid(client_b)
    payload = b"0123456789abcdef" * 64
    job, job_dir = api.seed(
        "job-ready-1", url="https://example.com/v1", status="ready",
        title="Test Video", filename="Test Video.mp4", data=payload,
    )
    f_url, f_path = f"/api/downloads/{job.id}/file", job_dir / job.filename
    assert client_b.get("/api/queue").json()["jobs"] == []
    for method, path in (("get", f_url), ("post", f"/api/downloads/{job.id}/cancel"),
                         ("delete", f"/api/downloads/{job.id}")):
        assert getattr(client_b, method)(path).status_code == 404
    assert api.req("head", f_url).headers["content-length"] == str(len(payload))
    assert f_path.is_file() and job.status == "ready"
    for hdrs, code, body, st in (
        ({"Range": "bytes=0-15"}, 206, payload[:16], "ready"),
        ({}, 200, payload, "downloaded"),
        ({}, 200, payload, "downloaded"),
    ):
        assert api.req("get", f_url, code, headers=hdrs).content == body and f_path.is_file() and job.status == st
    assert api.req("post", "/api/session/cleanup-ephemeral").json()["removed"] == 1
    assert not job_dir.exists() and api.jobs() == []


def test_cancelled_resumable_and_reload_cleanup(api):
    _, c_dir = api.seed("job-cancelled-1", status="cancelled", resumable=True,
                        file_name="video.mp4.part", data=b"partial-bytes")
    _, r_dir = api.seed("job-ready-keep", status="ready", filename="keep.mp4", data=b"0123456789")
    assert api.req("post", "/api/session/cleanup-ephemeral").json()["removed"] == 1
    assert not c_dir.exists() and r_dir.exists() and [j["id"] for j in api.jobs()] == ["job-ready-keep"]


def test_playlist_zip_download_and_deletion(api):
    gid = "pl-group-1"
    api.qm._playlist_groups[gid] = PlaylistGroup(
        id=gid, session_id=api.sid, title="My Mix", url="https://example.com/pl",
    )
    for idx in (1, 2):
        api.seed(
            f"pl-item-{idx}", url=f"https://example.com/v{idx}", mode="audio", audio_format="opus",
            playlist_group_id=gid, playlist_title="My Mix", playlist_index=idx, status="ready",
            filename=f"Track {idx}.opus", data=f"audio-data-{idx}".encode("utf-8"),
        )
    zip_res = api.req("get", f"/api/playlists/{gid}/zip")
    with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
        assert zf.testzip() is None
        assert [zf.read(f"Track {i}.opus") for i in (1, 2)] == [b"audio-data-1", b"audio-data-2"]
    assert all(api.qm._jobs[f"pl-item-{i}"].status == "downloaded" and api.qm.job_dir(f"pl-item-{i}").exists()
               for i in (1, 2))
    api.req("get", f"/api/playlists/{gid}/zip")
    api.req("delete", f"/api/playlists/{gid}")
    assert all(not api.qm.job_dir(f"pl-item-{i}").exists() for i in (1, 2))


def test_cleanup_worker_expires_stale_and_orphans(test_config, api, age_path):
    stale = time.time() - 5000
    api.seed("expired-1", status="ready", filename="old.mp4", updated_at=stale)
    api.seed("serving-1", status="ready", filename="serving.mp4", updated_at=stale, active_transfers=1)
    (orphan := test_config.downloads_dir / "untracked-orphan").mkdir(parents=True)
    age_path(orphan, 300)
    stats = asyncio.run(api.app.state.cleanup_worker.cleanup_once())
    assert (stats["expired_jobs"], stats["orphan_dirs"]) == (1, 1)
    assert "expired-1" not in api.qm._jobs and not api.qm.job_dir("expired-1").exists() and not orphan.exists()
    assert "serving-1" in api.qm._jobs and api.qm.job_dir("serving-1").exists()


def test_thumbnail_ssrf_blocked(test_config):
    app = create_app(test_config)
    with TestClient(app) as client:
        # 1. Unsigned / unauthenticated thumbnail requests are rejected with 403 (prevents open proxy)
        assert client.get("/api/thumbnail", params={"url": "http://127.0.0.1:5000/api/health"}).status_code == 403
        assert client.get("/api/thumbnail", params={"url": "https://example.com/pic.png"}).status_code == 403

        # Obtain a valid session and sign test URLs to verify SSRF/port defenses even with valid signatures
        client.get("/api/queue")
        sid = _sid(client)
        signer = app.state.thumbnail_signer

        for bad_url in (
            "http://127.0.0.1:5000/api/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://[64:ff9b::127.0.0.1]/secret",
            "http://[64:ff9b:1::1]/secret",
            "http://93.184.216.34:8080/img.png",  # disallowed non-80/443 port
            "http://93.184.216.34:0/img.png",
            "file:///etc/passwd",
        ):
            signed_path = signer.sign_url(sid, bad_url)
            res = client.get(signed_path)
            assert res.status_code == 400, (bad_url, res.status_code, res.text)
            # Generic error only — never leak socket/port-scan oracle details
            assert res.json()["detail"] == "Unable to fetch thumbnail."

        # Cross-session replay of another session's signature is rejected with 403
        client_other = TestClient(app)
        client_other.get("/api/queue")
        res_replay = client_other.get(signer.sign_url(sid, "https://example.com/pic.png"))
        assert res_replay.status_code == 403


def test_cookies_api_endpoints(test_config, api, cookie_txt):
    (test_config.cookies_dir / "shared_yt.txt").write_text(cookie_txt((".youtube.com", "A", "1")), encoding="utf-8")
    shared = api.req("get", "/api/cookies").json()["shared"]
    assert len(shared) == 1 and shared[0]["filename"] == "shared_yt.txt" and shared[0]["readonly"] is True
    up = api.upload_cookie("insta.txt", cookie_txt((".instagram.com", "sid", "xyz"), hdr=""))
    assert len(up.json()["cookies"]["private"]) == 1
    patch = api.req("patch", "/api/cookies/shared:shared_yt.txt", json={"enabled": False})
    assert patch.json()["shared"][0]["enabled"] is False
    assert api.req("delete", "/api/cookies/insta.txt").json()["private"] == []


def test_post_transcode_cancel_restores_original_ready(api):
    api.qm._active_transcodes["blocker"] = None  # type: ignore[assignment]
    job, job_dir = api.seed("job-ready-xc", mode="video", status="ready", filename="big.mp4", data=b"X" * 500)
    tr = api.req("post", f"/api/downloads/{job.id}/transcode", json={"preset": "compact"})
    assert tr.json()["status"] == "transcoding"
    assert api.req("post", f"/api/downloads/{job.id}/cancel").json()["status"] == "ready"
    assert (job_dir / "big.mp4").is_file()
    api.qm._active_transcodes.pop("blocker", None)


@pytest.mark.asyncio
async def test_live_ts_finalize_remux(test_config, make_video, seed_job):
    qm = create_app(test_config).state.queue_manager
    job, job_dir = seed_job(
        qm, "00000000-0000-0000-0000-000000000001", "live-remux-1",
        url="https://example.com/live", mode="video", video_container="mp4", is_live=True,
    )
    raw_ts = make_video(job_dir / "Stream Title [live1].ts.part", duration=1, rate=15,
                        vcodec="mpeg2video", audio_args=("-c:a", "mp2"), extra=("-f", "mpegts"))
    final = await qm._finalize_live_raw_file(job, raw_ts, job_dir)
    assert final.is_file() and final.stat().st_size > 0 and final.suffix in {".mp4", ".mkv"}


def test_downloads_dir_independent_from_data_dir(tmp_path, monkeypatch):
    data_p, nas_dl_p = tmp_path / "local_data", tmp_path / "nas_downloads"
    monkeypatch.setenv("DATA_DIR", str(data_p))
    monkeypatch.setenv("DOWNLOADS_DIR", str(nas_dl_p))
    cfg = load_config()
    assert cfg.data_dir == data_p.resolve() and cfg.downloads_dir == nas_dl_p.resolve()
    assert cfg.downloads_dir.is_dir() and not (cfg.data_dir / "downloads").exists()


def test_retranscode_preserves_original_and_local_clip(api, make_video, ffprobe_json):
    vkw = dict(size="1280x720", extra=("-g", "24", "-q:v", "3", "-movflags", "+faststart"))
    job, job_dir, src = api.seed_video(
        "job-full-src", make_video, vkw=vkw, status="downloaded",
        title="Demo Full Video", filename="Demo Full Video.mp4", duration=5.0,
    )
    orig_bytes = src.read_bytes()
    api.req("post", f"/api/downloads/{job.id}/transcode", json={"preset": "compact"})
    cur = api.wait(job.id, ("ready",))
    assert (cur["status"], cur["transcoded_preset"], cur["has_original"]) == ("ready", "compact", True)
    assert src.is_file()
    assert api.req("get", f"/api/downloads/{job.id}/file", params={"variant": "original"}).content == orig_bytes
    fc, fcj = api.post_clip(job.id, "00:01", "00:04", exact_cut=False)
    assert (api.qm.job_dir(fc["id"]) / fcj["filename"]).is_file()
    assert api.clip(job.id, "00:04", "00:02").status_code == 400
    cc, cj = api.post_clip(job.id, "00:01", "00:03", exact_cut=True, source_variant="original")
    clip_file = api.qm.job_dir(cc["id"]) / cj["filename"]
    assert clip_file.is_file()
    probe = ffprobe_json(clip_file)
    assert 1.5 <= float(probe["format"]["duration"]) <= 2.6
    assert {"hevc", "opus"} <= {s["codec_name"] for s in probe["streams"]}
    api.req("delete", f"/api/downloads/{job.id}")
    assert not job_dir.exists() and clip_file.is_file()
    api.req("get", f"/api/downloads/{cc['id']}/file")


def test_expanding_existing_clip_redownloads_and_smaller_trims_locally(
    test_config, seed_job, monkeypatch, make_video, ffprobe_json, write_script
):
    _stub_public_dns(monkeypatch)
    log = test_config.data_dir / "ytdlp_invocations.jsonl"
    write_script(test_config.ytdlp_bin, f"""
        import json, sys
        from pathlib import Path
        if "--version" in sys.argv or "--list-impersonate-targets" in sys.argv:
            print("2026.01.01" if "--version" in sys.argv else "", flush=True)
            sys.exit(0)
        with open({str(log)!r}, "a", encoding="utf-8") as f:
            f.write(json.dumps(sys.argv[1:]) + "\\n")
        print('YTDLP_META {{"title":"Demo Podcast","thumbnail":null,"duration":600,"is_live":false}}', flush=True)
        (Path(sys.argv[sys.argv.index("-o") + 1]).parent / "Demo Podcast [abc].mp4").write_bytes(b"CLIP" * 64)
    """)
    def inv():
        return [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines()]
    with _session(test_config, seed_job) as api:
        src, _, src_file = api.seed_video(
            "clip-src-1", make_video, vkw=dict(extra=("-g", "24", "-q:v", "3")),
            url="https://youtube.com/watch?v=abc", resolution="1080", video_container="mp4",
            clip_start=60.0, clip_end=65.0, status="ready", title="Demo Podcast [Clip 01:00–01:05]",
            filename="Demo Podcast [Clip 01m00s-01m05s].mp4", duration=5.0, source_duration=600.0,
        )
        sub_c, sj = api.post_clip(src.id, "01:01", "01:04", exact_cut=False)
        assert sub_c["status"] == "processing" and not log.exists()
        assert (sj["clip_start"], sj["clip_end"], sj["source_duration"]) == (61.0, 64.0, 600.0)
        assert sj["title"] == "Demo Podcast [Clip 01:01–01:04]"
        assert "[Clip 01m01s-01m04s]" in sj["filename"] and sj["filename"].count("[Clip ") == 1
        assert 2.0 <= float(ffprobe_json(api.qm.job_dir(sub_c["id"]) / sj["filename"])["format"]["duration"]) <= 4.0
        _, ej = api.post_clip(src.id, "00:45", "02:00", exact_cut=True)
        assert (ej["clip_start"], ej["clip_end"], ej["exact_cut"], ej["resolution"], ej["video_container"],
                ej["source_duration"], ej["title"]) == (45.0, 120.0, True, "1080", "mp4", 600.0, "Demo Podcast")
        assert len(cmds := inv()) == 1 and "--force-keyframes-at-cuts" in cmds[0]
        assert cmds[0][cmds[0].index("--download-sections") + 1] == "*00:45-02:00"
        api.post_clip(sub_c["id"], "01:00", None, exact_cut=False)
        assert len(cmds := inv()) == 2 and cmds[1][cmds[1].index("--download-sections") + 1] == "*01:00-inf"
        assert api.clip(src.id, "11:00", "12:00").status_code == 400
        live, lp_dir = api.seed(
            "live-rec-1", url="https://twitch.tv/streamer", mode="video", is_live=True, status="ready",
            title="Live Broadcast", filename="Live Broadcast.mp4", keep_orig=True, duration=5.0, source_duration=5.0,
        )
        shutil.copy2(src_file, lp_dir / live.filename)
        lc1, j1 = api.post_clip(live.id, "00:01", "00:03")
        assert j1["from_live"] is True
        api.post_clip(lc1["id"], "00:00", "00:04")
        assert len(inv()) == 2
        api.req("delete", f"/api/downloads/{live.id}")
        assert api.clip(lc1["id"], "00:00", "00:04").status_code == 400


def test_livestream_duration_clamping_and_clip_ignored(test_config, api, monkeypatch):
    _stub_public_dns(monkeypatch)
    max_live = test_config.max_live_duration_seconds
    assert api.req("get", "/api/settings").json()["max_live_duration_seconds"] == max_live
    monkeypatch.setattr(api.qm, "_schedule_downloads", AsyncMock())
    job = api.req("post", "/api/downloads", 201, json={
        "url": "https://example.com/live-channel", "is_live": True, "live_from_start": True,
        "max_duration_seconds": 100000, "clip_start": "00:10", "clip_end": "01:00", "exact_cut": True,
    }).json()["jobs"][0]
    assert (job["is_live"], job["max_duration_seconds"]) == (True, max_live)
    assert (job["clip_start"], job["clip_end"], job["exact_cut"]) == (None, None, False)


def test_sse_shutdown_closes_streams_and_rejects_new(api):
    q = api.qm.subscribe("sess-1")
    for i in range(256):
        q.put_nowait({"event": "job_updated", "data": {"i": i}})
    assert q.full()
    api.qm.close_sse_streams()
    assert api.qm.shutting_down is True and [q.get_nowait() for _ in range(q.qsize())][-1] is None
    assert api.req("get", "/api/events", 503).headers.get("retry-after") == "2"


def test_uvicorn_sigterm_exits_fast_with_open_sse(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {**os.environ, "DATA_DIR": str(tmp_path / "data"), "DOWNLOADS_DIR": str(tmp_path / "downloads"),
           "COOKIES_DIR": str(tmp_path / "cookies"), "YTDLP_SEED_PATH": "/nonexistent"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory", "--host", "127.0.0.1",
         "--port", str(port), "--timeout-graceful-shutdown", "3"],
        cwd=str(Path(__file__).resolve().parents[1]), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(f"{base}/api/health", timeout=1).read()
                break
            except Exception:
                time.sleep(0.1)
        else:
            pytest.fail("uvicorn did not become healthy in time")
        with urllib.request.urlopen(f"{base}/api/events", timeout=5) as sse:
            assert (first := sse.readline().decode("utf-8", "replace")).startswith("event: snapshot"), first
            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=3.0)
            assert (elapsed := time.monotonic() - t0) < 2.5, f"Slow SIGTERM: {elapsed:.2f}s"
            logs = proc.stdout.read() if proc.stdout else ""
            assert "Application shutdown complete." in logs and "timeout graceful shutdown exceeded" not in logs, logs
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_security_hardening_ssrf_xss_csrf_sessions_and_limits(
    test_config, api, seed_job, cookie_txt, age_path, monkeypatch
):
    routes = {
        "/evil.svg": (200, {"Content-Type": "image/svg+xml"},
                      b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
        "/ok.png": (200, {"Content-Type": "image/png; charset=binary"}, b"\x89PNG\r\n\x1a\n" + b"\x00" * 32),
        "/spoof.png": (200, {"Content-Type": "image/png"}, b"<html><script>alert(1)</script></html>"),
        "/redir-private": (302, {"Location": "http://127.0.0.1:5000/api/health"}, b""),
    }
    api.cookies.clear()
    forged = "11111111-1111-4111-8111-111111111111"
    r = api.req("get", "/api/queue", headers={"Cookie": f"ytdlp_session={forged}"})
    issued = r.cookies.get("ytdlp_session")
    assert issued and issued != forged and "." in issued
    api.sid = issued.rsplit(".", 1)[0]
    assert api.sid != forged and api.req("get", "/api/cookies")
    assert not (test_config.session_cookies_dir / api.sid).exists()
    for bad_hdrs in (
        {"Origin": "https://evil.example"},
        {"Origin": "https://testserver"},  # cross-scheme against http://testserver
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "http://example.com:99999"},
        {"Origin": "http://[::1"},
        {"Origin": "http://testserver.local", "Host": "attacker@testserver.local"},
        {"Origin": "http://testserver.local", "Host": "bad:99999"},
    ):
        api.req("post", "/api/settings/update-now", 403, headers=bad_hdrs)
    for bad_url in (
        "http://127.0.0.1:8080/video.mp4",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.10/cam.m3u8",
        "http://[::1]:5000/api/health",
        "http://[::ffff:127.0.0.1]/secret",
        "http://[64:ff9b::127.0.0.1]/secret",
        "http://[64:ff9b:1::1]/secret",
        "http://224.0.0.1/stream",
        "http://93.184.216.34:0/video.mp4",
        "http://93.184.216.34:99999/video.mp4",
        "http://user:pass@93.184.216.34/video.mp4",
    ):
        api.req("post", "/api/probe", 400, json={"url": bad_url})
        api.req("post", "/api/downloads", 400, json={"url": bad_url})
    orig_val = main_mod.validate_url_target
    signer = api.app.state.thumbnail_signer
    with _http_server(routes) as (base, port):
        def _mock_validate(url: str, *, allow_private: bool = False, allowed_ports=None):
            if url.startswith(f"{base}/"):
                if allowed_ports is not None and port not in allowed_ports:
                    raise ValueError("Disallowed URL port.")
                return ["127.0.0.1"]
            return orig_val(url, allow_private=allow_private, allowed_ports=allowed_ports)

        monkeypatch.setattr(main_mod, "validate_url_target", _mock_validate)
        # Without relaxing ALLOWED_THUMBNAIL_PORTS, non-80/443 port is rejected even when signed
        api.req("get", signer.sign_url(api.sid, f"{base}/ok.png"), 400)
        monkeypatch.setattr(main_mod, "ALLOWED_THUMBNAIL_PORTS", frozenset({80, 443, port}))
        for p in ("/evil.svg", "/spoof.png", "/redir-private"):
            api.req("get", signer.sign_url(api.sid, f"{base}{p}"), 400)
        png = api.req("get", signer.sign_url(api.sid, f"{base}/ok.png"))
        assert png.headers["content-type"].startswith("image/png")
        assert png.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in png.headers["content-security-policy"]
        assert "private" in png.headers["cache-control"]
    age_url = "https://youtube.com/watch?v=age1"
    api.app.state.probe_cache.put(api.sid, age_url, {"webpage_url": age_url, "formats": [{"url": "https://cdn/v.mp4"}]})
    assert api.app.state.probe_cache.get(api.sid, age_url) is not None
    api.upload_cookie("yt.txt", cookie_txt((".youtube.com", "SID", "ok"), hdr=""))
    assert api.app.state.probe_cache.get(api.sid, age_url) is None
    api.app.state.ytdlp_manager._updating = True
    api.req("post", "/api/settings/update-now", 409)
    api.req("patch", "/api/settings", 409, json={"ytdlp_channel": "nightly"})
    api.app.state.ytdlp_manager._updating = False
    with monkeypatch.context() as mp:
        sock = MagicMock()
        mp.setattr(socket, "create_connection", lambda *a: sock)
        conn = main_mod._PinnedHTTPS("93.184.216.34", "example.com", 443, 5.0, MagicMock(wrap_socket=lambda s, **k: s))
        conn.connect()
        assert conn.sock is sock and not sock.close.called
        mp.setattr(api.app.state.ytdlp_manager, "update_now", AsyncMock(return_value={}))
        api.req("post", "/api/settings/update-now")
    live_clip, _ = api.seed("live-clip-fail", url="https://twitch.tv/live", status="cancelled",
                            from_live=True, clip_start=10.0, clip_end=20.0, mkdir=False)
    busy, _ = api.seed("busy-downloaded", status="downloaded", filename="v.mp4", active_transfers=1, mkdir=False)
    api.req("post", f"/api/downloads/{live_clip.id}/resume", 409)
    assert api.req("post", "/api/session/cleanup-ephemeral").json()["removed"] == 1 and busy.id in api.qm._jobs
    (active_tmp := test_config.tmp_dir / ".cookies-active.txt").write_text("active", encoding="utf-8")
    age_path(active_tmp, 100_000)
    api.qm._active_tmp_names.add(active_tmp.name)
    asyncio.run(api.app.state.cleanup_worker.cleanup_once())
    assert active_tmp.is_file()
    api.qm._active_tmp_names.discard(active_tmp.name)
    with _session(replace(test_config, allow_settings_update=False, allow_private_urls=True), seed_job) as api2:
        assert api2.req("get", "/api/settings").json()["allow_settings_update"] is False
        api2.req("patch", "/api/settings", 403, json={"ytdlp_channel": "nightly"})
        api2.req("post", "/api/settings/update-now", 403)
        monkeypatch.setattr(api2.qm, "_schedule_downloads", AsyncMock())
        lan = "http://192.168.1.50"
        api2.req("post", "/api/downloads", 201, json={"url": f"{lan}:8096/video.mp4"})
        pl = api2.req("post", "/api/downloads", 201, json={
            "url": f"{lan}/pl", "download_playlist": True, "playlist_title": "Test PL",
            "playlist_entries": [{"url": f"{lan}/v1", "index": "bad", "duration": True, "title": "V1"}],
        }).json()["jobs"][0]
        assert (pl["playlist_index"], pl["duration"]) == (1, None)


def test_security_headers_mime_host_body_limit_and_resume_ssrf(test_config, monkeypatch):
    cfg = replace(test_config, allowed_hosts=("testserver",))
    app = create_app(cfg)
    with TestClient(app) as client:
        # 1. Session secret created with strict 0o600 permissions
        assert stat.S_IMODE(cfg.session_secret_file.stat().st_mode) == 0o600

        # 2. Strict security headers on HTML, static, and API responses (no unsafe-inline CSP)
        idx = client.get("/")
        assert idx.status_code == 200
        assert idx.headers["x-content-type-options"] == "nosniff"
        assert idx.headers["x-frame-options"] == "DENY"
        assert idx.headers["referrer-policy"] == "no-referrer"
        assert "script-src 'self'" in idx.headers["content-security-policy"]
        assert "unsafe-inline" not in idx.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in idx.headers["content-security-policy"]
        assert '<script src="/static/theme-init.js"></script>' in idx.text

        # 3. ALLOWED_HOSTS blocks mismatched/DNS-rebound Host headers, but permits loopback GET /api/health
        rebind = client.get("/api/health", headers={"Host": "rebind.evil.example"})
        assert rebind.status_code == 400
        assert client.get("/api/health", headers={"Host": "127.0.0.1:5000"}).status_code == 200
        assert client.get("/api/health", headers={"Host": "[::1]:5000"}).status_code == 200
        assert client.get("/api/queue", headers={"Host": "127.0.0.1:5000"}).status_code == 400

        # 4. Request body size limit enforces 413 (both Content-Length and chunked) and 400 on negative Content-Length
        assert client.post(
            "/api/probe", content=b"{}", headers={"Content-Type": "application/json", "Content-Length": "-5"}
        ).status_code == 400

        big_body = '{"url": "https://example.com/' + ("a" * (1_100_000)) + '"}'
        too_big = client.post("/api/probe", content=big_body, headers={"Content-Type": "application/json"})
        assert too_big.status_code == 413

        def _chunked_big_body():
            yield b'{"url":"https://example.com/'
            for _ in range(18):
                yield b"a" * 65536
            yield b'"}'

        too_big_chunked = client.post(
            "/api/probe",
            content=_chunked_big_body(),
            headers={"Content-Type": "application/json"},
        )
        assert too_big_chunked.status_code == 413

        # 5. Active MIME files (.html/.svg) downloaded via /file get application/octet-stream + nosniff + sandbox CSP
        sid = _sid(client)
        qm = app.state.queue_manager
        for name in ("payload.html", "vector.svg"):
            job = DownloadJob(
                id=f"mime-{name}",
                session_id=sid,
                url="https://example.com/x",
                site_key="example.com",
                status="ready",
                filename=name,
                final_size=32,
            )
            qm._jobs[job.id] = job
            d = qm.job_dir(job.id)
            d.mkdir(parents=True)
            (d / name).write_bytes(b"<html><script>alert(1)</script></html>")

            dl = client.get(f"/api/downloads/{job.id}/file")
            assert dl.status_code == 200
            assert dl.headers["content-type"].startswith("application/octet-stream")
            assert dl.headers["x-content-type-options"] == "nosniff"
            assert "sandbox" in dl.headers["content-security-policy"]

        # 6. download_playlist=True without playlist_entries returns 400 (no silent single-video fallback)
        _stub_public_dns(monkeypatch)
        no_entries = client.post("/api/downloads", json={"url": "https://example.com/pl", "download_playlist": True})
        assert no_entries.status_code == 400

        # 7. Client-forged thumbnail URL in POST /api/downloads is NOT blindly signed into thumbnail_proxy
        async def _noop():
            return None

        qm._schedule_downloads = _noop  # type: ignore[method-assign]
        forged_dl = client.post(
            "/api/downloads",
            json={"url": "https://example.com/v", "thumbnail": "https://attacker.example/huge.png"},
        )
        assert forged_dl.status_code == 201
        assert forged_dl.json()["jobs"][0]["thumbnail_proxy"] is None

        # 8. resume_job re-validates SSRF target (rejects a previously queued private URL)
        priv_job = DownloadJob(
            id="resume-ssrf",
            session_id=sid,
            url="http://127.0.0.1:8080/secret.mp4",
            site_key="127.0.0.1",
            status="cancelled",
        )
        qm._jobs[priv_job.id] = priv_job
        assert client.post(f"/api/downloads/{priv_job.id}/resume").status_code == 409

        # 9. Bulk cleanup-ephemeral?include_failed=true removes failed + cancelled + downloaded in one call
        fail_job = DownloadJob(id="bulk-fail", session_id=sid, url="https://example.com/f", site_key="example.com", status="failed")
        qm._jobs[fail_job.id] = fail_job
        bulk = client.post("/api/session/cleanup-ephemeral", params={"include_failed": "true"})
        assert bulk.status_code == 200
        assert bulk.json()["removed"] >= 2
        assert "bulk-fail" not in qm._jobs


def test_egress_proxy_blocks_redirect_ssrf_and_pins_public_ips(monkeypatch):
    class _OriginHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            if self.path == "/secret":
                self.send_response(200)
                self.send_header("Content-Length", "6")
                self.end_headers()
                self.wfile.write(b"SECRET")
            elif self.path == "/ok":
                self.send_response(200)
                self.send_header("Content-Length", "11")
                self.end_headers()
                self.wfile.write(b"HELLO_WORLD")
            elif self.path == "/redir-private":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{origin_port}/secret")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OriginHandler)
    origin_port = origin.server_address[1]
    t = threading.Thread(target=origin.serve_forever, daemon=True)
    t.start()

    async def _run():
        # Start a local streaming TCP server that sends 6 chunks spaced 0.12s apart (0.72s total)
        # while the client sends 0 bytes after its initial 2-byte trigger, exceeding idle_timeout=0.35s.
        client_eof_seen = False

        async def _stream_origin(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            nonlocal client_eof_seen
            try:
                trig = await asyncio.wait_for(r.readexactly(2), timeout=3.0)
                assert trig == b"GO"
                for idx in range(6):
                    await asyncio.sleep(0.12)
                    # Verify client did NOT prematurely send TCP FIN due to unidirectional idle timeout!
                    if r.at_eof():
                        client_eof_seen = True
                        return
                    w.write(f"CHUNK{idx}\n".encode("ascii"))
                    await w.drain()
            finally:
                w.close()

        stream_srv = await asyncio.start_server(_stream_origin, "127.0.0.1", 0)
        stream_port = int(stream_srv.sockets[0].getsockname()[1])

        proxy = ValidatingEgressProxy(idle_timeout=0.35)
        await proxy.start()
        assert proxy.port is not None
        auth_val = "Basic " + base64.b64encode(f"ytdlp:{proxy.token}".encode("ascii")).decode("ascii")

        # Allow synthetic 'public.test' to resolve to our local test servers while keeping real 127.0.0.1 blocked!
        async def _mock_validate(url: str, *, allow_private: bool = False, allowed_ports=None, timeout=8.0):
            if "://public.test:" in url:
                return ["127.0.0.1"]
            return await real_validate_async(url, allow_private=allow_private, allowed_ports=allowed_ports, timeout=timeout)

        orig_connect_pinned = proxy._connect_pinned

        async def _test_connect_pinned(ips: list[str], port: int):
            if ips == ["127.0.0.1"] and port in {origin_port, stream_port}:
                return await asyncio.open_connection("127.0.0.1", port)
            return await orig_connect_pinned(ips, port)

        monkeypatch.setattr(egress_mod, "validate_url_target_async", _mock_validate)
        proxy._connect_pinned = _test_connect_pinned  # type: ignore[method-assign]

        async def _send_raw(req_bytes: bytes) -> bytes:
            r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
            w.write(req_bytes)
            await w.drain()
            resp = await asyncio.wait_for(r.read(), timeout=5.0)
            w.close()
            return resp

        try:
            # 1. Missing Proxy-Authorization -> 407 Proxy Authentication Required
            resp_noauth = await _send_raw(
                f"GET http://127.0.0.1:{origin_port}/secret HTTP/1.1\r\nHost: 127.0.0.1:{origin_port}\r\n\r\n".encode()
            )
            assert resp_noauth.startswith(b"HTTP/1.1 407")

            # 2. Authenticated plain HTTP to loopback -> 403 Forbidden
            resp_http = await _send_raw(
                (
                    f"GET http://127.0.0.1:{origin_port}/secret HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{origin_port}\r\n"
                    f"Proxy-Authorization: {auth_val}\r\n\r\n"
                ).encode()
            )
            assert resp_http.startswith(b"HTTP/1.1 403")
            assert b"SECRET" not in resp_http

            # 3. Authenticated CONNECT to loopback and NAT64 IPv6 -> 403 Forbidden
            for target in (f"127.0.0.1:{origin_port}", "[64:ff9b::127.0.0.1]:443", "169.254.169.254:80"):
                resp_conn = await _send_raw(
                    f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\nProxy-Authorization: {auth_val}\r\n\r\n".encode()
                )
                assert resp_conn.startswith(b"HTTP/1.1 403"), (target, resp_conn)

            # 4. Happy-path plain HTTP GET through proxy to allowed public.test origin
            resp_ok = await _send_raw(
                (
                    f"GET http://public.test:{origin_port}/ok HTTP/1.1\r\n"
                    f"Host: public.test:{origin_port}\r\n"
                    f"Proxy-Authorization: {auth_val}\r\n\r\n"
                ).encode()
            )
            assert resp_ok.startswith(b"HTTP/1.1 200")
            assert resp_ok.endswith(b"HELLO_WORLD")

            # 5. End-to-end 302 redirect SSRF: proxy returns 302 without following, and following Location is 403
            resp_redir = await _send_raw(
                (
                    f"GET http://public.test:{origin_port}/redir-private HTTP/1.1\r\n"
                    f"Host: public.test:{origin_port}\r\n"
                    f"Proxy-Authorization: {auth_val}\r\n\r\n"
                ).encode()
            )
            assert resp_redir.startswith(b"HTTP/1.1 302")
            loc_line = next(ln for ln in resp_redir.decode("latin-1").split("\r\n") if ln.lower().startswith("location:"))
            redirect_target = loc_line.split(":", 1)[1].strip()
            resp_hop2 = await _send_raw(
                (
                    f"GET {redirect_target} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{origin_port}\r\n"
                    f"Proxy-Authorization: {auth_val}\r\n\r\n"
                ).encode()
            )
            assert resp_hop2.startswith(b"HTTP/1.1 403")
            assert b"SECRET" not in resp_hop2

            # 6. Happy-path CONNECT bidirectional tunnel surviving > idle_timeout (0.72s > 0.35s) of unidirectional download
            r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
            try:
                w.write(
                    (
                        f"CONNECT public.test:{stream_port} HTTP/1.1\r\n"
                        f"Host: public.test:{stream_port}\r\n"
                        f"Proxy-Authorization: {auth_val}\r\n\r\n"
                    ).encode()
                )
                await w.drain()
                head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=3.0)
                assert head.startswith(b"HTTP/1.1 200")
                w.write(b"GO")
                await w.drain()
                received = await asyncio.wait_for(r.read(), timeout=5.0)
                assert received == b"".join(f"CHUNK{i}\n".encode("ascii") for i in range(6))
                assert client_eof_seen is False
            finally:
                w.close()
        finally:
            await proxy.stop()
            stream_srv.close()
            await stream_srv.wait_closed()

    try:
        asyncio.run(_run())
    finally:
        origin.shutdown()
        origin.server_close()


def test_sanitize_error_text_and_ip_suffix_edge_cases():
    # Preserves external URLs whose paths happen to include /downloads/, /app/, /data/, /tmp/, /cookies/
    ext = "ERROR: Unable to download https://example.com/downloads/video.mp4 or https://site.org/app/watch?v=1"
    assert sanitize_error_text(ext) == ext

    # Redacts standalone container paths and internal proxy credentials
    dirty = (
        "ERROR: failed reading '/data/tmp/.cookies-abc.txt' and /downloads/job1/file.mp4 "
        "via http://ytdlp:deadbeef1234@127.0.0.1:45678"
    )
    clean = sanitize_error_text(dirty, extra_redactions=("deadbeef1234",))
    assert "deadbeef1234" not in clean
    assert "/data/tmp" not in clean
    assert "/downloads/job1" not in clean
    assert "<internal-proxy>" in clean
    assert "<internal-path>" in clean

    # Scoped IPv6 link-local & arbitrary 2-letter ccTLD public suffix checks
    assert is_public_ip(ipaddress.ip_address("fe80::1%eth0")) is False
    assert is_public_suffix("co.xy") is True
    assert is_public_suffix("example.co.xy") is False


def test_zip_cancel_no_leak_and_suffix_range_status(test_config):
    app = create_app(test_config)
    with TestClient(app) as client:
        client.get("/api/queue")
        sid = _sid(client)
        qm = app.state.queue_manager

        # 1. Suffix Range (bytes=-8) must NOT prematurely mark job as 'downloaded'
        job = DownloadJob(
            id="suffix-job",
            session_id=sid,
            url="https://example.com/v",
            site_key="example.com",
            status="ready",
            filename="video.mp4",
            final_size=64,
        )
        qm._jobs[job.id] = job
        d = qm.job_dir(job.id)
        d.mkdir(parents=True)
        (d / "video.mp4").write_bytes(b"0123456789abcdef" * 4)

        tail = client.get(f"/api/downloads/{job.id}/file", headers={"Range": "bytes=-8"})
        assert tail.status_code == 206
        assert len(tail.content) == 8
        assert job.status == "ready"  # still ready, NOT prematurely 'downloaded'

        # 2. Playlist ZIP _on_finish decrements active_transfers on ALL jobs even if mark_downloaded is cancelled
        gid = "zip-cancel-grp"
        qm._playlist_groups[gid] = PlaylistGroup(id=gid, session_id=sid, title="ZipTest", url="https://example.com/pl")
        jobs = []
        for i in (1, 2, 3):
            j = DownloadJob(
                id=f"zc-{i}",
                session_id=sid,
                url=f"https://example.com/{i}",
                site_key="example.com",
                playlist_group_id=gid,
                playlist_index=i,
                status="ready",
                filename=f"t{i}.mp4",
                final_size=16,
            )
            qm._jobs[j.id] = j
            jd = qm.job_dir(j.id)
            jd.mkdir(parents=True)
            (jd / j.filename).write_bytes(b"A" * 16)
            jobs.append(j)

        orig_mark = qm.mark_downloaded

        async def _cancel_on_first(j):
            raise asyncio.CancelledError()

        qm.mark_downloaded = _cancel_on_first  # type: ignore[method-assign]
        try:
            with client.stream("GET", f"/api/playlists/{gid}/zip") as resp:
                assert resp.status_code == 200
                assert resp.headers["x-content-type-options"] == "nosniff"
                assert "sandbox" in resp.headers["content-security-policy"]
                try:
                    resp.read()
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            qm.mark_downloaded = orig_mark  # type: ignore[method-assign]

        # ALL 3 jobs must have active_transfers == 0 (zero permanent wedge!)
        assert all(j.active_transfers == 0 for j in jobs), [j.active_transfers for j in jobs]


def test_cleanup_worker_startup_sweep(test_config):
    app = create_app(test_config)
    cw = app.state.cleanup_worker

    leftover_dir = test_config.downloads_dir / "old-job-1"
    leftover_dir.mkdir(parents=True)
    (leftover_dir / "stale.mp4").write_bytes(b"stale")
    leftover_file = test_config.downloads_dir / "stray.tmp"
    leftover_file.write_bytes(b"stray")

    removed = cw.startup_sweep()
    assert removed == 2
    assert not leftover_dir.exists()
    assert not leftover_file.exists()
