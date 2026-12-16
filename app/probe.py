from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from asyncio import to_thread
from collections import OrderedDict
from contextlib import nullcontext, suppress
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.config import (
    ThumbnailSigner,
    cancel_tasks,
    normalize_site_key,
    parse_http_url,
    parse_positive_float,
    run_subprocess,
    sanitize_error_text,
    sanitize_thumbnail,
    validate_url_target_async,
)
from app.ytdlp_manager import (
    IMPERSONATE_FALLBACK_TARGET,
    YtdlpManager,
    should_retry_with_impersonate,
)

PROBE_TIMEOUT_SECONDS = 35
MAX_PROBE_STDOUT_BYTES = 16 * 1024 * 1024
MAX_PROBE_STDERR_BYTES = 256 * 1024
MAX_PROBE_PLAYLIST_ENTRIES = 1000
STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)


class ProbeInfoCache:
    def __init__(
        self,
        ttl_seconds: int = 600,
        max_items: int = 100,
        max_entry_bytes: int = 2 * 1024 * 1024,
        max_total_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_items = max_items
        self._max_entry = max_entry_bytes
        self._max_total = max_total_bytes
        self._next_id, self.total_bytes, self._by_key, self._recs = 1, 0, {}, OrderedDict()

    def _drop(self, rec) -> None:
        if self._recs.pop(rec[0], None) is not None:
            self.total_bytes = max(0, self.total_bytes - len(rec[3]))
        for k in rec[5]:
            if self._by_key.get(k) is rec:
                del self._by_key[k]

    def put(self, sid: str, url: str, info: dict) -> None:
        if (
            info.get("is_live")
            or info.get("live_status") == "is_live"
            or info.get("_type") == "playlist"
            or (not info.get("formats") and not info.get("url"))
        ):
            return
        if len(payload := json.dumps(info, separators=(",", ":")).encode("utf-8")) > self._max_entry:
            return
        now = time.monotonic()
        for r in [r for r in self._recs.values() if now > r[4]]:
            self._drop(r)
        raw_c = info.get("webpage_url")
        canonical = raw_c.strip() if isinstance(raw_c, str) and raw_c.strip() else None
        keys = {(sid, url.strip()), *([(sid, canonical)] if canonical else [])}
        for k in keys:
            if (old := self._by_key.get(k)) is not None:
                self._drop(old)
        rid, self._next_id = self._next_id, self._next_id + 1
        rec = (rid, sid, canonical, payload, now + self._ttl, keys)
        self._recs[rid], self.total_bytes = rec, self.total_bytes + len(payload)
        for k in keys:
            self._by_key[k] = rec
        while self._recs and (len(self._recs) > self._max_items or self.total_bytes > self._max_total):
            self._drop(next(iter(self._recs.values())))

    def get_raw_json(self, sid: str, url: str) -> bytes | None:
        if (rec := self._by_key.get((sid, url.strip()))) is None:
            return None
        if time.monotonic() > rec[4]:
            self._drop(rec)
            return None
        self._recs.move_to_end(rec[0])
        return rec[3]

    def get(self, sid: str, url: str) -> dict | None:
        return json.loads(raw.decode("utf-8")) if (raw := self.get_raw_json(sid, url)) is not None else None

    def evict(self, sid: str, url: str) -> None:
        clean = url.strip()
        rec = self._by_key.get((sid, clean))
        targets = {clean, *([rec[2]] if rec and rec[2] else [])}
        if rec:
            self._drop(rec)
        for r in [r for r in self._recs.values() if r[1] == sid and r[2] in targets]:
            self._drop(r)

    def evict_session(self, sid: str) -> None:
        for r in [r for r in self._recs.values() if r[1] == sid]:
            self._drop(r)


def _looks_like_video_in_playlist(url: str) -> bool:
    with suppress(ValueError):
        p = urlparse(url)
        qs = parse_qs(p.query)
        return bool(
            qs.get("list") and (qs.get("v") or ((p.hostname or "").lower() == "youtu.be" and p.path.strip("/")))
        )
    return False


def _est(fmt: dict, dur: float | None) -> int | None:
    if sz := parse_positive_float(fmt.get("filesize") or fmt.get("filesize_approx")):
        return int(sz)
    return int(tbr * 125 * dur) if dur and (tbr := parse_positive_float(fmt.get("tbr"))) else None


def _extract_resolutions(info: dict) -> tuple[list[dict], int | None]:
    fmts, dur = info.get("formats") or [], parse_positive_float(info.get("duration"))
    audio = [f for f in fmts if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
    best_a = max(reversed(audio), key=lambda f: float(f.get("abr") or f.get("tbr") or 0), default=None)
    best_a_sz, by_h = (_est(best_a, dur) if best_a else None), {}
    for fmt in fmts:
        h = fmt.get("height")
        if not isinstance(h, int) or isinstance(h, bool) or h < 144 or fmt.get("vcodec") == "none":
            continue
        snap = next((s for s in STANDARD_HEIGHTS if abs(h - s) <= 4), h)
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0)
        if snap in by_h and tbr <= by_h[snap][0]:
            continue
        sz = _est(fmt, dur)
        if sz is not None and best_a_sz is not None and fmt.get("acodec") in (None, "none"):
            sz += best_a_sz
        fps = parse_positive_float(fmt.get("fps"))
        by_h[snap] = (
            tbr,
            {
                "height": snap,
                "label": f"{snap}p{' (4K)' if snap >= 2160 else ' (2K)' if snap >= 1440 else ''}",
                "fps": int(round(fps)) if fps and fps > 30 else None,
                "estimated_size": sz,
            },
        )
    return [e for _, e in sorted(by_h.values(), key=lambda x: x[1]["height"], reverse=True)], best_a_sz


def _pick_thumb(info: dict) -> str | None:
    thumbs = info.get("thumbnails") if isinstance(info.get("thumbnails"), list) else ()
    return sanitize_thumbnail(info.get("thumbnail")) or next(
        (t for x in reversed(thumbs) if isinstance(x, dict) and (t := sanitize_thumbnail(x.get("url")))), None
    )


def _sign(sid: str | None, signer: ThumbnailSigner | None, thumb: str | None) -> str | None:
    return signer.register_and_sign(sid, thumb) if signer and sid and thumb else None


def _normalize_single_video(
    info: dict, url: str, *, session_id: str | None = None, thumbnail_signer: ThumbnailSigner | None = None
) -> dict:
    res, best_a = _extract_resolutions(info)
    ls = info.get("live_status")
    th = _pick_thumb(info)
    canon = info.get("webpage_url") or url
    return {
        "url": canon,
        "title": info.get("title") or url,
        "uploader": info.get("uploader") or info.get("channel") or info.get("extractor_key"),
        "thumbnail": th,
        "thumbnail_proxy": _sign(session_id, thumbnail_signer, th),
        "duration": parse_positive_float(info.get("duration")),
        "site_key": normalize_site_key(canon),
        "is_live": bool(info.get("is_live") or ls == "is_live"),
        "live_status": ls,
        "resolutions": res,
        "best_audio_size": best_a,
        "best_video_size": res[0]["estimated_size"] if res else None,
    }


def _normalize_playlist_entries(
    info: dict, *, session_id: str | None = None, thumbnail_signer: ThumbnailSigner | None = None
) -> list[dict]:
    out = []
    for idx, e in enumerate(info.get("entries") or [], 1):
        if len(out) >= MAX_PROBE_PLAYLIST_ENTRIES:
            break
        if not isinstance(e, dict) or not isinstance(eu := e.get("webpage_url") or e.get("url"), str) or not eu:
            continue
        if not eu.startswith(("http://", "https://")):
            if "youtube" not in (e.get("ie_key") or info.get("extractor_key") or "").lower():
                continue
            eu = f"https://www.youtube.com/watch?v={eu}"
        if not parse_http_url(eu):
            continue
        th, dur = _pick_thumb(e), e.get("duration")
        out.append(
            {
                "index": idx,
                "url": eu,
                "title": e.get("title") or f"Video {idx}",
                "thumbnail": th,
                "thumbnail_proxy": _sign(session_id, thumbnail_signer, th),
                "duration": dur if isinstance(dur, (int, float)) and not isinstance(dur, bool) else None,
            }
        )
    return out


async def _run_json(
    ytdlp: YtdlpManager,
    url: str,
    cpath: Path | None,
    flat: bool,
    no_pl: bool,
    proxy,
    deadline: float,
    imp: str | None = None,
) -> dict:
    if (rem := deadline - time.monotonic()) <= 0.5:
        raise TimeoutError()
    purl = proxy.proxy_url if proxy else None
    with ytdlp.acquire_command_prefix() as prefix:
        cmd = [
            *prefix,
            "--dump-single-json",
            "--no-warnings",
            "--skip-download",
            "--ignore-errors",
            *(("--flat-playlist",) if flat else ()),
            *(("--no-playlist",) if no_pl else ()),
            *(("--impersonate", imp) if imp else ()),
            *(("--cookies", str(cpath)) if cpath else ()),
            *(("--proxy", purl) if purl else ()),
            "--",
            url,
        ]
        rc, stdout, stderr = await run_subprocess(
            cmd,
            rem,
            max_stdout=MAX_PROBE_STDOUT_BYTES,
            max_stderr=MAX_PROBE_STDERR_BYTES,
            strict_stdout=True,
            env=proxy.subprocess_env() if proxy else None,
        )
    stdout, stderr = stdout.strip(), stderr.strip()
    for line in reversed(stdout.splitlines()):
        if (cleaned := line.strip()).startswith("{"):
            with suppress(json.JSONDecodeError):
                if isinstance(parsed := json.loads(cleaned), dict):
                    return parsed
    err = (
        stderr.splitlines()[-1]
        if stderr
        else (f"yt-dlp probe failed (exit {rc})" if not stdout else "Could not parse probe response from yt-dlp.")
    )
    if (
        imp is None
        and ytdlp.has_impersonate_support()
        and should_retry_with_impersonate(stderr or err)
        and deadline - time.monotonic() > 2.0
    ):
        return await _run_json(ytdlp, url, cpath, flat, no_pl, proxy, deadline, IMPERSONATE_FALLBACK_TARGET)
    raise RuntimeError(sanitize_error_text(err, extra_redactions=(proxy.token,) if proxy else ()))


async def probe_url(
    ytdlp,
    cookie_manager,
    tmp_root: Path,
    session_id: str,
    url: str,
    force_single: bool = False,
    probe_cache: ProbeInfoCache | None = None,
    allow_private_urls: bool = False,
    semaphore=None,
    egress_proxy=None,
    thumbnail_signer=None,
) -> dict:
    url, proxy = url.strip(), None if allow_private_urls else egress_proxy
    await validate_url_target_async(url, allow_private=allow_private_urls)

    def _pl_obj(info: dict, single: dict | None, use_it: bool):
        if not (entries := _normalize_playlist_entries(info, session_id=session_id, thumbnail_signer=thumbnail_signer)):
            return None
        th = (
            (_pick_thumb(info) if use_it else None)
            or entries[0]["thumbnail"]
            or (single["thumbnail"] if single else None)
        )
        tp = (
            (_sign(session_id, thumbnail_signer, th) if use_it else None)
            or entries[0]["thumbnail_proxy"]
            or (single["thumbnail_proxy"] if single else None)
        )
        return {
            "title": info.get("title") or "Playlist",
            "count": len(entries),
            "total_count": max(len(info.get("entries") or ()), len(entries)),
            "thumbnail": th,
            "thumbnail_proxy": tp,
            "entries": entries,
        }

    async with semaphore or nullcontext():
        deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
        tdir = Path(await to_thread(tempfile.mkdtemp, prefix="probe-", dir=str(tmp_root)))
        try:
            cpath = await to_thread(cookie_manager.build_job_cookie_file, session_id, url, tdir)
            si = None
            pi = None
            vip_err = None
            use_it = False
            if not force_single and _looks_like_video_in_playlist(url):
                ts = asyncio.create_task(_run_json(ytdlp, url, cpath, False, True, proxy, deadline))
                tp = asyncio.create_task(_run_json(ytdlp, url, cpath, True, False, proxy, deadline))
                try:
                    sr, pr = await asyncio.gather(ts, tp, return_exceptions=True)
                except BaseException:
                    await cancel_tasks(ts, tp)
                    raise
                si = sr if isinstance(sr, dict) else None
                pi = pr if isinstance(pr, dict) and pr.get("_type") == "playlist" else None
                vip_err = sr if isinstance(sr, Exception) else pr
            else:
                info = await _run_json(ytdlp, url, cpath, not force_single, force_single, proxy, deadline)
                if info.get("_type") == "playlist":
                    pi, use_it = info, True
                else:
                    si = info
            single = (
                _normalize_single_video(si, url, session_id=session_id, thumbnail_signer=thumbnail_signer)
                if si is not None
                else None
            )
            if si is not None and probe_cache is not None:
                probe_cache.put(session_id, url, si)
            pl = _pl_obj(pi, single, use_it) if pi else None
            if not single and not pl:
                if vip_err is not None and not use_it:
                    raise vip_err if isinstance(vip_err, TimeoutError) else RuntimeError(str(vip_err))
                raise RuntimeError("Playlist appears empty or inaccessible.")
            show_pl = bool(pl and (pl["count"] > 1 or not single or use_it))
            kind = ("video_in_playlist" if single else "playlist") if show_pl else "video"
            return {
                "type": kind,
                "url": url,
                "site_key": single["site_key"] if kind == "video" and single else normalize_site_key(url),
                "single": single if kind != "playlist" else None,
                "playlist": pl if show_pl else None,
                "cookies_applied": cpath is not None,
            }
        finally:
            await to_thread(shutil.rmtree, tdir, True)
