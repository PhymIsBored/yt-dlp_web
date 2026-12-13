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

from app.config import (
    is_valid_http_url, normalize_site_key, parse_positive_float, run_subprocess, validate_url_target,
)
from app.cookies import CookieManager
from app.ytdlp_manager import IMPERSONATE_FALLBACK_TARGET, YtdlpManager, should_retry_with_impersonate

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 35
PROBE_CACHE_TTL_SECONDS = 600
PROBE_CACHE_MAX_ITEMS = 100
MAX_PROBE_STDOUT_BYTES = 16 * 1024 * 1024
MAX_PROBE_STDERR_BYTES = 256 * 1024
STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)


def _canonical_url(info: dict) -> str | None:
    raw = info.get("webpage_url")
    return raw.strip() or None if isinstance(raw, str) else None


class ProbeInfoCache:
    def __init__(self, ttl_seconds: int = PROBE_CACHE_TTL_SECONDS, max_items: int = PROBE_CACHE_MAX_ITEMS) -> None:
        self._ttl = ttl_seconds
        self._max_items = max_items
        self._entries: OrderedDict[tuple[str, str], tuple[float, dict]] = OrderedDict()

    def put(self, session_id: str, url: str, info: dict) -> None:
        if info.get("is_live") or info.get("live_status") == "is_live" or info.get("_type") == "playlist":
            return
        if not info.get("formats") and not info.get("url"):
            return
        expires_at = time.monotonic() + self._ttl
        keys = {(session_id, url.strip())}
        if canonical := _canonical_url(info):
            keys.add((session_id, canonical))
        for key in keys:
            self._entries[key] = (expires_at, info)
            self._entries.move_to_end(key)
        while len(self._entries) > self._max_items:
            self._entries.popitem(last=False)

    def get(self, session_id: str, url: str) -> dict | None:
        key = (session_id, url.strip())
        item = self._entries.get(key)
        if not item or time.monotonic() > item[0]:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return item[1]

    def evict(self, session_id: str, url: str) -> None:
        clean = url.strip()
        removed = self._entries.pop((session_id, clean), None)
        targets = {clean}
        if removed and (canonical := _canonical_url(removed[1])):
            self._entries.pop((session_id, canonical), None)
            targets.add(canonical)
        stale = [k for k, (_, info) in self._entries.items() if k[0] == session_id and _canonical_url(info) in targets]
        for key in stale:
            self._entries.pop(key, None)

    def evict_session(self, session_id: str) -> None:
        for key in [k for k in self._entries if k[0] == session_id]:
            self._entries.pop(key, None)


def _looks_like_video_in_playlist(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    qs = parse_qs(parsed.query)
    if not (qs.get("list") and qs["list"][0]):
        return False
    return bool(qs.get("v") and qs["v"][0]) or (
        (parsed.hostname or "").lower() == "youtu.be" and bool(parsed.path.strip("/"))
    )


def _estimate_format_size(fmt: dict, duration: float | None) -> int | None:
    if size := parse_positive_float(fmt.get("filesize") or fmt.get("filesize_approx")):
        return int(size)
    if duration and duration > 0 and (tbr := parse_positive_float(fmt.get("tbr"))):
        return int(tbr * 1000 / 8 * duration)
    return None


def _extract_resolutions(info: dict) -> tuple[list[dict], int | None]:
    formats = info.get("formats") or []
    duration = parse_positive_float(info.get("duration"))
    best_audio_size: int | None = None
    best_audio_abr = -1.0

    for fmt in formats:
        if fmt.get("vcodec") in (None, "none") and fmt.get("acodec") not in (None, "none"):
            abr = float(fmt.get("abr") or fmt.get("tbr") or 0)
            if abr >= best_audio_abr:
                best_audio_abr, best_audio_size = abr, _estimate_format_size(fmt, duration)

    by_height: dict[int, tuple[float, dict]] = {}
    for fmt in formats:
        height = fmt.get("height")
        if not isinstance(height, int) or height < 144 or fmt.get("vcodec") == "none":
            continue
        snapped = next((std for std in STANDARD_HEIGHTS if abs(height - std) <= 4), height)
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0)
        if snapped in by_height and tbr <= by_height[snapped][0]:
            continue
        size = _estimate_format_size(fmt, duration)
        if size is not None and fmt.get("acodec") in (None, "none") and best_audio_size is not None:
            size += best_audio_size
        fps = parse_positive_float(fmt.get("fps"))
        suffix = " (4K)" if snapped >= 2160 else (" (2K)" if snapped >= 1440 else "")
        by_height[snapped] = (tbr, {
            "height": snapped,
            "label": f"{snapped}p{suffix}",
            "fps": int(round(fps)) if fps and fps > 30 else None,
            "estimated_size": size,
        })
    return [item for _, (_, item) in sorted(by_height.items(), reverse=True)], best_audio_size


def _pick_thumbnail(info: dict) -> str | None:
    thumbs = info.get("thumbnails")
    urls = [info.get("thumbnail")]
    if isinstance(thumbs, list):
        urls.extend(item.get("url") for item in reversed(thumbs) if isinstance(item, dict))
    return next((u for u in urls if is_valid_http_url(u)), None)


def _normalize_single_video(info: dict, url: str) -> dict:
    resolutions, best_audio_size = _extract_resolutions(info)
    live_status = info.get("live_status")
    resolved_url = info.get("webpage_url") or url
    return {
        "url": resolved_url,
        "title": info.get("title") or url,
        "uploader": info.get("uploader") or info.get("channel") or info.get("extractor_key"),
        "thumbnail": _pick_thumbnail(info),
        "duration": parse_positive_float(info.get("duration")),
        "site_key": normalize_site_key(resolved_url),
        "is_live": bool(info.get("is_live") or live_status == "is_live"),
        "live_status": live_status,
        "resolutions": resolutions,
        "best_audio_size": best_audio_size,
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
        dur = entry.get("duration")
        result.append({
            "index": idx,
            "url": entry_url,
            "title": entry.get("title") or f"Video {idx}",
            "thumbnail": _pick_thumbnail(entry),
            "duration": dur if isinstance(dur, (int, float)) and not isinstance(dur, bool) else None,
        })
    return result


async def _run_ytdlp_json(
    ytdlp: YtdlpManager, url: str, cookie_path: Path | None,
    flat_playlist: bool, no_playlist: bool, impersonate: str | None = None,
) -> dict:
    cmd = [*ytdlp.command_prefix(), "--dump-single-json", "--no-warnings", "--skip-download", "--ignore-errors"]
    if flat_playlist:
        cmd.append("--flat-playlist")
    if no_playlist:
        cmd.append("--no-playlist")
    if impersonate:
        cmd.extend(["--impersonate", impersonate])
    if cookie_path:
        cmd.extend(["--cookies", str(cookie_path)])
    cmd.extend(["--", url])

    rc, stdout, stderr = await run_subprocess(
        cmd, PROBE_TIMEOUT_SECONDS, max_stdout=MAX_PROBE_STDOUT_BYTES, max_stderr=MAX_PROBE_STDERR_BYTES,
    )
    stdout, stderr = stdout.strip(), stderr.strip()
    for line in reversed(stdout.splitlines()):
        if (line := line.strip()).startswith("{"):
            with suppress(json.JSONDecodeError):
                if isinstance(parsed := json.loads(line), dict):
                    return parsed

    fallback_err = "Could not parse probe response from yt-dlp." if stdout else f"yt-dlp probe failed (exit {rc})"
    err_line = stderr.splitlines()[-1] if stderr else fallback_err
    if impersonate is None and ytdlp.has_impersonate_support() and should_retry_with_impersonate(stderr or err_line):
        logger.info("Probe hit bot/403 block for %s; retrying with browser impersonation", url)
        return await _run_ytdlp_json(
            ytdlp, url, cookie_path, flat_playlist, no_playlist, impersonate=IMPERSONATE_FALLBACK_TARGET
        )
    raise RuntimeError(err_line)


async def probe_url(
    ytdlp: YtdlpManager, cookie_manager: CookieManager, tmp_root: Path, session_id: str, url: str,
    force_single: bool = False, probe_cache: ProbeInfoCache | None = None,
    allow_private_urls: bool = False, semaphore: asyncio.Semaphore | None = None,
) -> dict:
    url = url.strip()
    await asyncio.to_thread(validate_url_target, url, allow_private=allow_private_urls)

    async def _do_probe() -> dict:
        with tempfile.TemporaryDirectory(prefix="probe-", dir=str(tmp_root)) as temp_dir_str:
            cookie_path = cookie_manager.build_job_cookie_file(session_id, url, Path(temp_dir_str))
            cookies_applied = cookie_path is not None

            def _cache_and_normalize(info: dict) -> dict:
                if probe_cache is not None:
                    probe_cache.put(session_id, url, info)
                return _normalize_single_video(info, url)

            def _resp(kind: str, site_key: str, single: dict | None = None, playlist: dict | None = None) -> dict:
                return {
                    "type": kind, "url": url, "site_key": site_key,
                    "single": single, "playlist": playlist, "cookies_applied": cookies_applied,
                }

            def _playlist_resp(
                entries: list[dict], title: str | None, thumb: str | None, single: dict | None = None
            ) -> dict:
                pl = {"title": title or "Playlist", "count": len(entries), "thumbnail": thumb, "entries": entries}
                return _resp("video_in_playlist" if single else "playlist", normalize_site_key(url), single, pl)

            if not force_single and _looks_like_video_in_playlist(url):
                tasks = (
                    asyncio.create_task(_run_ytdlp_json(ytdlp, url, cookie_path, False, True)),
                    asyncio.create_task(_run_ytdlp_json(ytdlp, url, cookie_path, True, False)),
                )
                try:
                    single_res, playlist_res = await asyncio.gather(*tasks, return_exceptions=True)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise

                single_data = _cache_and_normalize(single_res) if isinstance(single_res, dict) else None
                is_playlist = isinstance(playlist_res, dict) and playlist_res.get("_type") == "playlist"
                playlist_entries = _normalize_playlist_entries(playlist_res) if is_playlist else []
                playlist_title = playlist_res.get("title") if is_playlist else None

                if single_data is None and not playlist_entries:
                    raise RuntimeError(str(single_res if isinstance(single_res, Exception) else playlist_res))
                if playlist_entries and (len(playlist_entries) > 1 or single_data is None):
                    thumb = playlist_entries[0].get("thumbnail") or (single_data["thumbnail"] if single_data else None)
                    return _playlist_resp(playlist_entries, playlist_title, thumb, single=single_data)
                assert single_data is not None
                return _resp("video", single_data["site_key"], single_data)

            info = await _run_ytdlp_json(ytdlp, url, cookie_path, not force_single, force_single)
            if info.get("_type") == "playlist":
                entries = _normalize_playlist_entries(info)
                if not entries:
                    raise RuntimeError("Playlist appears empty or inaccessible.")
                return _playlist_resp(entries, info.get("title"), _pick_thumbnail(info) or entries[0].get("thumbnail"))
            single_data = _cache_and_normalize(info)
            return _resp("video", single_data["site_key"], single_data)

    async with semaphore if semaphore is not None else nullcontext():
        return await _do_probe()
