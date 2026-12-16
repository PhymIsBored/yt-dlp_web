from __future__ import annotations

import asyncio
import concurrent.futures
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
from asyncio import to_thread
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path
from urllib.parse import urljoin, urlparse

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.config import (
    AppConfig,
    SettingsStore,
    ThumbnailSigner,
    cancel_tasks,
    check,
    format_host_port,
    hmac_sig,
    load_config,
    parse_http_url,
    validate_url_target,
    write_private_file,
)
from app.cookies import (
    MAX_COOKIE_FILE_BYTES,
    MAX_COOKIE_UPLOAD_FILES,
    UUID_RE,
    CookieManager,
)
from app.egress_proxy import ValidatingEgressProxy, has_external_proxy_env
from app.models import (
    DONE_JOB_STATUSES,
    ClipJobRequest,
    CookieToggleRequest,
    CreateDownloadRequest,
    ProbeRequest,
    TranscodeRequest,
    UpdateSettingsRequest,
)
from app.probe import ProbeInfoCache, probe_url
from app.queue_manager import CleanupWorker, QueueManager
from app.streaming import stream_file_response, stream_playlist_zip_response
from app.ytdlp_manager import YtdlpManager

SESSION_COOKIE_NAME, SESSION_MAX_AGE = "ytdlp_session", 365 * 24 * 3600
MAX_THUMBNAIL_BYTES = 3 * 1024 * 1024
MAX_THUMBNAIL_REDIRECTS = 3
MAX_THUMBNAIL_IPS_PER_HOP = 3
THUMBNAIL_DEADLINE = 10.0
ALLOWED_THUMBNAIL_PORTS = frozenset({80, 443})
ALLOWED_THUMBNAIL_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"})
MAX_API_BODY_BYTES, MAX_COOKIE_UPLOAD_BODY_BYTES = 1024 * 1024, 45 * 1024 * 1024
STATIC_DIR, _THUMB_ERR = Path(__file__).resolve().parent / "static", "Unable to fetch thumbnail."
APP_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;"
    " connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


def _read_secret(path: Path) -> bytes | None:
    with suppress(OSError):
        if path.is_file() and len(raw := path.read_bytes().strip()) >= 32:
            with suppress(OSError):
                os.chmod(path, 0o600)
            return raw
    return None


def _load_secret(path: Path) -> bytes:
    if ex := _read_secret(path):
        return ex
    sec = secrets.token_hex(32).encode("ascii")
    if write_private_file(path, sec, 0o600, exclusive=True):
        return sec
    if ex := _read_secret(path):
        return ex
    write_private_file(path, sec, 0o600)
    return sec


def _verify_session(raw: str, secret: bytes) -> str | None:
    if isinstance(raw, str) and "." in raw:
        sid, sig = raw.rsplit(".", 1)
        if UUID_RE.fullmatch(sid) and len(sig) == 32 and hmac.compare_digest(sig, hmac_sig(secret, sid)):
            return sid
    return None


def _req_host(req: Request) -> tuple[str, int | None] | None:
    with suppress(ValueError):
        if raw := (req.headers.get("host") or "").strip():
            p = urlparse(f"http://{raw}")
            return (
                (p.hostname.lower(), p.port)
                if p.username is None and p.password is None and not (p.path or p.query or p.fragment) and p.hostname
                else None
            )
        if req.url.hostname:
            return req.url.hostname.lower(), req.url.port
    return None


def _same_origin(req: Request) -> bool:
    if (sf := (req.headers.get("sec-fetch-site") or "").strip().lower()) and sf not in {"same-origin", "none"}:
        return False
    if not (origin := (req.headers.get("origin") or "").strip()):
        return True
    if not (info := parse_http_url(origin)):
        return False
    sc, host, port, parsed = info
    if sc != req.url.scheme.lower() or not (hi := _req_host(req)) or host.lower() != hi[0]:
        return False
    return port == hi[1] if hi[1] is not None else (parsed.port is None or port == (443 if sc == "https" else 80))


def _magic(d: bytes, ct: str) -> bool:
    return {
        "image/jpeg": d.startswith(b"\xff\xd8\xff"),
        "image/png": d.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/gif": d.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": len(d) >= 12 and d[:4] == b"RIFF" and d[8:12] == b"WEBP",
        "image/avif": len(d) >= 12 and d[4:8] == b"ftyp" and d[8:12] in {b"avif", b"avis", b"mif1", b"msf1"},
    }.get(ct, False)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, ip: str, host: str, port: int, timeout: float, ctx: ssl.SSLContext) -> None:
        super().__init__(host, port, timeout=timeout, context=ctx)
        self._ip, self._host = ip, host

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self._host)
        except Exception:
            sock.close()
            raise


def _fetch_public_image(url: str) -> tuple[bytes, str]:
    cur = url.strip()
    ctx = ssl.create_default_context()
    dl = time.monotonic() + THUMBNAIL_DEADLINE

    def _rem(mn: float = 0.0) -> float:
        check((r := dl - time.monotonic()) > mn, _THUMB_ERR)
        return r

    for _ in range(MAX_THUMBNAIL_REDIRECTS + 1):
        _rem()
        ips, p = validate_url_target(cur, allow_private=False, allowed_ports=ALLOWED_THUMBNAIL_PORTS), urlparse(cur)
        check(p.hostname and ips, _THUMB_ERR)
        https, df = p.scheme == "https", 443 if p.scheme == "https" else 80
        port = df if p.port is None else p.port
        hdrs = {
            "Host": format_host_port(p.hostname, port, df),
            "User-Agent": "Mozilla/5.0 (compatible; yt-dlp-web/2.0)",
            "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif,*/*;q=0.1",
            "Connection": "close",
        }  # type: ignore[arg-type]
        conn = None
        for ip in ips[:MAX_THUMBNAIL_IPS_PER_HOP]:
            t = min(5.0, _rem(0.2))
            try:
                conn = (
                    _PinnedHTTPS(ip, p.hostname, port, t, ctx)
                    if https
                    else http.client.HTTPConnection(ip, port, timeout=t)
                )  # type: ignore[arg-type]
                conn.request("GET", (p.path or "/") + (f"?{p.query}" if p.query else ""), headers=hdrs)
                resp = conn.getresponse()
                break
            except (ssl.SSLError, OSError, http.client.HTTPException) as exc:
                if conn:
                    conn.close()
                    conn = None
                if isinstance(exc, ssl.SSLError):
                    raise ValueError(_THUMB_ERR) from exc
        else:
            raise ValueError(_THUMB_ERR)
        with closing(conn):
            if resp.status in {301, 302, 303, 307, 308}:
                check(loc := resp.getheader("Location"), _THUMB_ERR)
                cur = urljoin(cur, loc)
                continue
            ct = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            check(resp.status == 200 and ct in ALLOWED_THUMBNAIL_TYPES, _THUMB_ERR)
            body = bytearray()
            while True:
                r = _rem()
                if conn.sock:
                    conn.sock.settimeout(max(0.2, r))
                if not (chunk := resp.read(65536)):
                    break
                body.extend(chunk)
                check(len(body) <= MAX_THUMBNAIL_BYTES, _THUMB_ERR)
            check(_magic(payload := bytes(body), ct), _THUMB_ERR)
            return payload, ct
    raise ValueError(_THUMB_ERR)


class _TooLarge(Exception):
    pass


class _BodySizeLimitMiddleware:
    def __init__(self, app) -> None:
        self._app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self._app(scope, receive, send)
        limit = MAX_COOKIE_UPLOAD_BODY_BYTES if scope.get("path") == "/api/cookies/upload" else MAX_API_BODY_BYTES

        def err(c: int, m: str):
            return JSONResponse({"detail": m}, status_code=c)(scope, receive, send)

        for k, v in scope.get("headers") or ():
            if k.lower() == b"content-length":
                try:
                    cl = int(v.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    cl = -1
                if cl < 0:
                    return await err(400, "Invalid Content-Length header.")
                if cl > limit:
                    return await err(413, "Request payload too large.")
        received = 0
        exceeded = False
        started = False

        async def _recv():
            nonlocal received, exceeded
            msg = await receive()
            if msg["type"] == "http.request" and (received := received + len(msg.get("body", b""))) > limit:
                exceeded = True
                raise _TooLarge()
            return msg

        async def _send(msg):
            nonlocal started
            if not exceeded:
                started = started or msg["type"] == "http.response.start"
                await send(msg)

        try:
            await self._app(scope, _recv, _send)
        except Exception:
            if not exceeded:
                raise
        if exceeded and not started:
            await err(413, "Request payload too large.")


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or load_config()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO), format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )
    store = SettingsStore(cfg.settings_file, cfg.default_channel)
    cookies = CookieManager(cfg.cookies_dir, cfg.session_cookies_dir)
    qm = None

    async def _on_set(d: dict):
        if qm:
            qm._emit(None, "settings_updated", d)

    ytdlp = YtdlpManager(cfg, store, _on_set)
    pcache = ProbeInfoCache()
    psem = asyncio.Semaphore(4)
    tsem = asyncio.Semaphore(8)
    texec, secret = concurrent.futures.ThreadPoolExecutor(8, "thumb-proxy"), _load_secret(cfg.session_secret_file)
    signer = ThumbnailSigner(hmac.new(secret, b"thumbnail-signer-v1", hashlib.sha256).digest())
    proxy = None if cfg.allow_private_urls or has_external_proxy_env() else ValidatingEgressProxy()
    if not cfg.allow_private_urls and proxy is None:
        logging.getLogger(__name__).warning("External HTTP(S)_PROXY detected; built-in SSRF egress proxy disabled.")
    qm = QueueManager(cfg, ytdlp, cookies, pcache, proxy, signer)
    cw = CleanupWorker(cfg, qm, cookies)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.ensure_directories()
        await to_thread(cw.startup_sweep)
        if proxy:
            await proxy.start()
        await ytdlp.initialize()
        ytdlp.start_scheduler()
        cw.start()
        loop, prevs = asyncio.get_running_loop(), {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                if callable(p := signal.getsignal(sig)):
                    def _on_sig(sn, fr, _p=p):
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(qm.close_sse_streams)
                        _p(sn, fr)
                    signal.signal(sig, _on_sig)
                    prevs[sig] = p
        try:
            yield
        finally:
            for sig, p in prevs.items():
                with suppress(Exception):
                    signal.signal(sig, p)
            qm.close_sse_streams()
            await cw.stop()
            await ytdlp.stop_scheduler()
            await qm.shutdown()
            if proxy:
                await proxy.stop()
            texec.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="yt-dlp Web", lifespan=lifespan)
    for k, v in dict(
        config=cfg,
        settings_store=store,
        cookie_manager=cookies,
        ytdlp_manager=ytdlp,
        probe_cache=pcache,
        queue_manager=qm,
        cleanup_worker=cw,
        egress_proxy=proxy,
        thumbnail_signer=signer,
    ).items():
        setattr(app.state, k, v)

    @app.middleware("http")
    async def session_mw(req: Request, call_next):
        if cfg.allowed_hosts:
            hi = _req_host(req)
            if not (
                req.method == "GET" and req.url.path == "/api/health" and hi and hi[0] in {"127.0.0.1", "::1"}
            ) and (not hi or hi[0] not in cfg.allowed_hosts):
                return JSONResponse({"detail": "Invalid Host header."}, status_code=400)
        if req.method in {"POST", "PUT", "PATCH", "DELETE"} and not _same_origin(req):
            return JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)
        ver = _verify_session(req.cookies.get(SESSION_COOKIE_NAME, ""), secret)
        sid = ver or str(uuid.uuid4())
        req.state.session_id, req.state.has_valid_session = sid, ver is not None
        resp = await call_next(req)
        if req.url.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"
        for hk, hv in (
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
            ("Content-Security-Policy", APP_CSP),
        ):
            resp.headers.setdefault(hk, hv)
        if ver is None:
            resp.set_cookie(
                SESSION_COOKIE_NAME,
                f"{sid}.{hmac_sig(secret, sid)}",
                max_age=SESSION_MAX_AGE,
                httponly=True,
                secure=req.url.scheme == "https",
                samesite="lax",
                path="/",
            )
        return resp

    app.add_middleware(_BodySizeLimitMiddleware)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _hc(cond, code: int, msg: str):
        if not cond:
            raise HTTPException(code, msg)

    async def _act(coro, status: int = 409):
        try:
            res = await coro
        except ValueError as exc:
            raise HTTPException(status, str(exc)) from exc
        _hc(res, 404, "Download not found.")
        return res.to_dict() if hasattr(res, "to_dict") else res

    def _hooks(jobs, msg: str):
        def _start():
            if any(j.id not in qm._jobs or j.status not in DONE_JOB_STATUSES for j in jobs):
                raise FileNotFoundError(msg)
            for j in jobs:
                j.active_transfers += 1

        async def _fin(done: bool):
            for j in jobs:
                j.active_transfers = max(0, j.active_transfers - 1)
            for j in [j for j in jobs if done and j.active_transfers == 0]:
                await qm.mark_downloaded(j)

        return _start, _fin

    def _upd(reason: str, ch=None):
        _hc(
            cfg.allow_settings_update,
            403,
            "Settings updates are disabled by server configuration (ALLOW_SETTINGS_UPDATE=false).",
        )
        ok, st = ytdlp.start_background_update(channel=ch, reason=reason)
        _hc(ok, 409, "A yt-dlp update is already in progress.")
        return st

    async def _mut_ck(req: Request, nf: str, fn, *args):
        sid = req.state.session_id
        try:
            ok = await to_thread(fn, sid, *args)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        _hc(ok, 404, nf)
        pcache.evict_session(sid)
        return await to_thread(cookies.list_cookies, sid)

    def _reg(p: str, m: str, fn, schema: bool = True):
        async def ep():
            return fn()
        app.add_api_route(p, ep, methods=[m], include_in_schema=schema)

    fav = {"media_type": "image/svg+xml", "headers": {"Cache-Control": "public, max-age=86400"}}
    _reg("/", "GET", lambda: FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"}), False)
    _reg("/favicon.ico", "GET", lambda: FileResponse(STATIC_DIR / "favicon.svg", **fav), False)
    _reg(
        "/api/health",
        "GET",
        lambda: {"status": "ok", "ytdlp_version": (s := store.get()).ytdlp_version, "ytdlp_channel": s.ytdlp_channel},
    )
    _reg("/api/settings", "GET", ytdlp.get_status)
    _reg("/api/settings/update-now", "POST", lambda: _upd("manual"))

    def _reg_job(p: str, m: str, fn, xf=None):
        async def ep(req: Request, job_id: str):
            res = await _act(fn(req.state.session_id, job_id))
            return xf(job_id) if xf else res

        app.add_api_route(p, ep, methods=[m])

    for p, m, fn, xf in (
        ("/api/downloads/{job_id}/cancel", "POST", qm.cancel_job, None),
        ("/api/downloads/{job_id}/stop-save", "POST", qm.stop_and_save_job, None),
        ("/api/downloads/{job_id}/resume", "POST", qm.resume_job, None),
        ("/api/downloads/{job_id}", "DELETE", qm.dismiss_job, lambda j: {"deleted": True, "id": j}),
    ):
        _reg_job(p, m, fn, xf)

    def _reg_pl(p: str, m: str, fn, k: str):
        async def ep(req: Request, group_id: str):
            return {k: await fn(req.state.session_id, group_id)}

        app.add_api_route(p, ep, methods=[m])

    _reg_pl("/api/playlists/{group_id}/cancel", "POST", qm.cancel_playlist_group, "cancelled")
    _reg_pl("/api/playlists/{group_id}", "DELETE", qm.dismiss_playlist_group, "dismissed")

    @app.get("/api/events")
    async def events(req: Request):
        sid = req.state.session_id
        if qm.shutting_down:
            return Response(status_code=503, headers={"Retry-After": "2"})
        try:
            sq = qm.subscribe(sid)
        except ValueError as exc:
            raise HTTPException(429, str(exc)) from exc

        async def _stream():
            try:
                if qm.shutting_down:
                    return
                snap = {**qm.get_session_snapshot(sid), "settings": ytdlp.get_status()}
                yield f"event: snapshot\ndata: {json.dumps(snap)}\n\n"
                while not qm.shutting_down and not await req.is_disconnected():
                    try:
                        if (msg := await asyncio.wait_for(sq.get(), 15.0)) is None:
                            break
                        yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
                    except TimeoutError:
                        if qm.shutting_down:
                            break
                        yield ": ping\n\n"
            finally:
                qm.unsubscribe(sid, sq)

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/probe")
    async def probe(req: Request, body: ProbeRequest):
        pt = asyncio.create_task(
            probe_url(
                ytdlp,
                cookies,
                cfg.tmp_dir,
                req.state.session_id,
                body.url,
                body.force_single,
                pcache,
                cfg.allow_private_urls,
                psem,
                proxy,
                signer,
            )
        )

        async def _watch():
            while not pt.done() and not await req.is_disconnected():
                await asyncio.sleep(0.25)
            pt.cancel()

        wt = asyncio.create_task(_watch())
        try:
            return await pt
        except asyncio.CancelledError:
            return Response(status_code=499)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(504, "Probing the URL timed out. You can still start the download directly.") from exc
        except RuntimeError as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            await cancel_tasks(wt, pt)

    @app.get("/api/thumbnail")
    async def thumbnail_proxy(
        req: Request,
        url: str = Query(..., min_length=8, max_length=2048),
        exp: int | None = None,
        sig: str | None = None,
    ):
        _hc(
            req.state.has_valid_session
            and exp is not None
            and sig
            and signer.verify(req.state.session_id, url, exp, sig),
            403,
            "Invalid or expired thumbnail signature.",
        )
        try:
            async with tsem:
                data, ct = await asyncio.get_running_loop().run_in_executor(texec, _fetch_public_image, url)
        except Exception as exc:
            raise HTTPException(400, _THUMB_ERR) from exc
        return Response(
            data,
            media_type=ct,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    @app.get("/api/queue")
    async def get_queue(req: Request):
        return qm.get_session_snapshot(req.state.session_id)

    @app.post("/api/session/cleanup-ephemeral")
    async def cleanup_ephemeral(req: Request, include_failed: bool = False):
        return {"removed": await qm.cleanup_ephemeral_for_session(req.state.session_id, include_failed=include_failed)}

    @app.post("/api/downloads")
    async def create_download(req: Request, body: CreateDownloadRequest):
        return JSONResponse(await _act(qm.enqueue(req.state.session_id, body), 400), status_code=201)

    @app.post("/api/downloads/{job_id}/transcode")
    async def transcode_dl(req: Request, job_id: str, body: TranscodeRequest):
        return await _act(qm.request_post_transcode(req.state.session_id, job_id, body.preset))

    @app.post("/api/downloads/{job_id}/clip")
    async def clip_dl(req: Request, job_id: str, body: ClipJobRequest):
        return JSONResponse(
            await _act(qm.create_clip_from_job(req.state.session_id, job_id, body), 400), status_code=201
        )

    @app.patch("/api/settings")
    async def update_settings(body: UpdateSettingsRequest):
        return _upd(f"channel switch ({body.ytdlp_channel})", body.ytdlp_channel)

    @app.get("/api/cookies")
    async def list_cookies(req: Request):
        return await to_thread(cookies.list_cookies, req.state.session_id)

    @app.patch("/api/cookies/{cookie_id:path}")
    async def toggle_cookie(req: Request, cookie_id: str, body: CookieToggleRequest):
        return await _mut_ck(req, "Cookie file not found.", cookies.set_cookie_enabled, cookie_id, body.enabled)

    @app.delete("/api/cookies/{filename}")
    async def delete_cookie(req: Request, filename: str):
        return await _mut_ck(req, "Private cookie file not found.", cookies.delete_private_cookie, filename)

    @app.api_route("/api/downloads/{job_id}/file", methods=["GET", "HEAD"])
    async def download_file(
        req: Request, job_id: str, variant: str = Query(default="current", pattern="^(current|original)$")
    ):
        _hc(j := qm.get_job(req.state.session_id, job_id), 404, "Download not found or expired.")
        _hc(j.status in DONE_JOB_STATUSES, 409, "Download is not ready.")  # type: ignore[union-attr]
        _hc(
            name := (j.original_filename if variant == "original" and j.original_filename else j.filename),
            409,
            "Download file is not available.",
        )  # type: ignore[union-attr]
        fp = qm.job_dir(j.id) / name  # type: ignore[union-attr]
        _hc(await to_thread(fp.is_file), 410, "File has already been removed or expired.")
        try:
            return await stream_file_response(req, fp, name, *_hooks((j,), "Job is no longer available."))
        except FileNotFoundError as exc:
            raise HTTPException(410, "File has already been removed or expired.") from exc

    @app.get("/api/playlists/{group_id}/zip")
    async def download_zip(req: Request, group_id: str):
        sid = req.state.session_id
        _hc(grp := qm.get_playlist_group(sid, group_id), 404, "Playlist not found.")
        ready = qm.get_playlist_downloadable_jobs(sid, group_id)
        pairs = await to_thread(
            lambda: [
                ((qm.job_dir(j.id) / j.filename, j.filename), j)
                for j in ready
                if j.filename and (qm.job_dir(j.id) / j.filename).is_file()
            ]
        )
        _hc(pairs, 409, "No ready files available in this playlist yet.")
        safe = "".join(c if c.isalnum() or c in " -_()" else "_" for c in grp.title).strip() or "playlist"  # type: ignore[union-attr]
        return await stream_playlist_zip_response(
            f"{safe[:80]}.zip",
            [p[0] for p in pairs],
            *_hooks([p[1] for p in pairs], "One or more playlist files are no longer available."),
        )

    @app.post("/api/cookies/upload")
    async def upload_cookies(req: Request, files: list[UploadFile] = File(...)):
        _hc(
            len(files) <= MAX_COOKIE_UPLOAD_FILES,
            400,
            f"Too many files uploaded at once (max {MAX_COOKIE_UPLOAD_FILES}).",
        )
        sid, saved = req.state.session_id, []
        for up in files:
            try:
                saved.append(
                    (
                        await to_thread(
                            cookies.save_private_cookie,
                            sid,
                            up.filename or "cookies.txt",
                            await up.read(MAX_COOKIE_FILE_BYTES + 1),
                        )
                    ).to_dict()
                )
            except ValueError as exc:
                raise HTTPException(400, f"{up.filename or 'file'}: {exc}") from exc
        pcache.evict_session(sid)
        return {"uploaded": saved, "cookies": await to_thread(cookies.list_cookies, sid)}

    return app
