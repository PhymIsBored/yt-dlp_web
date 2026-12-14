from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
from collections import OrderedDict
from contextlib import nullcontext, suppress
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.config import is_valid_http_url, normalize_site_key, parse_positive_float, run_subprocess, validate_url_target
from app.cookies import CookieManager
from app.ytdlp_manager import IMPERSONATE_FALLBACK_TARGET, YtdlpManager, should_retry_with_impersonate

logger = logging.getLogger(__name__)
PROBE_TIMEOUT_SECONDS, PROBE_CACHE_TTL_SECONDS, PROBE_CACHE_MAX_ITEMS = 35, 600, 100
MAX_PROBE_STDOUT_BYTES, MAX_PROBE_STDERR_BYTES = 16 * 1024 * 1024, 256 * 1024
STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)

def _canonical_url(info: dict) -> str | None:
    return raw.strip() or None if isinstance(raw := info.get("webpage_url"), str) else None

class ProbeInfoCache:
    def __init__(self, ttl_seconds: int = PROBE_CACHE_TTL_SECONDS, max_items: int = PROBE_CACHE_MAX_ITEMS) -> None:
        self._ttl, self._max_items = ttl_seconds, max_items
        self._entries: OrderedDict[tuple[str, str], tuple[float, dict]] = OrderedDict()

    def put(self, session_id: str, url: str, info: dict) -> None:
        if info.get("is_live") or info.get("live_status") == "is_live" or info.get("_type") == "playlist":
            return
        if not (info.get("formats") or info.get("url")):
            return
        expires_at, clean = time.monotonic() + self._ttl, url.strip()
        for target in {clean, _canonical_url(info) or clean}:
            self._entries[key := (session_id, target)] = (expires_at, info)
            self._entries.move_to_end(key)
        while len(self._entries) > self._max_items:
            self._entries.popitem(last=False)

    def get(self, session_id: str, url: str) -> dict | None:
        key = (session_id, url.strip())
        if not (item := self._entries.get(key)) or time.monotonic() > item[0]:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return item[1]

    def evict(self, session_id: str, url: str) -> None:
        removed = self._entries.pop((session_id, clean := url.strip()), None)
        targets = {clean, (_canonical_url(removed[1]) if removed else None) or clean}
        for key in list(self._entries):
            if key[0] == session_id and (key[1] in targets or _canonical_url(self._entries[key][1]) in targets):
                self._entries.pop(key, None)

    def evict_session(self, session_id: str) -> None:
        for key in [k for k in self._entries if k[0] == session_id]:
            self._entries.pop(key, None)

def _looks_like_video_in_playlist(url: str) -> bool:
    with suppress(ValueError):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        is_short = (parsed.hostname or "").lower() == "youtu.be" and bool(parsed.path.strip("/"))
        return bool(qs.get("list") and (qs.get("v") or is_short))
    return False

def _estimate_format_size(fmt: dict, dur: float | None) -> int | None:
    if size := parse_positive_float(fmt.get("filesize") or fmt.get("filesize_approx")):
        return int(size)
    return int(tbr * 125 * dur) if dur and dur > 0 and (tbr := parse_positive_float(fmt.get("tbr"))) else None

def _extract_resolutions(info: dict) -> tuple[list[dict], int | None]:
    formats, duration = info.get("formats") or [], parse_positive_float(info.get("duration"))
    audio = [f for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
    best_audio = max(reversed(audio), key=lambda f: float(f.get("abr") or f.get("tbr") or 0), default=None)
    best_audio_size = _estimate_format_size(best_audio, duration) if best_audio else None
    by_height: dict[int, tuple[float, dict]] = {}
    for fmt in formats:
        if not isinstance(height := fmt.get("height"), int) or height < 144 or fmt.get("vcodec") == "none":
            continue
        snapped = next((std for std in STANDARD_HEIGHTS if abs(height - std) <= 4), height)
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0)
        if snapped in by_height and tbr <= by_height[snapped][0]:
            continue
        size = _estimate_format_size(fmt, duration)
        if size is not None and best_audio_size is not None and fmt.get("acodec") in (None, "none"):
            size += best_audio_size
        fps = parse_positive_float(fmt.get("fps"))
        tag = " (4K)" if snapped >= 2160 else (" (2K)" if snapped >= 1440 else "")
        by_height[snapped] = (tbr, {"height": snapped, "label": f"{snapped}p{tag}",
            "fps": int(round(fps)) if fps and fps > 30 else None, "estimated_size": size})
    return [item for _, (_, item) in sorted(by_height.items(), reverse=True)], best_audio_size

def _pick_thumbnail(info: dict) -> str | None:
    thumbs = info.get("thumbnails") if isinstance(info.get("thumbnails"), list) else ()
    urls = (info.get("thumbnail"), *(t.get("url") for t in reversed(thumbs) if isinstance(t, dict)))
    return next((u for u in urls if is_valid_http_url(u)), None)

def _normalize_single_video(info: dict, url: str) -> dict:
    resolutions, best_audio_size = _extract_resolutions(info)
    live_status, resolved_url = info.get("live_status"), info.get("webpage_url") or url
    return {
        "url": resolved_url, "title": info.get("title") or url, "thumbnail": _pick_thumbnail(info),
        "uploader": info.get("uploader") or info.get("channel") or info.get("extractor_key"),
        "duration": parse_positive_float(info.get("duration")), "site_key": normalize_site_key(resolved_url),
        "is_live": bool(info.get("is_live") or live_status == "is_live"), "live_status": live_status,
        "resolutions": resolutions, "best_audio_size": best_audio_size,
        "best_video_size": resolutions[0]["estimated_size"] if resolutions else None,
    }

def _normalize_playlist_entries(info: dict) -> list[dict]:
    result: list[dict] = []
    for idx, entry in enumerate(info.get("entries") or [], start=1):
        if not isinstance(entry, dict) or not (entry_url := entry.get("webpage_url") or entry.get("url")):
            continue
        if not is_valid_http_url(entry_url):
            if "youtube" not in (entry.get("ie_key") or info.get("extractor_key") or "").lower():
                continue
            entry_url = f"https://www.youtube.com/watch?v={entry_url}"
        dur = d if isinstance(d := entry.get("duration"), (int, float)) and not isinstance(d, bool) else None
        result.append({"index": idx, "url": entry_url, "title": entry.get("title") or f"Video {idx}",
                       "thumbnail": _pick_thumbnail(entry), "duration": dur})
    return result

async def _run_ytdlp_json(
    ytdlp: YtdlpManager, url: str, cookie_path: Path | None,
    flat_playlist: bool, no_playlist: bool, impersonate: str | None = None,
) -> dict:
    cmd = [*ytdlp.command_prefix(), "--dump-single-json", "--no-warnings", "--skip-download", "--ignore-errors",
           *(("--flat-playlist",) if flat_playlist else ()), *(("--no-playlist",) if no_playlist else ()),
           *(("--impersonate", impersonate) if impersonate else ()),
           *(("--cookies", str(cookie_path)) if cookie_path else ()), "--", url]
    rc, stdout, stderr = await run_subprocess(cmd, PROBE_TIMEOUT_SECONDS,
        max_stdout=MAX_PROBE_STDOUT_BYTES, max_stderr=MAX_PROBE_STDERR_BYTES)
    stdout, stderr = stdout.strip(), stderr.strip()
    for line in (ln for ln in reversed(stdout.splitlines()) if ln.lstrip().startswith("{")):
        with suppress(json.JSONDecodeError):
            if isinstance(parsed := json.loads(line), dict):
                return parsed
    fallback = "Could not parse probe response from yt-dlp." if stdout else f"yt-dlp probe failed (exit {rc})"
    err_line = stderr.splitlines()[-1] if stderr else fallback
    if impersonate is None and ytdlp.has_impersonate_support() and should_retry_with_impersonate(stderr or err_line):
        logger.info("Probe hit bot/403 block for %s; retrying with browser impersonation", url)
        return await _run_ytdlp_json(ytdlp, url, cookie_path, flat_playlist, no_playlist, IMPERSONATE_FALLBACK_TARGET)
    raise RuntimeError(err_line)

async def probe_url(
    ytdlp: YtdlpManager, cookie_manager: CookieManager, tmp_root: Path, session_id: str, url: str,
    force_single: bool = False, probe_cache: ProbeInfoCache | None = None,
    allow_private_urls: bool = False, semaphore: asyncio.Semaphore | None = None,
) -> dict:
    url = url.strip()
    await asyncio.to_thread(validate_url_target, url, allow_private=allow_private_urls)
    async with semaphore or nullcontext():
        with tempfile.TemporaryDirectory(prefix="probe-", dir=str(tmp_root)) as temp_dir_str:
            cookie_path = cookie_manager.build_job_cookie_file(session_id, url, Path(temp_dir_str))
            single_info, pl_info, entries = None, None, []
            if dual := not force_single and _looks_like_video_in_playlist(url):
                tasks = [asyncio.create_task(_run_ytdlp_json(ytdlp, url, cookie_path, fl, np))
                         for fl, np in ((False, True), (True, False))]
                try:
                    single_res, pl_res = await asyncio.gather(*tasks, return_exceptions=True)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
                single_info = single_res if isinstance(single_res, dict) else None
                if isinstance(pl_res, dict) and pl_res.get("_type") == "playlist":
                    pl_info, entries = pl_res, _normalize_playlist_entries(pl_res)
                if single_info is None and not entries:
                    raise RuntimeError(str(single_res if isinstance(single_res, Exception) else pl_res))
                if len(entries) <= 1 and single_info is not None:
                    entries = []
            else:
                info = await _run_ytdlp_json(ytdlp, url, cookie_path, not force_single, force_single)
                if info.get("_type") != "playlist":
                    single_info = info
                elif not (entries := _normalize_playlist_entries(pl_info := info)):
                    raise RuntimeError("Playlist appears empty or inaccessible.")
            if single_info is not None and probe_cache is not None:
                probe_cache.put(session_id, url, single_info)
            single_data = _normalize_single_video(single_info, url) if single_info is not None else None
            if entries and pl_info is not None:
                thumb = (None if dual else _pick_thumbnail(pl_info)) or entries[0].get("thumbnail")
                pl = {"title": pl_info.get("title") or "Playlist", "count": len(entries),
                      "thumbnail": thumb or (single_data or {}).get("thumbnail"), "entries": entries}
                kind, site_key = "video_in_playlist" if single_data else "playlist", normalize_site_key(url)
            else:
                assert single_data is not None
                kind, site_key, pl = "video", single_data["site_key"], None
            return {"type": kind, "url": url, "site_key": site_key, "single": single_data,
                    "playlist": pl, "cookies_applied": cookie_path is not None}
