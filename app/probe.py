from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.config import is_valid_http_url, normalize_site_key
from app.cookies import CookieManager
from app.ytdlp_manager import IMPERSONATE_FALLBACK_TARGET, YtdlpManager, should_retry_with_impersonate

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 35
PROBE_CACHE_TTL_SECONDS = 600
PROBE_CACHE_MAX_ITEMS = 100
STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)


class ProbeInfoCache:
    """Short-lived per-session cache of resolved single-video yt-dlp info dicts for --load-info-json."""

    def __init__(self, ttl_seconds: int = PROBE_CACHE_TTL_SECONDS, max_items: int = PROBE_CACHE_MAX_ITEMS) -> None:
        self._ttl = ttl_seconds
        self._max_items = max_items
        self._entries: OrderedDict[tuple[str, str], tuple[float, dict]] = OrderedDict()

    def put(self, session_id: str, url: str, info: dict) -> None:
        # Never cache livestreams or flat-playlist stubs lacking direct stream URLs
        if info.get("is_live") or info.get("live_status") == "is_live":
            return
        if info.get("_type") == "playlist":
            return
        if not info.get("formats") and not info.get("url"):
            return

        now = time.monotonic()
        keys = {(session_id, url.strip())}
        canonical = info.get("webpage_url")
        if isinstance(canonical, str) and canonical.strip():
            keys.add((session_id, canonical.strip()))

        for key in keys:
            self._entries[key] = (now + self._ttl, info)
            self._entries.move_to_end(key)

        while len(self._entries) > self._max_items:
            self._entries.popitem(last=False)

    def get(self, session_id: str, url: str) -> dict | None:
        key = (session_id, url.strip())
        item = self._entries.get(key)
        if not item:
            return None
        expires_at, info = item
        if time.monotonic() > expires_at:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return info

    def evict(self, session_id: str, url: str) -> None:
        self._entries.pop((session_id, url.strip()), None)


def _looks_like_video_in_playlist(url: str) -> bool:
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        has_list = "list" in qs and bool(qs["list"][0])
        if not has_list:
            return False
        # YouTube watch?v=...&list=... or youtu.be/<id>?list=...
        if "v" in qs and bool(qs["v"][0]):
            return True
        host = (parsed.hostname or "").lower()
        if host == "youtu.be" and parsed.path.strip("/"):
            return True
        return False
    except ValueError:
        return False


def _estimate_format_size(fmt: dict, duration: float | None) -> int | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if isinstance(size, (int, float)) and size > 0:
        return int(size)
    tbr = fmt.get("tbr")
    if isinstance(tbr, (int, float)) and tbr > 0 and duration and duration > 0:
        return int(tbr * 1000 / 8 * duration)
    return None


def _extract_resolutions(info: dict) -> tuple[list[dict], int | None]:
    formats = info.get("formats") or []
    duration = info.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = None

    best_audio_size: int | None = None
    best_audio_abr = -1.0

    for fmt in formats:
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        if (vcodec in (None, "none")) and acodec not in (None, "none"):
            abr = float(fmt.get("abr") or fmt.get("tbr") or 0)
            if abr >= best_audio_abr:
                best_audio_abr = abr
                best_audio_size = _estimate_format_size(fmt, duration)

    by_height: dict[int, dict] = {}
    for fmt in formats:
        height = fmt.get("height")
        vcodec = fmt.get("vcodec")
        if not isinstance(height, int) or height < 144 or vcodec == "none":
            continue
        # Snap slightly non-standard heights (e.g. 1078 -> 1080) only if very close, else keep exact
        snapped = height
        for std in STANDARD_HEIGHTS:
            if abs(height - std) <= 4:
                snapped = std
                break

        size = _estimate_format_size(fmt, duration)
        has_audio = fmt.get("acodec") not in (None, "none")
        combined_size = size
        if size is not None and not has_audio and best_audio_size is not None:
            combined_size = size + best_audio_size

        fps = fmt.get("fps")
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0)
        existing = by_height.get(snapped)
        if existing is None or tbr > existing["_tbr"]:
            label = f"{snapped}p"
            if snapped >= 2160:
                label = f"{snapped}p (4K)"
            elif snapped >= 1440:
                label = f"{snapped}p (2K)"
            by_height[snapped] = {
                "height": snapped,
                "label": label,
                "fps": int(round(fps)) if isinstance(fps, (int, float)) and fps > 30 else None,
                "estimated_size": combined_size,
                "_tbr": tbr,
            }

    ordered = sorted(by_height.values(), key=lambda r: r["height"], reverse=True)
    cleaned = [
        {
            "height": r["height"],
            "label": r["label"],
            "fps": r["fps"],
            "estimated_size": r["estimated_size"],
        }
        for r in ordered
    ]
    return cleaned, best_audio_size


def _pick_thumbnail(info: dict) -> str | None:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
        return thumb
    thumbs = info.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        for item in reversed(thumbs):
            url = item.get("url") if isinstance(item, dict) else None
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
    return None


def _normalize_single_video(info: dict, url: str) -> dict:
    resolutions, best_audio_size = _extract_resolutions(info)
    live_status = info.get("live_status")
    is_live = bool(info.get("is_live") or live_status == "is_live")
    duration = info.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = None

    return {
        "url": info.get("webpage_url") or url,
        "title": info.get("title") or url,
        "uploader": info.get("uploader") or info.get("channel") or info.get("extractor_key"),
        "thumbnail": _pick_thumbnail(info),
        "duration": duration,
        "site_key": normalize_site_key(info.get("webpage_url") or url),
        "is_live": is_live,
        "live_status": live_status,
        "resolutions": resolutions,
        "best_audio_size": best_audio_size,
        "best_video_size": resolutions[0]["estimated_size"] if resolutions else None,
    }


def _normalize_playlist_entries(info: dict, fallback_url: str) -> list[dict]:
    entries = info.get("entries") or []
    result: list[dict] = []
    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            continue
        entry_url = entry.get("webpage_url") or entry.get("url")
        if not entry_url:
            continue
        # Handle bare YouTube video IDs from --flat-playlist
        if not entry_url.startswith(("http://", "https://")):
            ie_key = (entry.get("ie_key") or info.get("extractor_key") or "").lower()
            if "youtube" in ie_key:
                entry_url = f"https://www.youtube.com/watch?v={entry_url}"
            else:
                continue
        result.append(
            {
                "index": idx,
                "url": entry_url,
                "title": entry.get("title") or f"Video {idx}",
                "thumbnail": _pick_thumbnail(entry),
                "duration": entry.get("duration") if isinstance(entry.get("duration"), (int, float)) else None,
            }
        )
    return result


async def _run_ytdlp_json(
    ytdlp: YtdlpManager,
    url: str,
    cookie_path: Path | None,
    flat_playlist: bool,
    no_playlist: bool,
    impersonate: str | None = None,
) -> dict:
    cmd = [
        *ytdlp.command_prefix(),
        "--dump-single-json",
        "--no-warnings",
        "--skip-download",
        "--ignore-errors",
    ]
    if flat_playlist:
        cmd.append("--flat-playlist")
    if no_playlist:
        cmd.append("--no-playlist")
    if impersonate:
        cmd.extend(["--impersonate", impersonate])
    if cookie_path:
        cmd.extend(["--cookies", str(cookie_path)])
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=PROBE_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except Exception:
            pass
        raise

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()

    if not stdout:
        err_line = stderr.splitlines()[-1] if stderr else f"yt-dlp probe failed (exit {proc.returncode})"
        if (
            impersonate is None
            and ytdlp.has_impersonate_support()
            and should_retry_with_impersonate(stderr or err_line)
        ):
            logger.info("Probe hit bot/403 block for %s; retrying with browser impersonation", url)
            return await _run_ytdlp_json(
                ytdlp,
                url,
                cookie_path,
                flat_playlist=flat_playlist,
                no_playlist=no_playlist,
                impersonate=IMPERSONATE_FALLBACK_TARGET,
            )
        raise RuntimeError(err_line)

    # --dump-single-json should emit one JSON object; handle any extra lines defensively
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)

    err_line = stderr.splitlines()[-1] if stderr else "Could not parse probe response from yt-dlp."
    if (
        impersonate is None
        and ytdlp.has_impersonate_support()
        and should_retry_with_impersonate(stderr or err_line)
    ):
        logger.info("Probe hit bot/403 block for %s; retrying with browser impersonation", url)
        return await _run_ytdlp_json(
            ytdlp,
            url,
            cookie_path,
            flat_playlist=flat_playlist,
            no_playlist=no_playlist,
            impersonate=IMPERSONATE_FALLBACK_TARGET,
        )
    raise RuntimeError(err_line)


async def probe_url(
    ytdlp: YtdlpManager,
    cookie_manager: CookieManager,
    tmp_root: Path,
    session_id: str,
    url: str,
    force_single: bool = False,
    probe_cache: ProbeInfoCache | None = None,
) -> dict:
    url = url.strip()
    if not is_valid_http_url(url):
        raise ValueError("Please enter a valid HTTP or HTTPS URL.")

    with tempfile.TemporaryDirectory(prefix="probe-", dir=str(tmp_root)) as temp_dir_str:
        cookie_path = cookie_manager.build_job_cookie_file(session_id, url, Path(temp_dir_str))

        video_in_playlist = (not force_single) and _looks_like_video_in_playlist(url)

        if video_in_playlist:
            single_task = asyncio.create_task(
                _run_ytdlp_json(ytdlp, url, cookie_path, flat_playlist=False, no_playlist=True)
            )
            playlist_task = asyncio.create_task(
                _run_ytdlp_json(ytdlp, url, cookie_path, flat_playlist=True, no_playlist=False)
            )
            single_res, playlist_res = await asyncio.gather(single_task, playlist_task, return_exceptions=True)

            single_data = _normalize_single_video(single_res, url) if isinstance(single_res, dict) else None
            if isinstance(single_res, dict) and probe_cache is not None:
                probe_cache.put(session_id, url, single_res)
            playlist_entries: list[dict] = []
            playlist_title: str | None = None
            if isinstance(playlist_res, dict) and playlist_res.get("_type") == "playlist":
                playlist_entries = _normalize_playlist_entries(playlist_res, url)
                playlist_title = playlist_res.get("title") or "Playlist"

            if single_data is None and not playlist_entries:
                err = single_res if isinstance(single_res, Exception) else playlist_res
                raise RuntimeError(str(err))

            if playlist_entries and len(playlist_entries) > 1:
                return {
                    "type": "video_in_playlist" if single_data else "playlist",
                    "url": url,
                    "site_key": normalize_site_key(url),
                    "single": single_data,
                    "playlist": {
                        "title": playlist_title or "Playlist",
                        "count": len(playlist_entries),
                        "thumbnail": (playlist_entries[0].get("thumbnail") if playlist_entries else None)
                        or (single_data.get("thumbnail") if single_data else None),
                        "entries": playlist_entries,
                    },
                    "cookies_applied": cookie_path is not None,
                }
            if single_data:
                return {
                    "type": "video",
                    "url": url,
                    "site_key": single_data["site_key"],
                    "single": single_data,
                    "playlist": None,
                    "cookies_applied": cookie_path is not None,
                }

        info = await _run_ytdlp_json(
            ytdlp,
            url,
            cookie_path,
            flat_playlist=not force_single,
            no_playlist=force_single,
        )

        if info.get("_type") == "playlist":
            entries = _normalize_playlist_entries(info, url)
            if not entries:
                raise RuntimeError("Playlist appears empty or inaccessible.")
            return {
                "type": "playlist",
                "url": url,
                "site_key": normalize_site_key(url),
                "single": None,
                "playlist": {
                    "title": info.get("title") or "Playlist",
                    "count": len(entries),
                    "thumbnail": _pick_thumbnail(info) or entries[0].get("thumbnail"),
                    "entries": entries,
                },
                "cookies_applied": cookie_path is not None,
            }

        if probe_cache is not None:
            probe_cache.put(session_id, url, info)
        single_data = _normalize_single_video(info, url)
        return {
            "type": "video",
            "url": url,
            "site_key": single_data["site_key"],
            "single": single_data,
            "playlist": None,
            "cookies_applied": cookie_path is not None,
        }
