from __future__ import annotations

import asyncio
import json
import logging
import shutil
import signal
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.config import (
    ThumbnailSigner,
    is_valid_http_url,
    normalize_site_key,
    sanitize_error_text,
    terminate_process_group,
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
        if info.get("is_live") or info.get("live_status") == "is_live":
            return
        if info.get("_type") == "playlist":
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
        canonical: str | None = None
        raw_canonical = info.get("webpage_url")
        if isinstance(raw_canonical, str) and raw_canonical.strip():
            canonical = raw_canonical.strip()
            keys.add((session_id, canonical))

        # Remove any existing records bound to these keys
        for k in list(keys):
            existing = self._key_to_record.get(k)
            if existing is not None:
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
        key = (session_id, url.strip())
        rec = self._key_to_record.get(key)
        if rec is None:
            return None
        if time.monotonic() > rec.expires_at:
            self._remove_record(rec)
            return None
        self._records.move_to_end(rec.record_id)
        return rec.payload_bytes

    def get(self, session_id: str, url: str) -> dict | None:
        raw = self.get_raw_json(session_id, url)
        if raw is None:
            return None
        return json.loads(raw.decode("utf-8"))

    def evict(self, session_id: str, url: str) -> None:
        clean = url.strip()
        rec = self._key_to_record.get((session_id, clean))
        canonical = rec.canonical if rec is not None else None
        if rec is not None:
            self._remove_record(rec)
        # Also drop any alias records in this session pointing to the same canonical URL
        targets = {clean}
        if canonical:
            targets.add(canonical)
        for other in list(self._records.values()):
            if other.session_id == session_id and other.canonical in targets:
                self._remove_record(other)

    def evict_session(self, session_id: str) -> None:
        for rec in list(self._records.values()):
            if rec.session_id == session_id:
                self._remove_record(rec)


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
    if not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration <= 0:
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
        if not isinstance(height, int) or isinstance(height, bool) or height < 144 or vcodec == "none":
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
                "fps": int(round(fps)) if isinstance(fps, (int, float)) and not isinstance(fps, bool) and fps > 30 else None,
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
    if isinstance(thumb, str) and len(thumb) <= 2048 and is_valid_http_url(thumb):
        return thumb.strip()
    thumbs = info.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        for item in reversed(thumbs):
            url = item.get("url") if isinstance(item, dict) else None
            if isinstance(url, str) and len(url) <= 2048 and is_valid_http_url(url):
                return url.strip()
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
    duration = info.get("duration")
    if not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration <= 0:
        duration = None

    thumb = _pick_thumbnail(info)
    thumb_proxy = (
        thumbnail_signer.register_and_sign(session_id, thumb)
        if (thumbnail_signer is not None and session_id and thumb)
        else None
    )

    return {
        "url": info.get("webpage_url") or url,
        "title": info.get("title") or url,
        "uploader": info.get("uploader") or info.get("channel") or info.get("extractor_key"),
        "thumbnail": thumb,
        "thumbnail_proxy": thumb_proxy,
        "duration": duration,
        "site_key": normalize_site_key(info.get("webpage_url") or url),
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
    entries = info.get("entries") or []
    result: list[dict] = []
    for idx, entry in enumerate(entries, start=1):
        if len(result) >= max_entries:
            break
        if not isinstance(entry, dict):
            continue
        entry_url = entry.get("webpage_url") or entry.get("url")
        if not isinstance(entry_url, str) or not entry_url:
            continue
        # Handle bare YouTube video IDs from --flat-playlist
        if not entry_url.startswith(("http://", "https://")):
            ie_key = (entry.get("ie_key") or info.get("extractor_key") or "").lower()
            if "youtube" in ie_key:
                entry_url = f"https://www.youtube.com/watch?v={entry_url}"
            else:
                continue
        if not is_valid_http_url(entry_url):
            continue
        thumb = _pick_thumbnail(entry)
        thumb_proxy = (
            thumbnail_signer.register_and_sign(session_id, thumb)
            if (thumbnail_signer is not None and session_id and thumb)
            else None
        )
        dur = entry.get("duration")
        result.append(
            {
                "index": idx,
                "url": entry_url,
                "title": entry.get("title") or f"Video {idx}",
                "thumbnail": thumb,
                "thumbnail_proxy": thumb_proxy,
                "duration": dur if isinstance(dur, (int, float)) and not isinstance(dur, bool) else None,
            }
        )
    return result


async def _read_stream_capped(stream: asyncio.StreamReader, max_bytes: int, *, raise_on_limit: bool) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if total + len(chunk) > max_bytes:
            if raise_on_limit:
                raise RuntimeError("Probe output exceeded maximum size limit.")
            if total < max_bytes:
                chunks.append(chunk[: max_bytes - total])
                total = max_bytes
            continue
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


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
        ]
        if flat_playlist:
            cmd.append("--flat-playlist")
        if no_playlist:
            cmd.append("--no-playlist")
        if impersonate:
            cmd.extend(["--impersonate", impersonate])
        if cookie_path:
            cmd.extend(["--cookies", str(cookie_path)])
        if proxy_url:
            cmd.extend(["--proxy", proxy_url])
        cmd.extend(["--", url])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        assert proc.stdout is not None and proc.stderr is not None
        stdout_task = asyncio.create_task(
            _read_stream_capped(proc.stdout, MAX_PROBE_STDOUT_BYTES, raise_on_limit=True)
        )
        stderr_task = asyncio.create_task(
            _read_stream_capped(proc.stderr, MAX_PROBE_STDERR_BYTES, raise_on_limit=False)
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                asyncio.gather(stdout_task, stderr_task),
                timeout=remaining,
            )
            await proc.wait()
        except BaseException:
            stdout_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            await terminate_process_group(proc, signal.SIGKILL, grace_seconds=1.0)
            raise

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()

    if stdout:
        # --dump-single-json should emit one JSON object; handle any extra lines defensively
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue

    fallback_err = (
        f"yt-dlp probe failed (exit {proc.returncode})"
        if not stdout
        else "Could not parse probe response from yt-dlp."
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

    async def _do_probe() -> dict:
        deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
        temp_dir_str = await asyncio.to_thread(tempfile.mkdtemp, prefix="probe-", dir=str(tmp_root))
        temp_dir = Path(temp_dir_str)
        try:
            cookie_path = await asyncio.to_thread(
                cookie_manager.build_job_cookie_file, session_id, url, temp_dir
            )
            video_in_playlist = (not force_single) and _looks_like_video_in_playlist(url)

            if video_in_playlist:
                single_task = asyncio.create_task(
                    _run_ytdlp_json(
                        ytdlp,
                        url,
                        cookie_path,
                        flat_playlist=False,
                        no_playlist=True,
                        egress_proxy=active_proxy,
                        deadline=deadline,
                    )
                )
                playlist_task = asyncio.create_task(
                    _run_ytdlp_json(
                        ytdlp,
                        url,
                        cookie_path,
                        flat_playlist=True,
                        no_playlist=False,
                        egress_proxy=active_proxy,
                        deadline=deadline,
                    )
                )
                try:
                    single_res, playlist_res = await asyncio.gather(
                        single_task, playlist_task, return_exceptions=True
                    )
                except BaseException:
                    single_task.cancel()
                    playlist_task.cancel()
                    await asyncio.gather(single_task, playlist_task, return_exceptions=True)
                    raise

                single_data = (
                    _normalize_single_video(
                        single_res, url, session_id=session_id, thumbnail_signer=thumbnail_signer
                    )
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
                    pl_thumb = playlist_entries[0].get("thumbnail") or (
                        single_data.get("thumbnail") if single_data else None
                    )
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
                egress_proxy=active_proxy,
                deadline=deadline,
            )

            if info.get("_type") == "playlist":
                raw_entries = info.get("entries") or []
                entries = _normalize_playlist_entries(
                    info, session_id=session_id, thumbnail_signer=thumbnail_signer
                )
                if not entries:
                    raise RuntimeError("Playlist appears empty or inaccessible.")
                pl_thumb = _pick_thumbnail(info) or entries[0].get("thumbnail")
                pl_thumb_proxy = (
                    thumbnail_signer.register_and_sign(session_id, pl_thumb)
                    if (thumbnail_signer is not None and pl_thumb)
                    else entries[0].get("thumbnail_proxy")
                )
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
            single_data = _normalize_single_video(
                info, url, session_id=session_id, thumbnail_signer=thumbnail_signer
            )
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

    if semaphore is not None:
        async with semaphore:
            return await _do_probe()
    return await _do_probe()
