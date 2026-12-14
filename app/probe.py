from __future__ import annotations

import asyncio
import json
import logging
import shutil
import tempfile
import time
from collections import OrderedDict
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.config import (
    ThumbnailSigner,
    is_valid_http_url,
    normalize_site_key,
    parse_positive_float,
    run_subprocess,
    sanitize_error_text,
    validate_url_target_async,
)
from app.cookies import CookieManager
from app.egress_proxy import ValidatingEgressProxy
from app.ytdlp_manager import IMPERSONATE_FALLBACK_TARGET, YtdlpManager, should_retry_with_impersonate

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 35
PROBE_CACHE_TTL_SECONDS = 600
PROBE_CACHE_MAX_ITEMS = 100
PROBE_CACHE_MAX_ENTRY_BYTES = 2 * 1024 * 1024  # 2 MB serialized JSON per cached video
PROBE_CACHE_MAX_TOTAL_BYTES = 32 * 1024 * 1024  # 32 MB total across all cached entries
MAX_PROBE_STDOUT_BYTES = 16 * 1024 * 1024  # 16 MB
MAX_PROBE_STDERR_BYTES = 256 * 1024  # 256 KB
MAX_PROBE_PLAYLIST_ENTRIES = 1000
STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)


@dataclass
class _CacheRecord:
    record_id: int
    session_id: str
    canonical: str | None
    payload_bytes: bytes
    expires_at: float
    keys: set[tuple[str, str]]


class ProbeInfoCache:
    """Short-lived, byte-bounded per-session cache of resolved single-video yt-dlp info dicts for --load-info-json."""

    def __init__(
        self,
        ttl_seconds: int = PROBE_CACHE_TTL_SECONDS,
        max_items: int = PROBE_CACHE_MAX_ITEMS,
        max_entry_bytes: int = PROBE_CACHE_MAX_ENTRY_BYTES,
        max_total_bytes: int = PROBE_CACHE_MAX_TOTAL_BYTES,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_items = max_items
        self._max_entry_bytes = max_entry_bytes
        self._max_total_bytes = max_total_bytes
        self._next_id = 1
        self._key_to_record: dict[tuple[str, str], _CacheRecord] = {}
        self._records: OrderedDict[int, _CacheRecord] = OrderedDict()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def _remove_record(self, rec: _CacheRecord) -> None:
        if rec.record_id in self._records:
            del self._records[rec.record_id]
            self._total_bytes = max(0, self._total_bytes - len(rec.payload_bytes))
        for k in list(rec.keys):
            if self._key_to_record.get(k) is rec:
                del self._key_to_record[k]
        rec.keys.clear()

    def _prune_expired(self, now: float) -> None:
        for rec in list(self._records.values()):
            if now > rec.expires_at:
                self._remove_record(rec)

    def put(self, session_id: str, url: str, info: dict) -> None:
        # Never cache livestreams or flat-playlist stubs lacking direct stream URLs
        if info.get("is_live") or info.get("live_status") == "is_live" or info.get("_type") == "playlist":
            return
        if not info.get("formats") and not info.get("url"):
            return

        payload = json.dumps(info, separators=(",", ":")).encode("utf-8")
        if len(payload) > self._max_entry_bytes:
            logger.debug("Skipping ProbeInfoCache entry (%d bytes > %d cap)", len(payload), self._max_entry_bytes)
            return

        now = time.monotonic()
        self._prune_expired(now)

        clean_url = url.strip()
        keys = {(session_id, clean_url)}
        raw_canonical = info.get("webpage_url")
        canonical = raw_canonical.strip() if isinstance(raw_canonical, str) and raw_canonical.strip() else None
        if canonical:
            keys.add((session_id, canonical))

        for k in list(keys):
            if (existing := self._key_to_record.get(k)) is not None:
                self._remove_record(existing)

        rec_id = self._next_id
        self._next_id += 1
        rec = _CacheRecord(
            record_id=rec_id,
            session_id=session_id,
            canonical=canonical,
            payload_bytes=payload,
            expires_at=now + self._ttl,
            keys=set(keys),
        )
        self._records[rec_id] = rec
        self._total_bytes += len(payload)
        for k in keys:
            self._key_to_record[k] = rec

        while (len(self._records) > self._max_items or self._total_bytes > self._max_total_bytes) and self._records:
            _, oldest = next(iter(self._records.items()))
            self._remove_record(oldest)

    def get_raw_json(self, session_id: str, url: str) -> bytes | None:
        rec = self._key_to_record.get((session_id, url.strip()))
        if rec is None:
            return None
        if time.monotonic() > rec.expires_at:
            self._remove_record(rec)
            return None
        self._records.move_to_end(rec.record_id)
        return rec.payload_bytes

    def get(self, session_id: str, url: str) -> dict | None:
        raw = self.get_raw_json(session_id, url)
        return json.loads(raw.decode("utf-8")) if raw is not None else None

    def evict(self, session_id: str, url: str) -> None:
        clean = url.strip()
        rec = self._key_to_record.get((session_id, clean))
        canonical = rec.canonical if rec is not None else None
        if rec is not None:
            self._remove_record(rec)
        targets = {clean, *(({canonical}) if canonical else ())}
        for other in list(self._records.values()):
            if other.session_id == session_id and other.canonical in targets:
                self._remove_record(other)

    def evict_session(self, session_id: str) -> None:
        for rec in list(self._records.values()):
            if rec.session_id == session_id:
                self._remove_record(rec)


def _looks_like_video_in_playlist(url: str) -> bool:
    with suppress(ValueError):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        is_short = (parsed.hostname or "").lower() == "youtu.be" and bool(parsed.path.strip("/"))
        return bool(qs.get("list") and (qs.get("v") or is_short))
    return False


def _estimate_format_size(fmt: dict, duration: float | None) -> int | None:
    if size := parse_positive_float(fmt.get("filesize") or fmt.get("filesize_approx")):
        return int(size)
    if duration and duration > 0 and (tbr := parse_positive_float(fmt.get("tbr"))):
        return int(tbr * 125 * duration)
    return None


def _extract_resolutions(info: dict) -> tuple[list[dict], int | None]:
    formats = info.get("formats") or []
    duration = parse_positive_float(info.get("duration"))

    audio = [f for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
    best_audio = max(reversed(audio), key=lambda f: float(f.get("abr") or f.get("tbr") or 0), default=None)
    best_audio_size = _estimate_format_size(best_audio, duration) if best_audio else None

    by_height: dict[int, tuple[float, dict]] = {}
    for fmt in formats:
        height = fmt.get("height")
        if not isinstance(height, int) or isinstance(height, bool) or height < 144 or fmt.get("vcodec") == "none":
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
        by_height[snapped] = (
            tbr,
            {
                "height": snapped,
                "label": f"{snapped}p{tag}",
                "fps": int(round(fps)) if fps and fps > 30 else None,
                "estimated_size": size,
            },
        )

    cleaned = [entry for _, entry in sorted(by_height.values(), key=lambda item: item[1]["height"], reverse=True)]
    return cleaned, best_audio_size


def _pick_thumbnail(info: dict) -> str | None:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and len(thumb) <= 2048 and is_valid_http_url(thumb):
        return thumb.strip()
    thumbs = info.get("thumbnails")
    if isinstance(thumbs, list):
        for item in reversed(thumbs):
            url = item.get("url") if isinstance(item, dict) else None
            if isinstance(url, str) and len(url) <= 2048 and is_valid_http_url(url):
                return url.strip()
    return None


def _sign_thumb(session_id: str | None, signer: ThumbnailSigner | None, thumb: str | None) -> str | None:
    if signer is not None and session_id and thumb:
        return signer.register_and_sign(session_id, thumb)
    return None


def _normalize_single_video(
    info: dict,
    url: str,
    *,
    session_id: str | None = None,
    thumbnail_signer: ThumbnailSigner | None = None,
) -> dict:
    resolutions, best_audio_size = _extract_resolutions(info)
    live_status = info.get("live_status")
    is_live = bool(info.get("is_live") or live_status == "is_live")
    duration = parse_positive_float(info.get("duration"))
    thumb = _pick_thumbnail(info)
    canonical = info.get("webpage_url") or url

    return {
        "url": canonical,
        "title": info.get("title") or url,
        "uploader": info.get("uploader") or info.get("channel") or info.get("extractor_key"),
        "thumbnail": thumb,
        "thumbnail_proxy": _sign_thumb(session_id, thumbnail_signer, thumb),
        "duration": duration,
        "site_key": normalize_site_key(canonical),
        "is_live": is_live,
        "live_status": live_status,
        "resolutions": resolutions,
        "best_audio_size": best_audio_size,
        "best_video_size": resolutions[0]["estimated_size"] if resolutions else None,
    }


def _normalize_playlist_entries(
    info: dict,
    *,
    session_id: str | None = None,
    thumbnail_signer: ThumbnailSigner | None = None,
    max_entries: int = MAX_PROBE_PLAYLIST_ENTRIES,
) -> list[dict]:
    result: list[dict] = []
    for idx, entry in enumerate(info.get("entries") or [], start=1):
        if len(result) >= max_entries:
            break
        if not isinstance(entry, dict):
            continue
        entry_url = entry.get("webpage_url") or entry.get("url")
        if not isinstance(entry_url, str) or not entry_url:
            continue
        if not entry_url.startswith(("http://", "https://")):
            ie_key = (entry.get("ie_key") or info.get("extractor_key") or "").lower()
            if "youtube" in ie_key:
                entry_url = f"https://www.youtube.com/watch?v={entry_url}"
            else:
                continue
        if not is_valid_http_url(entry_url):
            continue
        thumb = _pick_thumbnail(entry)
        dur = entry.get("duration")
        result.append(
            {
                "index": idx,
                "url": entry_url,
                "title": entry.get("title") or f"Video {idx}",
                "thumbnail": thumb,
                "thumbnail_proxy": _sign_thumb(session_id, thumbnail_signer, thumb),
                "duration": dur if isinstance(dur, (int, float)) and not isinstance(dur, bool) else None,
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
    egress_proxy: ValidatingEgressProxy | None = None,
    deadline: float | None = None,
) -> dict:
    effective_deadline = deadline if deadline is not None else (time.monotonic() + PROBE_TIMEOUT_SECONDS)
    remaining = effective_deadline - time.monotonic()
    if remaining <= 0.5:
        raise asyncio.TimeoutError()

    proxy_url = egress_proxy.proxy_url if egress_proxy is not None else None
    env = egress_proxy.subprocess_env() if egress_proxy is not None else None

    with ytdlp.acquire_command_prefix() as prefix:
        cmd = [
            *prefix,
            "--dump-single-json",
            "--no-warnings",
            "--skip-download",
            "--ignore-errors",
            *(("--flat-playlist",) if flat_playlist else ()),
            *(("--no-playlist",) if no_playlist else ()),
            *(("--impersonate", impersonate) if impersonate else ()),
            *(("--cookies", str(cookie_path)) if cookie_path else ()),
            *(("--proxy", proxy_url) if proxy_url else ()),
            "--",
            url,
        ]
        rc, stdout, stderr = await run_subprocess(
            cmd,
            remaining,
            max_stdout=MAX_PROBE_STDOUT_BYTES,
            max_stderr=MAX_PROBE_STDERR_BYTES,
            env=env,
        )

    stdout, stderr = stdout.strip(), stderr.strip()
    for line in reversed(stdout.splitlines()):
        cleaned = line.strip()
        if cleaned.startswith("{"):
            with suppress(json.JSONDecodeError):
                if isinstance(parsed := json.loads(cleaned), dict):
                    return parsed

    fallback_err = (
        f"yt-dlp probe failed (exit {rc})" if not stdout else "Could not parse probe response from yt-dlp."
    )
    err_line = stderr.splitlines()[-1] if stderr else fallback_err
    if (
        impersonate is None
        and ytdlp.has_impersonate_support()
        and should_retry_with_impersonate(stderr or err_line)
        and (effective_deadline - time.monotonic()) > 2.0
    ):
        logger.info("Probe hit bot/403 block for %s; retrying with browser impersonation", url)
        return await _run_ytdlp_json(
            ytdlp,
            url,
            cookie_path,
            flat_playlist=flat_playlist,
            no_playlist=no_playlist,
            impersonate=IMPERSONATE_FALLBACK_TARGET,
            egress_proxy=egress_proxy,
            deadline=effective_deadline,
        )
    extra_redactions = (egress_proxy.token,) if egress_proxy is not None else ()
    raise RuntimeError(sanitize_error_text(err_line, extra_redactions=extra_redactions))


async def probe_url(
    ytdlp: YtdlpManager,
    cookie_manager: CookieManager,
    tmp_root: Path,
    session_id: str,
    url: str,
    force_single: bool = False,
    probe_cache: ProbeInfoCache | None = None,
    allow_private_urls: bool = False,
    semaphore: asyncio.Semaphore | None = None,
    egress_proxy: ValidatingEgressProxy | None = None,
    thumbnail_signer: ThumbnailSigner | None = None,
) -> dict:
    url = url.strip()
    await validate_url_target_async(url, allow_private=allow_private_urls)
    active_proxy = None if allow_private_urls else egress_proxy

    async with semaphore or nullcontext():
        deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
        temp_dir = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="probe-", dir=str(tmp_root)))
        try:
            cookie_path = await asyncio.to_thread(cookie_manager.build_job_cookie_file, session_id, url, temp_dir)
            video_in_playlist = (not force_single) and _looks_like_video_in_playlist(url)

            if video_in_playlist:
                single_task = asyncio.create_task(
                    _run_ytdlp_json(
                        ytdlp, url, cookie_path, flat_playlist=False, no_playlist=True,
                        egress_proxy=active_proxy, deadline=deadline,
                    )
                )
                playlist_task = asyncio.create_task(
                    _run_ytdlp_json(
                        ytdlp, url, cookie_path, flat_playlist=True, no_playlist=False,
                        egress_proxy=active_proxy, deadline=deadline,
                    )
                )
                try:
                    single_res, playlist_res = await asyncio.gather(single_task, playlist_task, return_exceptions=True)
                except BaseException:
                    single_task.cancel()
                    playlist_task.cancel()
                    await asyncio.gather(single_task, playlist_task, return_exceptions=True)
                    raise

                single_data = (
                    _normalize_single_video(single_res, url, session_id=session_id, thumbnail_signer=thumbnail_signer)
                    if isinstance(single_res, dict)
                    else None
                )
                if isinstance(single_res, dict) and probe_cache is not None:
                    probe_cache.put(session_id, url, single_res)

                playlist_entries: list[dict] = []
                playlist_title: str | None = None
                total_playlist_count = 0
                if isinstance(playlist_res, dict) and playlist_res.get("_type") == "playlist":
                    raw_entries = playlist_res.get("entries") or []
                    total_playlist_count = len(raw_entries)
                    playlist_entries = _normalize_playlist_entries(
                        playlist_res, session_id=session_id, thumbnail_signer=thumbnail_signer
                    )
                    playlist_title = playlist_res.get("title") or "Playlist"

                if single_data is None and not playlist_entries:
                    err = single_res if isinstance(single_res, Exception) else playlist_res
                    if isinstance(err, asyncio.TimeoutError):
                        raise err
                    raise RuntimeError(str(err))

                if playlist_entries and (len(playlist_entries) > 1 or single_data is None):
                    pl_thumb = playlist_entries[0].get("thumbnail") or (single_data.get("thumbnail") if single_data else None)
                    pl_thumb_proxy = playlist_entries[0].get("thumbnail_proxy") or (
                        single_data.get("thumbnail_proxy") if single_data else None
                    )
                    return {
                        "type": "video_in_playlist" if single_data else "playlist",
                        "url": url,
                        "site_key": normalize_site_key(url),
                        "single": single_data,
                        "playlist": {
                            "title": playlist_title or "Playlist",
                            "count": len(playlist_entries),
                            "total_count": max(total_playlist_count, len(playlist_entries)),
                            "thumbnail": pl_thumb,
                            "thumbnail_proxy": pl_thumb_proxy,
                            "entries": playlist_entries,
                        },
                        "cookies_applied": cookie_path is not None,
                    }
                assert single_data is not None
                return {
                    "type": "video",
                    "url": url,
                    "site_key": single_data["site_key"],
                    "single": single_data,
                    "playlist": None,
                    "cookies_applied": cookie_path is not None,
                }

            info = await _run_ytdlp_json(
                ytdlp, url, cookie_path, flat_playlist=not force_single, no_playlist=force_single,
                egress_proxy=active_proxy, deadline=deadline,
            )
            if info.get("_type") == "playlist":
                raw_entries = info.get("entries") or []
                entries = _normalize_playlist_entries(info, session_id=session_id, thumbnail_signer=thumbnail_signer)
                if not entries:
                    raise RuntimeError("Playlist appears empty or inaccessible.")
                pl_thumb = _pick_thumbnail(info) or entries[0].get("thumbnail")
                pl_thumb_proxy = _sign_thumb(session_id, thumbnail_signer, pl_thumb) or entries[0].get("thumbnail_proxy")
                return {
                    "type": "playlist",
                    "url": url,
                    "site_key": normalize_site_key(url),
                    "single": None,
                    "playlist": {
                        "title": info.get("title") or "Playlist",
                        "count": len(entries),
                        "total_count": max(len(raw_entries), len(entries)),
                        "thumbnail": pl_thumb,
                        "thumbnail_proxy": pl_thumb_proxy,
                        "entries": entries,
                    },
                    "cookies_applied": cookie_path is not None,
                }

            if probe_cache is not None:
                probe_cache.put(session_id, url, info)
            single_data = _normalize_single_video(info, url, session_id=session_id, thumbnail_signer=thumbnail_signer)
            return {
                "type": "video",
                "url": url,
                "site_key": single_data["site_key"],
                "single": single_data,
                "playlist": None,
                "cookies_applied": cookie_path is not None,
            }
        finally:
            await asyncio.to_thread(shutil.rmtree, temp_dir, True)
