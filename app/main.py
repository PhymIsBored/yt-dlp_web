from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import signal
import socket
import threading
import urllib.request
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import urlparse

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.cleanup import CleanupWorker
from app.config import AppConfig, SettingsStore, is_valid_http_url, load_config
from app.cookies import UUID_RE, CookieManager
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
STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger(__name__)


def _is_public_url(url: str) -> bool:
    if not is_valid_http_url(url):
        return False
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def _fetch_public_image(url: str) -> tuple[bytes, str]:
    if not _is_public_url(url):
        raise ValueError("Disallowed thumbnail URL.")

    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not _is_public_url(newurl):
                raise ValueError("Disallowed thumbnail redirect.")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; yt-dlp-web/2.0)"},
    )
    with opener.open(req, timeout=8) as resp:
        content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if not content_type.startswith("image/"):
            raise ValueError("URL did not return an image.")
        data = resp.read(MAX_THUMBNAIL_BYTES + 1)
        if len(data) > MAX_THUMBNAIL_BYTES:
            raise ValueError("Thumbnail exceeds size limit.")
        return data, content_type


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
    application.state.queue_manager = queue_manager
    application.state.cleanup_worker = cleanup_worker

    @application.middleware("http")
    async def session_cookie_middleware(request: Request, call_next):
        raw_sid = request.cookies.get(SESSION_COOKIE_NAME, "")
        is_new = not (isinstance(raw_sid, str) and UUID_RE.fullmatch(raw_sid) is not None)
        session_id = str(uuid.uuid4()) if is_new else raw_sid
        request.state.session_id = session_id

        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        if is_new:
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=session_id,
                max_age=SESSION_MAX_AGE,
                httponly=True,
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
        sub_queue = queue_manager.subscribe(session_id)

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
            data, content_type = await asyncio.to_thread(_fetch_public_image, url)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=data,
            media_type=content_type,
            headers={"Cache-Control": "public, max-age=3600"},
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
        job = await queue_manager.resume_job(request.state.session_id, job_id)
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
        settings_store.update(ytdlp_channel=body.ytdlp_channel)
        asyncio.create_task(
            ytdlp_manager.set_channel_and_update(body.ytdlp_channel),
            name="ytdlp-channel-switch",
        )
        return ytdlp_manager.get_status()

    @application.post("/api/settings/update-now")
    async def trigger_ytdlp_update():
        asyncio.create_task(
            ytdlp_manager.update_now(reason="manual"),
            name="ytdlp-manual-update",
        )
        return ytdlp_manager.get_status()

    # ── Hybrid Cookies Endpoints ──────────────────────────────────────────

    @application.get("/api/cookies")
    async def list_cookies(request: Request):
        return cookie_manager.list_cookies(request.state.session_id)

    @application.post("/api/cookies/upload")
    async def upload_cookies(request: Request, files: list[UploadFile] = File(...)):
        session_id: str = request.state.session_id
        saved = []
        for upload in files:
            raw = await upload.read()
            try:
                info = cookie_manager.save_private_cookie(session_id, upload.filename or "cookies.txt", raw)
                saved.append(info.to_dict())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"{upload.filename or 'file'}: {exc}") from exc
        return {"uploaded": saved, "cookies": cookie_manager.list_cookies(session_id)}

    @application.patch("/api/cookies/{cookie_id:path}")
    async def toggle_cookie(request: Request, cookie_id: str, body: CookieToggleRequest):
        try:
            ok = cookie_manager.set_cookie_enabled(request.state.session_id, cookie_id, body.enabled)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail="Cookie file not found.")
        return cookie_manager.list_cookies(request.state.session_id)

    @application.delete("/api/cookies/{filename}")
    async def delete_cookie(request: Request, filename: str):
        try:
            ok = cookie_manager.delete_private_cookie(request.state.session_id, filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail="Private cookie file not found.")
        return cookie_manager.list_cookies(request.state.session_id)

    return application

