from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import logging
import os
import secrets
import signal
import socket
import ssl
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import urljoin, urlparse

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.cleanup import CleanupWorker
from app.config import AppConfig, SettingsStore, load_config, validate_url_target
from app.cookies import MAX_COOKIE_FILE_BYTES, MAX_COOKIE_UPLOAD_FILES, UUID_RE, CookieManager
from app.models import (
    ClipJobRequest,
    CookieToggleRequest,
    CreateDownloadRequest,
    ProbeRequest,
    TranscodeRequest,
    UpdateSettingsRequest,
)
from app.probe import ProbeInfoCache, probe_url
from app.queue_manager import QueueManager
from app.streaming import stream_file_response, stream_playlist_zip_response
from app.ytdlp_manager import YtdlpManager

SESSION_COOKIE_NAME = "ytdlp_session"
SESSION_MAX_AGE = 365 * 24 * 3600
MAX_THUMBNAIL_BYTES = 3 * 1024 * 1024
MAX_THUMBNAIL_REDIRECTS = 3
MAX_THUMBNAIL_IPS_PER_HOP = 3
THUMBNAIL_DEADLINE_SECONDS = 10.0
ALLOWED_THUMBNAIL_TYPES = frozenset({
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/avif",
})
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger(__name__)


def _load_or_create_session_secret(secret_file: Path) -> bytes:
    if secret_file.is_file():
        try:
            raw = secret_file.read_bytes().strip()
            if len(raw) >= 32:
                return raw
        except OSError:
            pass
    secret = secrets.token_hex(32).encode("ascii")
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = secret_file.parent / f".session_secret-{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, secret)
    finally:
        os.close(fd)
    os.replace(tmp, secret_file)
    return secret


def _sign_session_id(session_id: str, secret: bytes) -> str:
    sig = hmac.new(secret, session_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{session_id}.{sig}"


def _verify_session_cookie(raw_value: str, secret: bytes) -> str | None:
    if not isinstance(raw_value, str) or "." not in raw_value:
        return None
    sid, sig = raw_value.rsplit(".", 1)
    if not UUID_RE.fullmatch(sid) or len(sig) != 32:
        return None
    expected = hmac.new(secret, sid.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return sid if hmac.compare_digest(sig, expected) else None


def _is_same_origin(request: Request) -> bool:
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return False

    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    if origin.lower() == "null":
        return False

    try:
        parsed_origin = urlparse(origin)
        origin_port_raw = parsed_origin.port
    except ValueError:
        return False
    if (
        parsed_origin.scheme not in {"http", "https"}
        or not parsed_origin.hostname
        or parsed_origin.username is not None
        or parsed_origin.password is not None
    ):
        return False
    if request.url.scheme == "https" and parsed_origin.scheme.lower() != "https":
        return False

    raw_host = (request.headers.get("host") or "").strip()
    try:
        if raw_host:
            req_parsed = urlparse(f"http://{raw_host}")
            if (
                req_parsed.username is not None
                or req_parsed.password is not None
                or req_parsed.path
                or req_parsed.query
                or req_parsed.fragment
            ):
                return False
            req_host = (req_parsed.hostname or "").lower()
            req_port = req_parsed.port
        else:
            req_host = (request.url.hostname or "").lower()
            req_port = request.url.port
    except ValueError:
        return False

    if not req_host or parsed_origin.hostname.lower() != req_host:
        return False

    origin_default = 443 if parsed_origin.scheme.lower() == "https" else 80
    origin_port = origin_port_raw or origin_default
    if req_port is not None:
        return origin_port == req_port
    return origin_port_raw is None or origin_port == origin_default


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection dialing a pre-validated IP while verifying TLS SNI/certificate against the original host."""

    def __init__(
        self,
        pinned_ip: str,
        server_hostname: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(server_hostname, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
        self._server_hostname = server_hostname

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._server_hostname)
        except Exception:
            raw_sock.close()
            raise


def _fetch_public_image(url: str) -> tuple[bytes, str]:
    current_url = url.strip()
    ssl_ctx = ssl.create_default_context()
    deadline = time.monotonic() + THUMBNAIL_DEADLINE_SECONDS

    for _hop in range(MAX_THUMBNAIL_REDIRECTS + 1):
        if time.monotonic() >= deadline:
            raise ValueError("Thumbnail request timed out.")
        ips = validate_url_target(current_url, allow_private=False)
        parsed = urlparse(current_url)
        host = parsed.hostname
        if not host or not ips:
            raise ValueError("Disallowed thumbnail URL.")

        is_https = parsed.scheme == "https"
        default_port = 443 if is_https else 80
        port = parsed.port or default_port
        host_header = f"[{host}]" if ":" in host else host
        if port != default_port:
            host_header = f"{host_header}:{port}"
        target_path = parsed.path or "/"
        if parsed.query:
            target_path = f"{target_path}?{parsed.query}"

        conn: http.client.HTTPConnection | None = None
        last_err: Exception | None = None
        for ip in ips[:MAX_THUMBNAIL_IPS_PER_HOP]:
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                raise ValueError("Thumbnail request timed out.")
            hop_timeout = min(5.0, remaining)
            try:
                if is_https:
                    conn = _PinnedHTTPSConnection(ip, host, port, timeout=hop_timeout, context=ssl_ctx)
                else:
                    conn = http.client.HTTPConnection(ip, port=port, timeout=hop_timeout)
                conn.request(
                    "GET",
                    target_path,
                    headers={
                        "Host": host_header,
                        "User-Agent": "Mozilla/5.0 (compatible; yt-dlp-web/2.0)",
                        "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif,*/*;q=0.1",
                        "Connection": "close",
                    },
                )
                resp = conn.getresponse()
                break
            except ssl.SSLError:
                if conn is not None:
                    conn.close()
                raise ValueError("Thumbnail TLS certificate verification failed.")
            except (OSError, http.client.HTTPException) as exc:
                last_err = exc
                if conn is not None:
                    conn.close()
                    conn = None
        else:
            raise ValueError(f"Could not fetch thumbnail: {last_err}")

        try:
            if resp.status in {301, 302, 303, 307, 308}:
                loc = resp.getheader("Location")
                if not loc:
                    raise ValueError("Invalid redirect in thumbnail response.")
                current_url = urljoin(current_url, loc)
                continue
            if resp.status != 200:
                raise ValueError(f"Thumbnail server returned HTTP {resp.status}.")
            content_type = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if content_type not in ALLOWED_THUMBNAIL_TYPES:
                raise ValueError("URL did not return a supported image.")

            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("Thumbnail request timed out.")
                if conn.sock is not None:
                    conn.sock.settimeout(max(0.2, remaining))
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_THUMBNAIL_BYTES:
                    raise ValueError("Thumbnail exceeds size limit.")
                chunks.append(chunk)
            return b"".join(chunks), content_type
        finally:
            conn.close()

    raise ValueError("Too many thumbnail redirects.")


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or load_config()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    settings_store = SettingsStore(cfg.settings_file, cfg.default_channel)
    cookie_manager = CookieManager(cfg.cookies_dir, cfg.session_cookies_dir)

    queue_holder: dict[str, QueueManager] = {}

    async def _on_settings_change(data: dict) -> None:
        qm = queue_holder.get("qm")
        if qm:
            await qm.broadcast_settings(data)

    ytdlp_manager = YtdlpManager(cfg, settings_store, on_status_change=_on_settings_change)
    probe_cache = ProbeInfoCache()
    probe_semaphore = asyncio.Semaphore(4)
    thumbnail_semaphore = asyncio.Semaphore(8)
    session_secret = _load_or_create_session_secret(cfg.session_secret_file)
    queue_manager = QueueManager(cfg, ytdlp_manager, cookie_manager, probe_cache=probe_cache)
    queue_holder["qm"] = queue_manager
    cleanup_worker = CleanupWorker(cfg, queue_manager, cookie_manager)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.ensure_directories()
        cleanup_worker.startup_sweep()
        await ytdlp_manager.initialize()
        ytdlp_manager.start_scheduler()
        cleanup_worker.start()

        # Close open SSE streams immediately on SIGTERM/SIGINT so Uvicorn does not stall
        # waiting for infinite event streams before reaching lifespan shutdown.
        loop = asyncio.get_running_loop()
        previous_signal_handlers: dict[int, object] = {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                prev = signal.getsignal(sig)
                if callable(prev):
                    def _make_handler(prev_handler):
                        def _on_exit_signal(signum, frame):
                            try:
                                loop.call_soon_threadsafe(queue_manager.close_sse_streams)
                            except RuntimeError:
                                pass
                            prev_handler(signum, frame)

                        return _on_exit_signal

                    signal.signal(sig, _make_handler(prev))
                    previous_signal_handlers[sig] = prev
        try:
            yield
        finally:
            for sig, prev in previous_signal_handlers.items():
                try:
                    signal.signal(sig, prev)
                except Exception:
                    pass
            queue_manager.close_sse_streams()
            await cleanup_worker.stop()
            await ytdlp_manager.stop_scheduler()
            await queue_manager.shutdown()

    application = FastAPI(title="yt-dlp Web", lifespan=lifespan)

    # Expose services on app.state for testing and introspection
    application.state.config = cfg
    application.state.settings_store = settings_store
    application.state.cookie_manager = cookie_manager
    application.state.ytdlp_manager = ytdlp_manager
    application.state.probe_cache = probe_cache
    application.state.queue_manager = queue_manager
    application.state.cleanup_worker = cleanup_worker

    @application.middleware("http")
    async def session_cookie_middleware(request: Request, call_next):
        if request.method in STATE_CHANGING_METHODS and not _is_same_origin(request):
            return JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)

        raw_sid = request.cookies.get(SESSION_COOKIE_NAME, "")
        verified_sid = _verify_session_cookie(raw_sid, session_secret)
        is_new = verified_sid is None
        session_id = str(uuid.uuid4()) if is_new else verified_sid
        request.state.session_id = session_id

        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        if is_new:
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=_sign_session_id(session_id, session_secret),
                max_age=SESSION_MAX_AGE,
                httponly=True,
                secure=(request.url.scheme == "https"),
                samesite="lax",
                path="/",
            )
        return response

    application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @application.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return FileResponse(
            STATIC_DIR / "favicon.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @application.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "ytdlp_version": settings_store.get().ytdlp_version,
            "ytdlp_channel": settings_store.get().ytdlp_channel,
        }

    # ── SSE Stream ────────────────────────────────────────────────────────

    @application.get("/api/events")
    async def events(request: Request):
        session_id: str = request.state.session_id
        if queue_manager.shutting_down:
            return Response(status_code=503, headers={"Retry-After": "2"})
        try:
            sub_queue = queue_manager.subscribe(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc

        async def _event_stream() -> AsyncIterator[str]:
            try:
                if queue_manager.shutting_down:
                    return
                snapshot = {
                    **queue_manager.get_session_snapshot(session_id),
                    "settings": ytdlp_manager.get_status(),
                }
                yield f"event: snapshot\ndata: {json.dumps(snapshot)}\n\n"

                while not queue_manager.shutting_down:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(sub_queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        if queue_manager.shutting_down:
                            break
                        yield ": ping\n\n"
                        continue
                    if msg is None:
                        break
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
            except asyncio.CancelledError:
                raise
            finally:
                queue_manager.unsubscribe(session_id, sub_queue)

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @application.post("/api/session/cleanup-ephemeral")
    async def cleanup_ephemeral(request: Request):
        session_id: str = request.state.session_id
        removed = await queue_manager.cleanup_ephemeral_for_session(session_id)
        return {"removed": removed}

    # ── Probe & Thumbnail Proxy ───────────────────────────────────────────

    @application.post("/api/probe")
    async def probe(request: Request, body: ProbeRequest):
        session_id: str = request.state.session_id
        try:
            result = await probe_url(
                ytdlp=ytdlp_manager,
                cookie_manager=cookie_manager,
                tmp_root=cfg.tmp_dir,
                session_id=session_id,
                url=body.url,
                force_single=body.force_single,
                probe_cache=probe_cache,
                allow_private_urls=cfg.allow_private_urls,
                semaphore=probe_semaphore,
            )
            return result
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Probing the URL timed out. You can still start the download directly.") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/api/thumbnail")
    async def thumbnail_proxy(url: str = Query(..., min_length=8, max_length=2048)):
        try:
            async with thumbnail_semaphore:
                data, content_type = await asyncio.to_thread(_fetch_public_image, url)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=data,
            media_type=content_type,
            headers={
                "Cache-Control": "public, max-age=3600",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    # ── Queue & Download Endpoints ────────────────────────────────────────

    @application.get("/api/queue")
    async def get_queue(request: Request):
        return queue_manager.get_session_snapshot(request.state.session_id)

    @application.post("/api/downloads")
    async def create_download(request: Request, body: CreateDownloadRequest):
        try:
            result = await queue_manager.enqueue(request.state.session_id, body)
            return JSONResponse(result, status_code=201)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/downloads/{job_id}/cancel")
    async def cancel_download(request: Request, job_id: str):
        job = await queue_manager.cancel_job(request.state.session_id, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Download not found.")
        return job.to_dict()

    @application.post("/api/downloads/{job_id}/stop-save")
    async def stop_and_save_download(request: Request, job_id: str):
        try:
            job = await queue_manager.stop_and_save_job(request.state.session_id, job_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not job:
            raise HTTPException(status_code=404, detail="Download not found.")
        return job.to_dict()

    @application.post("/api/downloads/{job_id}/resume")
    async def resume_download(request: Request, job_id: str):
        try:
            job = await queue_manager.resume_job(request.state.session_id, job_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not job:
            raise HTTPException(status_code=404, detail="Download not found.")
        return job.to_dict()

    @application.post("/api/downloads/{job_id}/transcode")
    async def transcode_download(request: Request, job_id: str, body: TranscodeRequest):
        try:
            job = await queue_manager.request_post_transcode(request.state.session_id, job_id, body.preset)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not job:
            raise HTTPException(status_code=404, detail="Download not found.")
        return job.to_dict()

    @application.post("/api/downloads/{job_id}/clip")
    async def clip_download(request: Request, job_id: str, body: ClipJobRequest):
        try:
            clip_job = await queue_manager.create_clip_from_job(request.state.session_id, job_id, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not clip_job:
            raise HTTPException(status_code=404, detail="Download not found.")
        return JSONResponse(clip_job.to_dict(), status_code=201)

    @application.delete("/api/downloads/{job_id}")
    async def dismiss_download(request: Request, job_id: str):
        try:
            ok = await queue_manager.dismiss_job(request.state.session_id, job_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail="Download not found.")
        return {"deleted": True, "id": job_id}

    @application.api_route("/api/downloads/{job_id}/file", methods=["GET", "HEAD"])
    async def download_file(
        request: Request,
        job_id: str,
        variant: str = Query(default="current", pattern="^(current|original)$"),
    ):
        job = queue_manager.get_job(request.state.session_id, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Download not found or expired.")
        if job.status not in {"ready", "downloaded"}:
            raise HTTPException(status_code=409, detail="Download is not ready.")

        target_name = job.original_filename if (variant == "original" and job.original_filename) else job.filename
        if not target_name:
            raise HTTPException(status_code=409, detail="Download file is not available.")

        filepath = queue_manager.job_dir(job.id) / target_name
        if not filepath.is_file():
            raise HTTPException(status_code=410, detail="File has already been removed or expired.")

        def _on_start() -> None:
            job.active_transfers += 1

        async def _on_finish(completed_full: bool) -> None:
            job.active_transfers = max(0, job.active_transfers - 1)
            if completed_full and job.active_transfers == 0:
                await queue_manager.mark_downloaded(job)

        return await stream_file_response(
            request=request,
            filepath=filepath,
            download_name=target_name,
            on_start=_on_start,
            on_finish=_on_finish,
        )

    # ── Playlist Group Endpoints ──────────────────────────────────────────

    @application.get("/api/playlists/{group_id}/zip")
    async def download_playlist_zip(request: Request, group_id: str):
        session_id: str = request.state.session_id
        group = queue_manager.get_playlist_group(session_id, group_id)
        if not group:
            raise HTTPException(status_code=404, detail="Playlist not found.")

        ready_jobs = queue_manager.get_playlist_downloadable_jobs(session_id, group_id)
        files: list[tuple[Path, str]] = []
        included_jobs = []
        for job in ready_jobs:
            assert job.filename is not None
            fp = queue_manager.job_dir(job.id) / job.filename
            if fp.is_file():
                files.append((fp, job.filename))
                included_jobs.append(job)

        if not files:
            raise HTTPException(status_code=409, detail="No ready files available in this playlist yet.")

        safe_title = "".join(ch if ch.isalnum() or ch in " -_()" else "_" for ch in group.title).strip() or "playlist"
        zip_name = f"{safe_title[:80]}.zip"

        def _on_start() -> None:
            for j in included_jobs:
                j.active_transfers += 1

        async def _on_finish(completed: bool) -> None:
            for j in included_jobs:
                j.active_transfers = max(0, j.active_transfers - 1)
                if completed and j.active_transfers == 0:
                    await queue_manager.mark_downloaded(j)

        return await stream_playlist_zip_response(
            zip_filename=zip_name,
            files=files,
            on_start=_on_start,
            on_finish=_on_finish,
        )

    @application.post("/api/playlists/{group_id}/cancel")
    async def cancel_playlist(request: Request, group_id: str):
        count = await queue_manager.cancel_playlist_group(request.state.session_id, group_id)
        return {"cancelled": count}

    @application.delete("/api/playlists/{group_id}")
    async def dismiss_playlist(request: Request, group_id: str):
        count = await queue_manager.dismiss_playlist_group(request.state.session_id, group_id)
        return {"dismissed": count}

    # ── Server Settings & yt-dlp Auto-Updater ─────────────────────────────

    @application.get("/api/settings")
    async def get_settings():
        return ytdlp_manager.get_status()

    @application.patch("/api/settings")
    async def update_settings(body: UpdateSettingsRequest):
        if not cfg.allow_settings_update:
            raise HTTPException(
                status_code=403,
                detail="Settings updates are disabled by server configuration (ALLOW_SETTINGS_UPDATE=false).",
            )
        started, status = ytdlp_manager.start_background_update(
            channel=body.ytdlp_channel,
            reason=f"channel switch ({body.ytdlp_channel})",
        )
        if not started:
            raise HTTPException(status_code=409, detail="A yt-dlp update is already in progress.")
        return status

    @application.post("/api/settings/update-now")
    async def trigger_ytdlp_update():
        if not cfg.allow_settings_update:
            raise HTTPException(
                status_code=403,
                detail="Settings updates are disabled by server configuration (ALLOW_SETTINGS_UPDATE=false).",
            )
        started, status = ytdlp_manager.start_background_update(reason="manual")
        if not started:
            raise HTTPException(status_code=409, detail="A yt-dlp update is already in progress.")
        return status

    # ── Hybrid Cookies Endpoints ──────────────────────────────────────────

    @application.get("/api/cookies")
    async def list_cookies(request: Request):
        return cookie_manager.list_cookies(request.state.session_id)

    @application.post("/api/cookies/upload")
    async def upload_cookies(request: Request, files: list[UploadFile] = File(...)):
        if len(files) > MAX_COOKIE_UPLOAD_FILES:
            raise HTTPException(
                status_code=400,
                detail=f"Too many files uploaded at once (max {MAX_COOKIE_UPLOAD_FILES}).",
            )
        session_id: str = request.state.session_id
        saved = []
        for upload in files:
            raw = await upload.read(MAX_COOKIE_FILE_BYTES + 1)
            try:
                info = cookie_manager.save_private_cookie(session_id, upload.filename or "cookies.txt", raw)
                saved.append(info.to_dict())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"{upload.filename or 'file'}: {exc}") from exc
        probe_cache.evict_session(session_id)
        return {"uploaded": saved, "cookies": cookie_manager.list_cookies(session_id)}

    @application.patch("/api/cookies/{cookie_id:path}")
    async def toggle_cookie(request: Request, cookie_id: str, body: CookieToggleRequest):
        try:
            ok = cookie_manager.set_cookie_enabled(request.state.session_id, cookie_id, body.enabled)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail="Cookie file not found.")
        probe_cache.evict_session(request.state.session_id)
        return cookie_manager.list_cookies(request.state.session_id)

    @application.delete("/api/cookies/{filename}")
    async def delete_cookie(request: Request, filename: str):
        try:
            ok = cookie_manager.delete_private_cookie(request.state.session_id, filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail="Private cookie file not found.")
        probe_cache.evict_session(request.state.session_id)
        return cookie_manager.list_cookies(request.state.session_id)

    return application

