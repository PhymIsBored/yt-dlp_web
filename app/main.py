from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import logging
import secrets
import signal
import socket
import ssl
import threading
import time
import uuid
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path
from urllib.parse import urljoin, urlparse

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.cleanup import CleanupWorker
from app.config import AppConfig, SettingsStore, atomic_write, load_config, validate_url_target
from app.cookies import MAX_COOKIE_FILE_BYTES, MAX_COOKIE_UPLOAD_FILES, UUID_RE, CookieManager
from app.models import (
    DONE_JOB_STATUSES, ClipJobRequest, CookieToggleRequest, CreateDownloadRequest,
    ProbeRequest, TranscodeRequest, UpdateSettingsRequest,
)
from app.probe import ProbeInfoCache, probe_url
from app.queue_manager import QueueManager
from app.streaming import stream_file_response, stream_playlist_zip_response
from app.ytdlp_manager import YtdlpManager

SESSION_COOKIE_NAME, SESSION_MAX_AGE = "ytdlp_session", 365 * 24 * 3600
MAX_THUMBNAIL_BYTES = 3 * 1024 * 1024
MAX_THUMBNAIL_REDIRECTS, MAX_THUMBNAIL_IPS_PER_HOP, THUMBNAIL_DEADLINE_SECONDS = 3, 3, 10.0
ALLOWED_THUMBNAIL_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"})
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
STATIC_DIR = Path(__file__).resolve().parent / "static"

def _load_or_create_session_secret(secret_file: Path) -> bytes:
    with suppress(OSError):
        if len(raw := secret_file.read_bytes().strip()) >= 32:
            return raw
    secret = secrets.token_hex(32).encode("ascii")
    atomic_write(secret_file, secret, mode=0o600)
    return secret

def _sign_session_id(session_id: str, secret: bytes) -> str:
    return f"{session_id}.{hmac.new(secret, session_id.encode('ascii'), hashlib.sha256).hexdigest()[:32]}"

def _verify_session_cookie(raw_value: str, secret: bytes) -> str | None:
    if isinstance(raw_value, str) and "." in raw_value:
        sid, sig = raw_value.rsplit(".", 1)
        if UUID_RE.fullmatch(sid) and len(sig) == 32 and hmac.compare_digest(raw_value, _sign_session_id(sid, secret)):
            return sid
    return None

def _is_same_origin(request: Request) -> bool:
    sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch and sec_fetch not in {"same-origin", "none"}:
        return False
    if not (origin := (request.headers.get("origin") or "").strip()):
        return True
    try:
        orig = urlparse(origin)
        orig_port_raw = orig.port
        if (orig.scheme not in {"http", "https"} or not orig.hostname or "@" in orig.netloc
                or (request.url.scheme == "https" and orig.scheme != "https")):
            return False
        raw_host = (request.headers.get("host") or "").strip()
        req = urlparse(f"http://{raw_host}") if raw_host else request.url
        if raw_host and ("@" in req.netloc or req.path or req.query or req.fragment):
            return False
        req_host, req_port = (req.hostname or "").lower(), req.port
    except ValueError:
        return False
    if not req_host or orig.hostname.lower() != req_host:
        return False
    orig_default = 443 if orig.scheme == "https" else 80
    return (orig_port_raw or orig_default) == (req_port if req_port is not None else orig_default)

class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, pinned_ip: str, host: str, port: int, timeout: float, context: ssl.SSLContext) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise

def _fetch_public_image(url: str) -> tuple[bytes, str]:
    current_url, ssl_ctx = url.strip(), ssl.create_default_context()
    deadline = time.monotonic() + THUMBNAIL_DEADLINE_SECONDS
    def _remaining(min_sec: float = 0.0) -> float:
        if (rem := deadline - time.monotonic()) <= min_sec:
            raise ValueError("Thumbnail request timed out.")
        return rem
    for _ in range(MAX_THUMBNAIL_REDIRECTS + 1):
        _remaining()
        ips, parsed = validate_url_target(current_url, allow_private=False), urlparse(current_url)
        if not (host := parsed.hostname) or not ips:
            raise ValueError("Disallowed thumbnail URL.")
        default_port = 443 if (is_https := parsed.scheme == "https") else 80
        port = parsed.port or default_port
        headers = {
            "Host": (f"[{host}]" if ":" in host else host) + (f":{port}" if port != default_port else ""),
            "User-Agent": "Mozilla/5.0 (compatible; yt-dlp-web/2.0)", "Connection": "close",
            "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif,*/*;q=0.1",
        }
        target_path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        last_err: Exception | None = None
        for ip in ips[:MAX_THUMBNAIL_IPS_PER_HOP]:
            timeout = min(5.0, _remaining(0.2))
            conn = (_PinnedHTTPSConnection(ip, host, port, timeout, ssl_ctx) if is_https
                    else http.client.HTTPConnection(ip, port=port, timeout=timeout))
            try:
                conn.request("GET", target_path, headers=headers)
                resp = conn.getresponse()
                break
            except (ssl.SSLError, OSError, http.client.HTTPException) as exc:
                conn.close()
                if isinstance(exc, ssl.SSLError):
                    raise ValueError("Thumbnail TLS certificate verification failed.") from exc
                last_err = exc
        else:
            raise ValueError(f"Could not fetch thumbnail: {last_err}")
        with closing(conn):
            if resp.status in {301, 302, 303, 307, 308}:
                if not (loc := resp.getheader("Location")):
                    raise ValueError("Invalid redirect in thumbnail response.")
                current_url = urljoin(current_url, loc)
                continue
            if resp.status != 200:
                raise ValueError(f"Thumbnail server returned HTTP {resp.status}.")
            ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if ctype not in ALLOWED_THUMBNAIL_TYPES:
                raise ValueError("URL did not return a supported image.")
            body = bytearray()
            while True:
                rem = _remaining()
                if conn.sock is not None:
                    conn.sock.settimeout(max(0.2, rem))
                if not (chunk := resp.read(65536)):
                    return bytes(body), ctype
                body.extend(chunk)
                if len(body) > MAX_THUMBNAIL_BYTES:
                    raise ValueError("Thumbnail exceeds size limit.")
    raise ValueError("Too many thumbnail redirects.")

def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or load_config()
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    settings = SettingsStore(cfg.settings_file, cfg.default_channel)
    cookies = CookieManager(cfg.cookies_dir, cfg.session_cookies_dir)
    queue: QueueManager | None = None
    async def _on_settings_change(data: dict) -> None:
        if queue is not None:
            await queue.broadcast_settings(data)
    ytdlp = YtdlpManager(cfg, settings, on_status_change=_on_settings_change)
    probe_cache, probe_sem, thumb_sem = ProbeInfoCache(), asyncio.Semaphore(4), asyncio.Semaphore(8)
    session_secret = _load_or_create_session_secret(cfg.session_secret_file)
    queue = QueueManager(cfg, ytdlp, cookies, probe_cache=probe_cache)
    cleanup = CleanupWorker(cfg, queue, cookies)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.ensure_directories()
        cleanup.startup_sweep()
        await ytdlp.initialize()
        ytdlp.start_scheduler()
        cleanup.start()
        loop, prev_handlers = asyncio.get_running_loop(), {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                if callable(prev := signal.getsignal(sig)):
                    def _on_exit(signum, frame, _prev=prev):
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(queue.close_sse_streams)
                        _prev(signum, frame)
                    prev_handlers[sig] = prev
                    signal.signal(sig, _on_exit)
        try:
            yield
        finally:
            for sig, prev in prev_handlers.items():
                with suppress(Exception):
                    signal.signal(sig, prev)
            queue.close_sse_streams()
            for stop in (cleanup.stop, ytdlp.stop_scheduler, queue.shutdown):
                await stop()

    app = FastAPI(title="yt-dlp Web", lifespan=lifespan)
    for attr, val in (("config", cfg), ("settings_store", settings), ("cookie_manager", cookies),
                      ("ytdlp_manager", ytdlp), ("probe_cache", probe_cache),
                      ("queue_manager", queue), ("cleanup_worker", cleanup)):
        setattr(app.state, attr, val)

    @app.middleware("http")
    async def session_cookie_middleware(request: Request, call_next):
        if request.method in STATE_CHANGING_METHODS and not _is_same_origin(request):
            return JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)
        verified = _verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME, ""), session_secret)
        request.state.session_id = sid = verified or str(uuid.uuid4())
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        if verified is None:
            response.set_cookie(
                SESSION_COOKIE_NAME, _sign_session_id(sid, session_secret), max_age=SESSION_MAX_AGE,
                httponly=True, secure=(request.url.scheme == "https"), samesite="lax", path="/",
            )
        return response

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    async def _job_action(coro, error_status: int = 409):
        try:
            result = await coro
        except ValueError as exc:
            raise HTTPException(error_status, str(exc)) from exc
        if not result:
            raise HTTPException(404, "Download not found.")
        return result.to_dict() if hasattr(result, "to_dict") else result

    def _transfer_hooks(jobs):
        def _on_start() -> None:
            for job in jobs:
                job.active_transfers += 1
        async def _on_finish(completed: bool) -> None:
            for job in jobs:
                job.active_transfers = max(0, job.active_transfers - 1)
                if completed and job.active_transfers == 0:
                    await queue.mark_downloaded(job)
        return _on_start, _on_finish

    def _start_ytdlp_update(reason: str, channel=None) -> dict:
        if not cfg.allow_settings_update:
            msg = "Settings updates are disabled by server configuration (ALLOW_SETTINGS_UPDATE=false)."
            raise HTTPException(403, msg)
        started, status = ytdlp.start_background_update(channel=channel, reason=reason)
        if not started:
            raise HTTPException(409, "A yt-dlp update is already in progress.")
        return status

    def _mutate_cookie(request: Request, not_found: str, fn, *args) -> dict:
        sid = request.state.session_id
        try:
            ok = fn(sid, *args)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not ok:
            raise HTTPException(404, not_found)
        probe_cache.evict_session(sid)
        return cookies.list_cookies(sid)

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})
    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        hdrs = {"Cache-Control": "public, max-age=86400"}
        return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml", headers=hdrs)
    @app.get("/api/health")
    async def health():
        st = settings.get()
        return {"status": "ok", "ytdlp_version": st.ytdlp_version, "ytdlp_channel": st.ytdlp_channel}

    @app.get("/api/events")
    async def events(request: Request):
        sid: str = request.state.session_id
        if queue.shutting_down:
            return Response(status_code=503, headers={"Retry-After": "2"})
        try:
            sub_queue = queue.subscribe(sid)
        except ValueError as exc:
            raise HTTPException(429, str(exc)) from exc
        async def _event_stream():
            try:
                if queue.shutting_down:
                    return
                snap = {**queue.get_session_snapshot(sid), "settings": ytdlp.get_status()}
                yield f"event: snapshot\ndata: {json.dumps(snap)}\n\n"
                while not queue.shutting_down and not await request.is_disconnected():
                    try:
                        msg = await asyncio.wait_for(sub_queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        if not queue.shutting_down:
                            yield ": ping\n\n"
                        continue
                    if msg is None:
                        break
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
            finally:
                queue.unsubscribe(sid, sub_queue)
        hdrs = {"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no"}
        return StreamingResponse(_event_stream(), media_type="text/event-stream", headers=hdrs)

    @app.post("/api/probe")
    async def probe(request: Request, body: ProbeRequest):
        try:
            return await probe_url(
                ytdlp=ytdlp, cookie_manager=cookies, tmp_root=cfg.tmp_dir, session_id=request.state.session_id,
                url=body.url, force_single=body.force_single, probe_cache=probe_cache,
                allow_private_urls=cfg.allow_private_urls, semaphore=probe_sem,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, "Probing the URL timed out. You can still start the download directly.") from exc
        except RuntimeError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/thumbnail")
    async def thumbnail_proxy(url: str = Query(..., min_length=8, max_length=2048)):
        try:
            async with thumb_sem:
                data, content_type = await asyncio.to_thread(_fetch_public_image, url)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        hdrs = {"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox"}
        return Response(content=data, media_type=content_type, headers=hdrs)

    @app.get("/api/queue")
    async def get_queue(request: Request):
        return queue.get_session_snapshot(request.state.session_id)
    @app.post("/api/session/cleanup-ephemeral")
    async def cleanup_ephemeral(request: Request):
        return {"removed": await queue.cleanup_ephemeral_for_session(request.state.session_id)}
    @app.post("/api/downloads", status_code=201)
    async def create_download(request: Request, body: CreateDownloadRequest):
        return await _job_action(queue.enqueue(request.state.session_id, body), 400)
    @app.post("/api/downloads/{job_id}/transcode")
    async def transcode_download(request: Request, job_id: str, body: TranscodeRequest):
        return await _job_action(queue.request_post_transcode(request.state.session_id, job_id, body.preset))
    @app.post("/api/downloads/{job_id}/clip", status_code=201)
    async def clip_download(request: Request, job_id: str, body: ClipJobRequest):
        return await _job_action(queue.create_clip_from_job(request.state.session_id, job_id, body), 400)

    def _job_route(method: str, path: str, name: str, fn, deleted: bool = False) -> None:
        async def _ep(request: Request, job_id: str):
            res = await _job_action(fn(request.state.session_id, job_id))
            return {"deleted": True, "id": job_id} if deleted else res
        app.add_api_route(path, _ep, methods=[method], name=name)
    for spec in (
        ("POST", "/api/downloads/{job_id}/cancel", "cancel_download", queue.cancel_job),
        ("POST", "/api/downloads/{job_id}/stop-save", "stop_and_save_download", queue.stop_and_save_job),
        ("POST", "/api/downloads/{job_id}/resume", "resume_download", queue.resume_job),
        ("DELETE", "/api/downloads/{job_id}", "dismiss_download", queue.dismiss_job, True),
    ):
        _job_route(*spec)

    @app.api_route("/api/downloads/{job_id}/file", methods=["GET", "HEAD"])
    async def download_file(req: Request, job_id: str, variant: str = Query("current", pattern="^(current|original)$")):
        if not (job := queue.get_job(req.state.session_id, job_id)):
            raise HTTPException(404, "Download not found or expired.")
        if job.status not in DONE_JOB_STATUSES:
            raise HTTPException(409, "Download is not ready.")
        if not (name := job.original_filename if variant == "original" and job.original_filename else job.filename):
            raise HTTPException(409, "Download file is not available.")
        if not (filepath := queue.job_dir(job.id) / name).is_file():
            raise HTTPException(410, "File has already been removed or expired.")
        on_start, on_finish = _transfer_hooks((job,))
        return await stream_file_response(
            request=req, filepath=filepath, download_name=name, on_start=on_start, on_finish=on_finish,
        )

    @app.get("/api/playlists/{group_id}/zip")
    async def download_playlist_zip(request: Request, group_id: str):
        sid: str = request.state.session_id
        if not (group := queue.get_playlist_group(sid, group_id)):
            raise HTTPException(404, "Playlist not found.")
        entries = [
            (job, fp) for job in queue.get_playlist_downloadable_jobs(sid, group_id)
            if job.filename and (fp := queue.job_dir(job.id) / job.filename).is_file()
        ]
        if not entries:
            raise HTTPException(409, "No ready files available in this playlist yet.")
        safe = "".join(ch if ch.isalnum() or ch in " -_()" else "_" for ch in group.title).strip() or "playlist"
        on_start, on_finish = _transfer_hooks([job for job, _ in entries])
        return await stream_playlist_zip_response(
            zip_filename=f"{safe[:80]}.zip", files=[(fp, job.filename) for job, fp in entries],
            on_start=on_start, on_finish=on_finish,
        )
    @app.post("/api/playlists/{group_id}/cancel")
    async def cancel_playlist(request: Request, group_id: str):
        return {"cancelled": await queue.cancel_playlist_group(request.state.session_id, group_id)}
    @app.delete("/api/playlists/{group_id}")
    async def dismiss_playlist(request: Request, group_id: str):
        return {"dismissed": await queue.dismiss_playlist_group(request.state.session_id, group_id)}

    @app.get("/api/settings")
    async def get_settings():
        return ytdlp.get_status()
    @app.patch("/api/settings")
    async def update_settings(body: UpdateSettingsRequest):
        return _start_ytdlp_update(f"channel switch ({body.ytdlp_channel})", channel=body.ytdlp_channel)
    @app.post("/api/settings/update-now")
    async def trigger_ytdlp_update():
        return _start_ytdlp_update("manual")

    @app.get("/api/cookies")
    async def list_cookies(request: Request):
        return cookies.list_cookies(request.state.session_id)
    @app.patch("/api/cookies/{cookie_id:path}")
    async def toggle_cookie(request: Request, cookie_id: str, body: CookieToggleRequest):
        return _mutate_cookie(request, "Cookie file not found.", cookies.set_cookie_enabled, cookie_id, body.enabled)
    @app.delete("/api/cookies/{filename}")
    async def delete_cookie(request: Request, filename: str):
        return _mutate_cookie(request, "Private cookie file not found.", cookies.delete_private_cookie, filename)
    @app.post("/api/cookies/upload")
    async def upload_cookies(request: Request, files: list[UploadFile] = File(...)):
        if len(files) > MAX_COOKIE_UPLOAD_FILES:
            raise HTTPException(400, f"Too many files uploaded at once (max {MAX_COOKIE_UPLOAD_FILES}).")
        sid, saved = request.state.session_id, []
        for upload in files:
            raw = await upload.read(MAX_COOKIE_FILE_BYTES + 1)
            try:
                saved.append(cookies.save_private_cookie(sid, upload.filename or "cookies.txt", raw).to_dict())
            except ValueError as exc:
                raise HTTPException(400, f"{upload.filename or 'file'}: {exc}") from exc
        probe_cache.evict_session(sid)
        return {"uploaded": saved, "cookies": cookies.list_cookies(sid)}

    return app
