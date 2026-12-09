from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import signal
import time
import uuid
from collections import Counter, deque
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from app.config import (
    AppConfig,
    ThumbnailSigner,
    format_timestamp,
    is_valid_http_url,
    normalize_site_key,
    parse_timestamp_seconds,
    sanitize_error_text,
    terminate_process_group,
    validate_url_target_async,
    write_private_file,
)
from app.cookies import CookieManager
from app.egress_proxy import ValidatingEgressProxy
from app.models import ClipJobRequest, CreateDownloadRequest, DownloadJob, PlaylistGroup
from app.probe import ProbeInfoCache
from app.transcoder import AUDIO_CODEC_ARGS, PresetName, ffprobe_media, run_hevc_transcode, run_local_clip
from app.ytdlp_manager import IMPERSONATE_FALLBACK_TARGET, YtdlpManager, should_retry_with_impersonate

logger = logging.getLogger(__name__)

MAX_PLAYLIST_ENTRIES = 250
MAX_JOBS_PER_SESSION = 500
MAX_TOTAL_JOBS = 2000
MAX_SSE_PER_SESSION = 16
MAX_SSE_GLOBAL = 256
LIVE_REMUX_TIMEOUT_SECONDS = 600.0
MAX_REMUX_STDERR_BYTES = 256 * 1024

PART_FRAG_RE = re.compile(r"\.part-Frag\d+", re.IGNORECASE)
IGNORED_PAYLOAD_SUFFIXES = (".part", ".ytdl", ".tmp", ".temp", ".aria2")
RESUMABLE_SUFFIXES = (".part", ".ytdl")
INTERNAL_TMP_PREFIXES = (".transcoding-", ".finalizing.", ".clipping", ".cookies-", ".info-")
MULTILINE_PREFIX_RE = re.compile(r"^(?P<idx>\d+):\s*")
FFMPEG_SIZE_RE = re.compile(r"\bL?size=\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>KiB|kB|MiB|MB|GiB|GB|B)\b")
FFMPEG_TIME_RE = re.compile(r"\btime=(?P<h>\d+):(?P<m>\d+):(?P<s>\d+(?:\.\d+)?)")
FFMPEG_BITRATE_RE = re.compile(r"\bbitrate=\s*(?P<val>\d+(?:\.\d+)?)\s*kbits/s")
FFMPEG_SPEED_RE = re.compile(r"\bspeed=\s*(?P<val>\d+(?:\.\d+)?)x")
FFMPEG_DURATION_RE = re.compile(r"\bDuration:\s*(?P<h>\d+):(?P<m>\d+):(?P<s>\d+(?:\.\d+)?)")

_SIZE_UNIT_MULT = {
    "B": 1,
    "kB": 1000,
    "KiB": 1024,
    "MB": 1_000_000,
    "MiB": 1024 * 1024,
    "GB": 1_000_000_000,
    "GiB": 1024 * 1024 * 1024,
}


def parse_ffmpeg_progress_line(line: str) -> dict | None:
    """Parse ffmpeg stderr status lines (size=... time=... bitrate=... speed=...) emitted by FFmpegFD."""
    time_m = FFMPEG_TIME_RE.search(line)
    size_m = FFMPEG_SIZE_RE.search(line)
    if not time_m and not size_m:
        return None
    result: dict = {}
    if time_m:
        result["time_seconds"] = (
            int(time_m.group("h")) * 3600
            + int(time_m.group("m")) * 60
            + float(time_m.group("s"))
        )
    if size_m:
        mult = _SIZE_UNIT_MULT.get(size_m.group("unit"), 1024)
        result["size_bytes"] = int(float(size_m.group("val")) * mult)
    spd_m = FFMPEG_SPEED_RE.search(line)
    if spd_m:
        result["speed_x"] = float(spd_m.group("val"))
    br_m = FFMPEG_BITRATE_RE.search(line)
    if br_m:
        result["bitrate_bps"] = float(br_m.group("val")) * 1000.0 / 8.0
    return result


async def _iter_stream_lines(stream: asyncio.StreamReader):
    """Incrementally yield lines split on either \\r or \\n without asyncio.readline 64KB buffer limits."""
    buf = b""
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            if buf:
                text = buf.decode("utf-8", errors="replace").strip()
                if text:
                    yield text
            break
        buf += chunk
        if b"\r" in buf or b"\n" in buf:
            parts = re.split(rb"[\r\n]+", buf)
            buf = parts.pop()
            for part in parts:
                text = part.decode("utf-8", errors="replace").strip()
                if text:
                    yield text
        elif len(buf) > 16384:
            text = buf.decode("utf-8", errors="replace").strip()
            buf = b""
            if text:
                yield text


async def _read_bounded_bytes(stream: asyncio.StreamReader, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if total < max_bytes:
            take = chunk[: max_bytes - total]
            chunks.append(take)
            total += len(take)
    return b"".join(chunks)


def _safe_float(val: str | None) -> float | None:
    if not val or val in {"NA", "None", "null"}:
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def _safe_int(val: str | None) -> int | None:
    f = _safe_float(val)
    return int(f) if f is not None else None


def _clip_duration_seconds(job: DownloadJob) -> float | None:
    """Return the requested clip duration in seconds when clip bounds can be resolved."""
    if job.clip_start is None and job.clip_end is None:
        return None
    start = max(0.0, job.clip_start or 0.0)
    end = job.clip_end if job.clip_end is not None else job.duration
    if end is not None and end > start:
        return end - start
    return None


def _safe_positive_duration(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) and f > 0 else None


def _sanitize_thumbnail(val: object) -> str | None:
    if not isinstance(val, str):
        return None
    clean = val.strip()
    if len(clean) <= 2048 and is_valid_http_url(clean):
        return clean
    return None


def _is_internal_tmp_file(name: str) -> bool:
    return name.startswith(INTERNAL_TMP_PREFIXES)


def _largest_file(directory: Path, ignored_suffixes: tuple[str, ...], *, ignore_part_frags: bool) -> Path | None:
    if not directory.is_dir():
        return None
    candidates: list[tuple[int, Path]] = []
    for path in directory.iterdir():
        if not path.is_file() or _is_internal_tmp_file(path.name):
            continue
        lower = path.name.lower()
        if lower.endswith(ignored_suffixes) or (ignore_part_frags and PART_FRAG_RE.search(path.name)):
            continue
        try:
            sz = path.stat().st_size
        except OSError:
            continue
        if sz > 0:
            candidates.append((sz, path))
    return max(candidates, key=lambda pair: pair[0])[1] if candidates else None


def find_payload(directory: Path) -> Path | None:
    return _largest_file(directory, IGNORED_PAYLOAD_SUFFIXES, ignore_part_frags=True)


def find_raw_live_recording(directory: Path) -> Path | None:
    """Find largest raw media or .part/.ts recording file after stopping a livestream."""
    return _largest_file(directory, (".ytdl", ".tmp", ".temp", ".json", ".txt"), ignore_part_frags=False)


def has_resumable_parts(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for path in directory.iterdir():
        if not path.is_file() or _is_internal_tmp_file(path.name):
            continue
        lower = path.name.lower()
        if lower.endswith(RESUMABLE_SUFFIXES) or PART_FRAG_RE.search(path.name):
            try:
                if path.stat().st_size > 0:
                    return True
            except OSError:
                continue
    return False


def _remove_dir_silent(directory: Path) -> None:
    try:
        if directory.exists():
            shutil.rmtree(directory)
    except OSError as exc:
        logger.warning("Failed removing directory %s: %s", directory, exc)


def _queue_put_drop_oldest(q: asyncio.Queue, item: object) -> None:
    while True:
        try:
            q.put_nowait(item)
            return
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                return


class QueueManager:
    """Manages per-session queues, fair global+per-site scheduling, yt-dlp/live runners, transcoding, and SSE."""

    def __init__(
        self,
        config: AppConfig,
        ytdlp_manager: YtdlpManager,
        cookie_manager: CookieManager,
        probe_cache: ProbeInfoCache | None = None,
        egress_proxy: ValidatingEgressProxy | None = None,
        thumbnail_signer: ThumbnailSigner | None = None,
    ) -> None:
        self._config = config
        self._ytdlp = ytdlp_manager
        self._cookies = cookie_manager
        self._probe_cache = probe_cache
        self._egress_proxy = egress_proxy
        self._thumb_signer = thumbnail_signer

        self._jobs: dict[str, DownloadJob] = {}
        self._playlist_groups: dict[str, PlaylistGroup] = {}
        self._subscribers: dict[str, set[asyncio.Queue]] = {}

        # Download & clip concurrency state
        self._active_downloads: dict[str, asyncio.Task] = {}
        self._active_clips: dict[str, asyncio.Task] = {}
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._active_tmp_names: set[str] = set()
        self._cancel_requested: set[str] = set()
        self._stop_save_requested: set[str] = set()
        self._live_timers: dict[str, asyncio.Task] = {}
        self._site_rr_order: deque[str] = deque()
        self._background_tasks: set[asyncio.Task] = set()

        # Transcode & clip CPU concurrency state
        self._transcode_queue: deque[str] = deque()
        self._active_transcodes: dict[str, asyncio.Task] = {}
        self._clip_sem = asyncio.Semaphore(max(2, config.max_concurrent_downloads))
        self._cpu_encode_sem = asyncio.Semaphore(config.max_concurrent_transcodes)

        self._scheduler_lock = asyncio.Lock()
        self._shutting_down = False

    def set_egress_proxy(self, proxy: ValidatingEgressProxy | None) -> None:
        self._egress_proxy = proxy

    def _spawn_bg(self, coro, *, name: str | None = None) -> asyncio.Task:
        """Spawn a background task with a strong reference and automatic cleanup + error logging."""
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._background_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.error("Background task %s failed: %s", t.get_name(), exc)

        task.add_done_callback(_done)
        return task

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    def close_sse_streams(self) -> None:
        """Mark manager as shutting down and wake all SSE subscribers so streams close immediately."""
        self._shutting_down = True
        for subs in list(self._subscribers.values()):
            for q in list(subs):
                _queue_put_drop_oldest(q, None)

    def job_dir(self, job_id: str) -> Path:
        return self._config.downloads_dir / job_id

    def tracked_job_ids(self) -> set[str]:
        return set(self._jobs.keys())

    def active_tmp_names(self) -> set[str]:
        return set(self._active_tmp_names)

    def all_jobs(self) -> list[DownloadJob]:
        return list(self._jobs.values())

    def _has_active_task(self, job_id: str) -> bool:
        return (
            job_id in self._active_downloads
            or job_id in self._active_clips
            or job_id in self._active_transcodes
        )

    def _resolve_job_file(self, job: DownloadJob, *, prefer_original: bool = False) -> Path | None:
        directory = self.job_dir(job.id)
        if prefer_original and job.original_filename:
            orig_path = directory / job.original_filename
            if orig_path.is_file():
                return orig_path
        if job.filename:
            cur_path = directory / job.filename
            if cur_path.is_file():
                return cur_path
        return None

    def _check_job_capacity(self, session_id: str, count: int = 1) -> None:
        session_count = sum(1 for j in self._jobs.values() if j.session_id == session_id)
        if session_count + count > MAX_JOBS_PER_SESSION:
            raise ValueError(
                f"Queue limit reached ({MAX_JOBS_PER_SESSION} items per browser). Please dismiss finished items first."
            )
        if len(self._jobs) + count > MAX_TOTAL_JOBS:
            raise ValueError("Server queue capacity reached. Please try again later.")

    def _check_free_disk_sync(self) -> None:
        min_mb = self._config.min_free_disk_mb
        if min_mb <= 0:
            return
        try:
            usage = shutil.disk_usage(self._config.downloads_dir)
        except OSError:
            return
        if usage.free < min_mb * 1024 * 1024:
            raise RuntimeError(
                f"Insufficient free disk space in downloads directory (less than {min_mb} MB remaining)."
            )

    def _sanitize_error(self, text: str) -> str:
        extra = (self._egress_proxy.token,) if self._egress_proxy is not None else ()
        return sanitize_error_text(text, extra_redactions=extra)

    def _accept_client_thumbnail(self, session_id: str, raw_thumb: str | None) -> tuple[str | None, str | None]:
        clean = _sanitize_thumbnail(raw_thumb)
        if not clean:
            return None, None
        if self._thumb_signer is None:
            return clean, None
        signed = self._thumb_signer.sign_if_observed(session_id, clean)
        if signed is None:
            return None, None
        return clean, signed

    # ── SSE Subscription & Broadcasting ───────────────────────────────────

    def subscribe(self, session_id: str) -> asyncio.Queue:
        total_subs = sum(len(s) for s in self._subscribers.values())
        if total_subs >= MAX_SSE_GLOBAL:
            raise ValueError("Server event stream capacity reached.")
        session_subs = self._subscribers.get(session_id)
        if session_subs and len(session_subs) >= MAX_SSE_PER_SESSION:
            raise ValueError("Too many open browser connections for this session.")
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subscribers.setdefault(session_id, set()).add(q)
        return q

    def unsubscribe(self, session_id: str, q: asyncio.Queue) -> None:
        subs = self._subscribers.get(session_id)
        if subs:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(session_id, None)

    async def _push_session(self, session_id: str, event: str, data: dict) -> None:
        payload = {"event": event, "data": data}
        for q in list(self._subscribers.get(session_id, ())):
            _queue_put_drop_oldest(q, payload)

    async def broadcast_settings(self, settings_data: dict) -> None:
        payload = {"event": "settings_updated", "data": settings_data}
        for subs in list(self._subscribers.values()):
            for q in list(subs):
                _queue_put_drop_oldest(q, payload)

    async def _emit_job(self, job: DownloadJob) -> None:
        if job.id not in self._jobs:
            return
        job.updated_at = time.time()
        await self._push_session(job.session_id, "job_updated", job.to_dict())

    # ── Queue Snapshots & Accessors ───────────────────────────────────────

    def get_session_snapshot(self, session_id: str) -> dict:
        jobs = [j.to_dict() for j in self._jobs.values() if j.session_id == session_id]
        jobs.sort(key=lambda x: x["created_at"], reverse=True)
        groups = [g.to_dict() for g in self._playlist_groups.values() if g.session_id == session_id]
        groups.sort(key=lambda x: x["created_at"], reverse=True)
        return {"jobs": jobs, "playlists": groups}

    def get_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        job = self._jobs.get(job_id)
        if job and job.session_id == session_id:
            return job
        return None

    def get_playlist_group(self, session_id: str, group_id: str) -> PlaylistGroup | None:
        group = self._playlist_groups.get(group_id)
        if group and group.session_id == session_id:
            return group
        return None

    def get_playlist_downloadable_jobs(self, session_id: str, group_id: str) -> list[DownloadJob]:
        jobs = [
            j
            for j in self._jobs.values()
            if j.session_id == session_id
            and j.playlist_group_id == group_id
            and j.status in {"ready", "downloaded"}
            and j.filename
        ]
        jobs.sort(key=lambda j: (j.playlist_index or 0, j.created_at))
        return jobs

    # ── Enqueuing Downloads ───────────────────────────────────────────────

    async def enqueue(self, session_id: str, req: CreateDownloadRequest) -> dict:
        url = req.url.strip()
        await validate_url_target_async(url, allow_private=self._config.allow_private_urls)

        resolution = req.resolution.strip().lower()
        if resolution != "best":
            if not resolution.isdigit() or not (144 <= int(resolution) <= 8640):
                raise ValueError("Invalid resolution value.")

        clip_start = parse_timestamp_seconds(req.clip_start)
        clip_end = parse_timestamp_seconds(req.clip_end)
        if clip_start is not None and clip_end is not None and clip_end <= clip_start:
            raise ValueError("Clip end time must be greater than start time.")

        transcode_preset = req.transcode_preset if req.mode == "video" else "none"

        created_jobs: list[DownloadJob] = []
        created_group: PlaylistGroup | None = None

        if req.download_playlist:
            if not req.playlist_entries:
                raise ValueError("No valid videos selected in playlist.")
            if len(req.playlist_entries) > MAX_PLAYLIST_ENTRIES:
                raise ValueError(f"Playlists are limited to {MAX_PLAYLIST_ENTRIES} videos per request.")
            valid_entries = [e for e in req.playlist_entries if is_valid_http_url(e.url)]
            if not valid_entries:
                raise ValueError("No valid videos selected in playlist.")

            if not self._config.allow_private_urls:
                checked_hosts: set[tuple[str, int]] = set()
                for entry in valid_entries:
                    e_url = entry.url.strip()
                    p = urlparse(e_url)
                    default_port = 443 if p.scheme == "https" else 80
                    port = p.port if p.port is not None else default_port
                    key = ((p.hostname or "").lower(), port)
                    if key in checked_hosts:
                        continue
                    await validate_url_target_async(e_url, allow_private=False)
                    checked_hosts.add(key)

            parsed_entries: list[dict] = []
            for idx, entry in enumerate(valid_entries, start=1):
                entry_url = entry.url.strip()
                pl_idx = entry.index if entry.index is not None else idx
                dur_val = _safe_positive_duration(entry.duration)
                thumb, thumb_proxy = self._accept_client_thumbnail(session_id, entry.thumbnail)
                parsed_entries.append(
                    {
                        "url": entry_url,
                        "index": pl_idx,
                        "title": (entry.title or entry_url).strip()[:300] or entry_url[:300],
                        "thumbnail": thumb,
                        "thumbnail_proxy": thumb_proxy,
                        "duration": dur_val,
                    }
                )

            # Atomic capacity check + synchronous insertion (no await between check and dict writes)
            self._check_job_capacity(session_id, len(parsed_entries))
            group_id = str(uuid.uuid4())
            created_group = PlaylistGroup(
                id=group_id,
                session_id=session_id,
                title=(req.playlist_title or "Playlist").strip()[:200],
                url=url,
            )
            self._playlist_groups[group_id] = created_group

            for item in parsed_entries:
                job = DownloadJob(
                    id=str(uuid.uuid4()),
                    session_id=session_id,
                    url=item["url"],
                    site_key=normalize_site_key(item["url"]),
                    mode=req.mode,
                    resolution=resolution,
                    video_container=req.video_container,
                    audio_format=req.audio_format,
                    transcode_preset=transcode_preset,
                    playlist_group_id=group_id,
                    playlist_title=created_group.title,
                    playlist_index=item["index"],
                    title=item["title"],
                    thumbnail=item["thumbnail"],
                    thumbnail_proxy=item["thumbnail_proxy"],
                    duration=item["duration"],
                    source_duration=item["duration"],
                )
                self._jobs[job.id] = job
                created_jobs.append(job)

            await self._push_session(session_id, "playlist_added", created_group.to_dict())
            for job in created_jobs:
                await self._emit_job(job)
        else:
            # Atomic capacity check + synchronous insertion
            self._check_job_capacity(session_id, 1)
            safe_dur = _safe_positive_duration(req.duration)
            thumb, thumb_proxy = self._accept_client_thumbnail(session_id, req.thumbnail)
            job = DownloadJob(
                id=str(uuid.uuid4()),
                session_id=session_id,
                url=url,
                site_key=normalize_site_key(url),
                mode=req.mode,
                resolution=resolution,
                video_container=req.video_container,
                audio_format=req.audio_format,
                transcode_preset=transcode_preset,
                clip_start=None if req.is_live else clip_start,
                clip_end=None if req.is_live else clip_end,
                exact_cut=False if req.is_live else bool(req.exact_cut),
                is_live=bool(req.is_live),
                live_from_start=bool(req.live_from_start) if req.is_live else False,
                max_duration_seconds=(
                    min(req.max_duration_seconds, self._config.max_live_duration_seconds)
                    if req.is_live and req.max_duration_seconds
                    else None
                ),
                title=req.title.strip()[:300] if req.title else None,
                thumbnail=thumb,
                thumbnail_proxy=thumb_proxy,
                duration=safe_dur,
                source_duration=safe_dur,
            )
            self._jobs[job.id] = job
            created_jobs.append(job)
            await self._emit_job(job)

        await self._schedule_downloads()
        return {
            "jobs": [j.to_dict() for j in created_jobs],
            "playlist": created_group.to_dict() if created_group else None,
        }

    # ── Fair Global + Per-Site Scheduling ─────────────────────────────────

    def _active_counts_by_site(self) -> Counter[str]:
        counts: Counter[str] = Counter()
        for job_id in self._active_downloads:
            job = self._jobs.get(job_id)
            if job:
                counts[job.site_key] += 1
        return counts

    def _pick_next_queued_job(self) -> DownloadJob | None:
        if len(self._active_downloads) >= self._config.max_concurrent_downloads:
            return None

        active_per_site = self._active_counts_by_site()
        eligible_by_site: dict[str, list[DownloadJob]] = {}

        for job in self._jobs.values():
            if job.status != "queued" or job.id in self._active_downloads:
                continue
            if active_per_site[job.site_key] >= self._config.max_concurrent_per_site:
                continue
            eligible_by_site.setdefault(job.site_key, []).append(job)

        if not eligible_by_site:
            return None

        for jobs in eligible_by_site.values():
            jobs.sort(key=lambda j: j.created_at)

        # Maintain round-robin rotation across sites so different websites always make fair progress
        for site in list(self._site_rr_order):
            if site not in eligible_by_site:
                self._site_rr_order.remove(site)
        for site in sorted(eligible_by_site.keys()):
            if site not in self._site_rr_order:
                self._site_rr_order.append(site)

        chosen_site = self._site_rr_order.popleft()
        self._site_rr_order.append(chosen_site)

        # Within chosen site, pick oldest job (preferring a session not already dominating this site)
        candidates = eligible_by_site[chosen_site]
        active_sessions_on_site = {
            self._jobs[jid].session_id
            for jid in self._active_downloads
            if jid in self._jobs and self._jobs[jid].site_key == chosen_site
        }
        for job in candidates:
            if job.session_id not in active_sessions_on_site:
                return job
        return candidates[0]

    async def _schedule_downloads(self) -> None:
        if self._shutting_down:
            return
        async with self._scheduler_lock:
            if self._shutting_down:
                return
            while len(self._active_downloads) < self._config.max_concurrent_downloads:
                next_job = self._pick_next_queued_job()
                if next_job is None:
                    break
                next_job.status = "starting"
                next_job.error = None
                next_job.error_details = None
                next_job.progress = 0.0
                next_job.speed = None
                next_job.eta = None
                await self._emit_job(next_job)
                task = asyncio.create_task(self._run_download_job(next_job), name=f"dl-{next_job.id[:8]}")
                self._active_downloads[next_job.id] = task

    async def _schedule_transcodes(self) -> None:
        if self._shutting_down:
            return
        async with self._scheduler_lock:
            if self._shutting_down:
                return
            while (
                len(self._active_transcodes) < self._config.max_concurrent_transcodes
                and self._transcode_queue
            ):
                job_id = self._transcode_queue.popleft()
                job = self._jobs.get(job_id)
                if not job or job.status != "transcoding" or job_id in self._active_transcodes:
                    continue
                task = asyncio.create_task(self._run_transcode_job(job), name=f"xc-{job.id[:8]}")
                self._active_transcodes[job_id] = task

    # ── yt-dlp Command Builder ────────────────────────────────────────────

    def build_ytdlp_command(
        self,
        job: DownloadJob,
        directory: Path,
        cookie_path: Path | None,
        info_json_path: Path | None = None,
        impersonate: str | None = None,
        *,
        command_prefix: list[str] | None = None,
        proxy_url: str | None = None,
    ) -> list[str]:
        escaped_dir = str(directory).replace("%", "%%")
        output_template = f"{escaped_dir}{os.sep}%(title).150B [%(id)s].%(ext)s"
        prefix = command_prefix if command_prefix is not None else self._ytdlp.command_prefix()

        cmd = [
            *prefix,
            "--no-playlist",
            "--no-quiet",
            "--newline",
            "--progress",
            "--continue",
            "--no-warnings",
            "--no-simulate",
            "--windows-filenames",
            "--downloader-args",
            "ffmpeg:-stats -stats_period 0.35",
            "--print",
            "before_dl:YTDLP_META %(.{title,thumbnail,duration,is_live})j",
            "--progress-template",
            "download:YTDLP_PROG\t%(progress.status)s\t%(progress.downloaded_bytes)s\t%(progress.total_bytes)s\t%(progress.total_bytes_estimate)s\t%(progress.speed)s\t%(progress.eta)s\t%(progress.fragment_index)s\t%(progress.fragment_count)s\t%(progress.elapsed)s",
            "--progress-template",
            "postprocess:YTDLP_POST\t%(progress.status)s\t%(progress.postprocessor)s",
            "-o",
            output_template,
        ]

        if not job.is_live and self._config.max_download_filesize_mb > 0:
            cmd.extend(["--max-filesize", f"{self._config.max_download_filesize_mb}M"])

        if proxy_url:
            cmd.extend(["--proxy", proxy_url])

        if impersonate:
            cmd.extend(["--impersonate", impersonate])

        if cookie_path:
            cmd.extend(["--cookies", str(cookie_path)])

        if job.mode == "audio":
            cmd.extend(
                [
                    "-f",
                    "bestaudio/best",
                    "-x",
                    "--audio-format",
                    job.audio_format,
                    "--audio-quality",
                    "0",
                    "--embed-metadata",
                ]
            )
        else:
            if job.resolution == "best":
                fmt = "bestvideo*+bestaudio/best"
            else:
                h = int(job.resolution)
                fmt = f"bestvideo*[height<={h}]+bestaudio/best[height<={h}]/best"
            cmd.extend(["-f", fmt])
            if job.video_container in {"mp4", "mkv", "webm"}:
                cmd.extend(["--merge-output-format", job.video_container])

        if not job.is_live and (job.clip_start is not None or job.clip_end is not None):
            start_s = format_timestamp(job.clip_start or 0.0)
            end_s = format_timestamp(job.clip_end) if job.clip_end is not None else "inf"
            cmd.extend(["--download-sections", f"*{start_s}-{end_s}"])
            if job.exact_cut:
                cmd.append("--force-keyframes-at-cuts")

        if job.is_live:
            cmd.append("--hls-use-mpegts")
            if job.live_from_start:
                cmd.append("--live-from-start")

        if info_json_path:
            cmd.extend(["--load-info-json", str(info_json_path)])
        else:
            cmd.extend(["--", job.url])
        return cmd

    # ── Download Runner ───────────────────────────────────────────────────

    def _start_live_failsafe_timer(self, job: DownloadJob) -> None:
        if job.id in self._live_timers:
            return
        limit = job.max_duration_seconds or self._config.max_live_duration_seconds
        limit = min(limit, self._config.max_live_duration_seconds)

        async def _timer() -> None:
            try:
                await asyncio.sleep(limit)
                if job.id in self._active_downloads and job.id not in self._cancel_requested:
                    logger.info("Live recording %s reached max duration (%ds); triggering Stop & Save", job.id, limit)
                    await self.stop_and_save_job(job.session_id, job.id)
            except asyncio.CancelledError:
                pass

        self._live_timers[job.id] = asyncio.create_task(_timer(), name=f"live-cap-{job.id[:8]}")

    def _cancel_live_timer(self, job_id: str) -> None:
        t = self._live_timers.pop(job_id, None)
        if t and not t.done():
            t.cancel()

    async def _finalize_live_raw_file(self, job: DownloadJob, raw_file: Path, directory: Path) -> Path:
        """Remux a raw .ts/.part livestream capture cleanly into the requested video container or audio format."""
        stem = raw_file.name
        for suf in (".part", ".ts", ".mp4", ".mkv", ".webm"):
            if stem.lower().endswith(suf):
                stem = stem[: -len(suf)]
        stem = stem.strip() or f"livestream-{job.id[:8]}"

        if job.mode == "audio":
            ext = job.audio_format
            out_path = directory / f"{stem}.{ext}"
            tmp_out = directory / f".finalizing.{ext}"
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(raw_file),
                "-vn",
                *AUDIO_CODEC_ARGS[ext],
                str(tmp_out),
            ]
        else:
            ext = job.video_container if job.video_container in {"mp4", "mkv", "webm"} else "mp4"
            out_path = directory / f"{stem}.{ext}"
            tmp_out = directory / f".finalizing.{ext}"
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw_file), "-c", "copy"]
            if ext == "mp4":
                cmd.extend(["-movflags", "+faststart"])
            cmd.append(str(tmp_out))

        async def _run_remux(args: list[str], tmp_target: Path) -> tuple[int, bytes]:
            await asyncio.to_thread(tmp_target.unlink, True)
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            self._active_procs[job.id] = proc
            assert proc.stdout is not None and proc.stderr is not None
            stdout_task = asyncio.create_task(_read_bounded_bytes(proc.stdout, 65536))
            stderr_task = asyncio.create_task(_read_bounded_bytes(proc.stderr, MAX_REMUX_STDERR_BYTES))
            try:
                _, stderr_b = await asyncio.wait_for(
                    asyncio.gather(stdout_task, stderr_task),
                    timeout=LIVE_REMUX_TIMEOUT_SECONDS,
                )
                await asyncio.wait_for(proc.wait(), timeout=10.0)
                return proc.returncode or 0, stderr_b
            except asyncio.TimeoutError:
                stdout_task.cancel()
                stderr_task.cancel()
                await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                await terminate_process_group(proc, signal.SIGTERM, grace_seconds=2.0)
                await asyncio.to_thread(tmp_target.unlink, True)
                return 124, b"Livestream finalization timed out."
            except BaseException:
                stdout_task.cancel()
                stderr_task.cancel()
                await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                if proc.returncode is None:
                    await terminate_process_group(proc, signal.SIGTERM, grace_seconds=2.0)
                await asyncio.to_thread(tmp_target.unlink, True)
                raise

        rc, stderr_b = await _run_remux(cmd, tmp_out)
        if job.id in self._cancel_requested:
            await asyncio.to_thread(tmp_out.unlink, True)
            raise asyncio.CancelledError()
        ok1 = await asyncio.to_thread(lambda: rc == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0)
        if ok1:
            await asyncio.to_thread(os.replace, tmp_out, out_path)
            if out_path != raw_file:
                await asyncio.to_thread(raw_file.unlink, True)
            return out_path
        await asyncio.to_thread(tmp_out.unlink, True)

        # Fallback: remux into .mkv with stream copy if MP4/WebM codec mismatch occurred
        mkv_path = directory / f"{stem}.mkv"
        tmp_mkv = directory / ".finalizing.mkv"
        rc2, _ = await _run_remux(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw_file), "-c", "copy", str(tmp_mkv)],
            tmp_mkv,
        )
        if job.id in self._cancel_requested:
            await asyncio.to_thread(tmp_mkv.unlink, True)
            raise asyncio.CancelledError()
        ok2 = await asyncio.to_thread(lambda: rc2 == 0 and tmp_mkv.is_file() and tmp_mkv.stat().st_size > 0)
        if ok2:
            await asyncio.to_thread(os.replace, tmp_mkv, mkv_path)
            if mkv_path != raw_file:
                await asyncio.to_thread(raw_file.unlink, True)
            return mkv_path
        await asyncio.to_thread(tmp_mkv.unlink, True)

        # Last resort: rename raw recording without .part suffix
        if raw_file.name.endswith(".part"):
            fallback = directory / raw_file.name[:-5]
            await asyncio.to_thread(os.replace, raw_file, fallback)
            return fallback
        err_msg = stderr_b.decode("utf-8", errors="replace").strip()
        logger.warning("Live remux fallback used for %s (%s)", job.id, err_msg)
        return raw_file

    async def _run_download_job(self, job: DownloadJob) -> None:
        directory = self.job_dir(job.id)
        await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
        cookie_path: Path | None = None
        info_json_path: Path | None = None
        stderr_lines: deque[str] = deque(maxlen=40)

        active_proxy = None if self._config.allow_private_urls else self._egress_proxy
        proxy_url = active_proxy.proxy_url if active_proxy is not None else None

        async def _exec_ytdlp(cmd: list[str]) -> int:
            base_env = {**os.environ, "PYTHONUNBUFFERED": "1"}
            env = active_proxy.subprocess_env(base_env) if active_proxy is not None else base_env
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            self._active_procs[job.id] = proc

            if job.is_live:
                job.status = "recording"
                job.elapsed_recording = 0.0
                self._start_live_failsafe_timer(job)
                await self._emit_job(job)

            last_emit = 0.0
            live_started_at = time.monotonic()
            # Track per-stream progress for dual-stream DASH downloads (prefixed "1: ", "2: ")
            stream_stats: dict[int, dict] = {}
            last_ff_bytes = 0
            last_ff_time = time.monotonic()

            async def _handle_output_line(raw_text: str, is_stderr: bool) -> None:
                nonlocal last_emit, last_ff_bytes, last_ff_time

                # Strip optional multiline stream prefix added by BreaklineStatusPrinter ("1: ", "2: ")
                stream_idx = 0
                line = raw_text
                m_idx = MULTILINE_PREFIX_RE.match(raw_text)
                if m_idx:
                    remainder = raw_text[m_idx.end() :]
                    if remainder.startswith(("YTDLP_PROG\t", "YTDLP_POST\t", "YTDLP_META ")):
                        stream_idx = int(m_idx.group("idx"))
                        line = remainder

                if not is_stderr and line.startswith("YTDLP_META "):
                    try:
                        meta = json.loads(line[len("YTDLP_META ") :])
                    except json.JSONDecodeError:
                        return
                    if isinstance(meta, dict):
                        title = meta.get("title")
                        if isinstance(title, str) and title.strip() and title.strip() != "NA":
                            job.title = title.strip()[:300]
                        thumb = _sanitize_thumbnail(meta.get("thumbnail"))
                        if thumb:
                            job.thumbnail = thumb
                            if self._thumb_signer is not None:
                                job.thumbnail_proxy = self._thumb_signer.register_and_sign(job.session_id, thumb)
                        dur = _safe_positive_duration(meta.get("duration"))
                        if dur is not None:
                            job.duration = dur
                            job.source_duration = dur
                        if bool(meta.get("is_live")) and not job.is_live:
                            job.is_live = True
                            job.status = "recording"
                            self._start_live_failsafe_timer(job)
                        elif job.status == "starting":
                            job.status_detail = "Connecting to media stream…"
                        await self._emit_job(job)
                    return

                if line.startswith("YTDLP_POST\t"):
                    job.status = "processing"
                    job.status_detail = "Merging / finalizing media…"
                    job.progress = 100.0
                    job.speed = None
                    job.eta = None
                    await self._emit_job(job)
                    return

                if line.startswith("YTDLP_PROG\t"):
                    parts = line.split("\t")
                    if len(parts) < 10:
                        return
                    p_status = parts[1]
                    downloaded = _safe_int(parts[2]) or 0
                    total = _safe_int(parts[3]) or _safe_int(parts[4])
                    speed = _safe_float(parts[5])
                    eta = _safe_float(parts[6])
                    frag_idx = _safe_int(parts[7])
                    frag_cnt = _safe_int(parts[8])
                    elapsed = _safe_float(parts[9])

                    if stream_idx > 0:
                        stream_stats[stream_idx] = {
                            "status": p_status,
                            "downloaded": downloaded,
                            "total": total or (downloaded if p_status == "finished" else 0),
                            "speed": speed or 0.0 if p_status != "finished" else 0.0,
                            "eta": eta if p_status != "finished" else 0.0,
                            "frag_idx": frag_idx or 0,
                            "frag_cnt": frag_cnt or 0,
                        }

                    now = time.monotonic()
                    if p_status != "finished" and now - last_emit < 0.25:
                        return
                    last_emit = now

                    if stream_idx > 0 and len(stream_stats) > 1:
                        is_done = all(st["status"] == "finished" for st in stream_stats.values())
                        cur_dl = sum(st["downloaded"] for st in stream_stats.values())
                        cur_tot = sum(st["total"] for st in stream_stats.values()) or None
                        cur_spd = sum(st["speed"] for st in stream_stats.values()) or None
                        etas = [st["eta"] for st in stream_stats.values() if st["eta"] is not None]
                        cur_eta = max(etas) if etas else None
                        cur_fidx = sum(st["frag_idx"] for st in stream_stats.values())
                        cur_fcnt = sum(st["frag_cnt"] for st in stream_stats.values())
                    else:
                        is_done = p_status == "finished"
                        cur_dl = downloaded
                        cur_tot = total
                        cur_spd = speed
                        cur_eta = eta
                        cur_fidx = frag_idx or 0
                        cur_fcnt = frag_cnt or 0

                    job.downloaded_bytes = cur_dl
                    job.speed = cur_spd
                    job.status_detail = None

                    if job.is_live:
                        job.total_bytes = cur_tot
                        job.eta = cur_eta
                        job.status = "recording"
                        job.elapsed_recording = elapsed if elapsed is not None else (now - live_started_at)
                        job.progress = None
                    elif is_done:
                        job.total_bytes = cur_tot
                        job.status = "downloading"
                        job.progress = 100.0
                        job.speed = None
                        job.eta = None
                    else:
                        job.status = "downloading"
                        is_clip = job.clip_start is not None or job.clip_end is not None
                        clip_dur = _clip_duration_seconds(job) if is_clip else None
                        clip_ratio = (
                            (clip_dur / job.duration)
                            if (clip_dur and job.duration and job.duration > 0 and clip_dur < job.duration)
                            else None
                        )
                        if clip_ratio is not None:
                            if cur_tot and cur_tot > 0:
                                job.full_video_bytes = cur_tot
                            if cur_fcnt > 0 and cur_fidx > 0:
                                job.progress = min(99.9, round(cur_fidx * 100.0 / cur_fcnt, 1))
                                if cur_dl > 0:
                                    job.total_bytes = max(cur_dl, int(cur_dl * cur_fcnt / cur_fidx))
                                elif cur_tot and cur_tot > 0:
                                    job.total_bytes = max(cur_dl, int(cur_tot * clip_ratio))
                                job.eta = (
                                    max(0.0, (job.total_bytes - cur_dl) / cur_spd)
                                    if (job.total_bytes and cur_spd and cur_spd > 0)
                                    else None
                                )
                            elif cur_tot and cur_tot > 0:
                                est_clip = max(cur_dl, int(cur_tot * clip_ratio))
                                job.total_bytes = est_clip
                                job.progress = min(99.9, round(cur_dl * 100.0 / est_clip, 1))
                                job.eta = (
                                    max(0.0, (est_clip - cur_dl) / cur_spd)
                                    if (cur_spd and cur_spd > 0)
                                    else None
                                )
                            else:
                                job.total_bytes = None
                                job.progress = None
                                job.eta = None
                        else:
                            job.total_bytes = cur_tot
                            job.eta = cur_eta
                            if cur_tot and cur_tot > 0:
                                job.progress = min(100.0, round(cur_dl * 100.0 / cur_tot, 1))
                            elif cur_fcnt > 0 and cur_fidx > 0:
                                job.progress = min(100.0, round(cur_fidx * 100.0 / cur_fcnt, 1))
                            else:
                                job.progress = None

                    await self._emit_job(job)
                    return

                # Parse FFmpegFD live progress lines on stderr (used for clips, livestreams, encrypted/non-native HLS)
                if is_stderr:
                    dur_m = FFMPEG_DURATION_RE.search(line)
                    if dur_m and not job.duration:
                        parsed_dur = (
                            int(dur_m.group("h")) * 3600
                            + int(dur_m.group("m")) * 60
                            + float(dur_m.group("s"))
                        )
                        if parsed_dur > 0:
                            job.duration = parsed_dur
                            if not job.source_duration:
                                job.source_duration = parsed_dur

                    ff_prog = parse_ffmpeg_progress_line(line)
                    if ff_prog is not None:
                        now = time.monotonic()
                        if now - last_emit < 0.25:
                            return
                        dt = max(0.05, now - last_ff_time)
                        last_emit = now
                        last_ff_time = now

                        size_b = ff_prog.get("size_bytes")
                        if size_b is not None and size_b >= 0:
                            if size_b > last_ff_bytes:
                                job.speed = (size_b - last_ff_bytes) / dt
                                last_ff_bytes = size_b
                            job.downloaded_bytes = size_b
                        elif "bitrate_bps" in ff_prog and "speed_x" in ff_prog:
                            job.speed = ff_prog["bitrate_bps"] * ff_prog["speed_x"]

                        t_sec = ff_prog.get("time_seconds")
                        spd_x = ff_prog.get("speed_x")
                        job.status_detail = None

                        if job.is_live:
                            job.status = "recording"
                            job.elapsed_recording = t_sec if t_sec is not None else (now - live_started_at)
                            job.progress = None
                        else:
                            job.status = "downloading"
                            is_clip = job.clip_start is not None or job.clip_end is not None
                            clip_dur = _clip_duration_seconds(job) if is_clip else None
                            target_dur = clip_dur or job.duration
                            if t_sec is not None and target_dur and target_dur > 0:
                                pct = min(99.9, round(t_sec * 100.0 / target_dur, 1))
                                job.progress = pct
                                if size_b and pct > 2.0:
                                    est_total = int(size_b * 100.0 / pct)
                                    job.total_bytes = est_total
                                    if (
                                        clip_dur
                                        and job.duration
                                        and job.duration > clip_dur
                                        and not job.full_video_bytes
                                    ):
                                        job.full_video_bytes = int(est_total * job.duration / clip_dur)
                                if spd_x and spd_x > 0:
                                    job.eta = max(0.0, (target_dur - t_sec) / spd_x)
                        await self._emit_job(job)
                        return

                    stderr_lines.append(line)
                    return

                # Surface helpful yt-dlp startup phase messages while status == "starting"
                if job.status == "starting":
                    detail: str | None = None
                    low = line.lower()
                    if "solving js" in low or "n challenge" in low:
                        detail = "Solving JS challenge (Deno)…"
                    elif "downloading webpage" in low or "extracting url" in low:
                        detail = "Fetching page info…"
                    elif (
                        "downloading player" in low
                        or "downloading android" in low
                        or "downloading tv" in low
                        or "downloading m3u8" in low
                        or "downloading mpd" in low
                    ):
                        detail = "Loading stream manifest…"
                    elif line.startswith("[info]") and "downloading" in low:
                        detail = "Starting stream transfer…"
                    if detail and detail != job.status_detail:
                        job.status_detail = detail
                        await self._emit_job(job)

            async def _drain_stream(stream: asyncio.StreamReader, is_stderr: bool) -> None:
                async for text in _iter_stream_lines(stream):
                    await _handle_output_line(text, is_stderr=is_stderr)

            assert proc.stdout is not None and proc.stderr is not None
            await asyncio.gather(
                _drain_stream(proc.stdout, is_stderr=False),
                _drain_stream(proc.stderr, is_stderr=True),
            )
            return await proc.wait()

        try:
            # Re-validate target URL right before execution (defends against DNS rebinding while queued)
            await validate_url_target_async(job.url, allow_private=self._config.allow_private_urls)
            await asyncio.to_thread(self._check_free_disk_sync)

            # Write temporary per-job cookies to local /data/tmp (never onto a separate/NAS downloads mount)
            cookie_path = await asyncio.to_thread(
                self._cookies.build_job_cookie_file, job.session_id, job.url, self._config.tmp_dir
            )
            if cookie_path:
                self._active_tmp_names.add(cookie_path.name)

            # Reuse cached probe info JSON when available (skips webpage fetch & Deno JS re-solving!)
            used_cached_info = False
            if not job.is_live and self._probe_cache is not None:
                raw_cached = self._probe_cache.get_raw_json(job.session_id, job.url)
                if raw_cached is not None:
                    info_json_path = self._config.tmp_dir / f".info-{job.id}.json"
                    await asyncio.to_thread(write_private_file, info_json_path, raw_cached, 0o600)
                    self._active_tmp_names.add(info_json_path.name)
                    used_cached_info = True

            with self._ytdlp.acquire_command_prefix() as prefix:
                cmd = self.build_ytdlp_command(
                    job,
                    directory,
                    cookie_path,
                    info_json_path=info_json_path,
                    command_prefix=prefix,
                    proxy_url=proxy_url,
                )
                logger.info(
                    "Starting yt-dlp job %s (%s, site=%s, cached_probe=%s, cookies=%s)",
                    job.id,
                    job.mode,
                    job.site_key,
                    used_cached_info,
                    cookie_path is not None,
                )

                rc = await _exec_ytdlp(cmd)

                # Transparent fallback if cached probe info expired or failed for any reason
                if (
                    used_cached_info
                    and rc != 0
                    and job.id not in self._cancel_requested
                    and job.id not in self._stop_save_requested
                ):
                    logger.info("Cached probe info failed for %s (rc=%s); retrying with live URL", job.id, rc)
                    if self._probe_cache is not None:
                        self._probe_cache.evict(job.session_id, job.url)
                    stderr_lines.clear()
                    fallback_cmd = self.build_ytdlp_command(
                        job,
                        directory,
                        cookie_path,
                        info_json_path=None,
                        command_prefix=prefix,
                        proxy_url=proxy_url,
                    )
                    rc = await _exec_ytdlp(fallback_cmd)

                # Retry once with curl_cffi browser TLS impersonation on HTTP 403 / Cloudflare / Reddit API blocks
                if (
                    rc != 0
                    and job.id not in self._cancel_requested
                    and job.id not in self._stop_save_requested
                    and self._ytdlp.has_impersonate_support()
                    and should_retry_with_impersonate("\n".join(stderr_lines))
                ):
                    logger.info("Job %s hit bot/403 block (rc=%s); retrying with browser impersonation", job.id, rc)
                    if self._probe_cache is not None:
                        self._probe_cache.evict(job.session_id, job.url)
                    stderr_lines.clear()
                    impersonate_cmd = self.build_ytdlp_command(
                        job,
                        directory,
                        cookie_path,
                        info_json_path=None,
                        impersonate=IMPERSONATE_FALLBACK_TARGET,
                        command_prefix=prefix,
                        proxy_url=proxy_url,
                    )
                    rc = await _exec_ytdlp(impersonate_cmd)

            self._cancel_live_timer(job.id)

            # Case 1: User cancelled
            if job.id in self._cancel_requested:
                job.status = "cancelled"
                job.speed = None
                job.eta = None
                job.resumable = False if job.is_live else await asyncio.to_thread(has_resumable_parts, directory)
                await self._emit_job(job)
                logger.info("Job %s cancelled (resumable=%s)", job.id, job.resumable)
                return

            # Case 2: Livestream Stop & Save
            if job.id in self._stop_save_requested:
                job.status = "processing"
                job.speed = None
                job.eta = None
                await self._emit_job(job)

                payload = await asyncio.to_thread(find_payload, directory)
                needs_finalize = (
                    payload is None
                    or payload.suffix.lower() == ".ts"
                    or (job.mode == "audio" and payload.suffix.lower() != f".{job.audio_format}")
                )
                if needs_finalize:
                    raw_rec = payload or await asyncio.to_thread(find_raw_live_recording, directory)
                    if raw_rec is None:
                        raise RuntimeError("No livestream media was recorded before stopping.")
                    payload = await self._finalize_live_raw_file(job, raw_rec, directory)
                if job.id in self._cancel_requested:
                    raise asyncio.CancelledError()
                await self._on_download_payload_ready(job, payload)
                return

            # Case 3: Normal completion or failure
            if rc != 0:
                details = "\n".join(stderr_lines).strip()
                err_lines = [ln for ln in stderr_lines if ln.startswith("ERROR:")]
                summary = (
                    err_lines[-1]
                    if err_lines
                    else (stderr_lines[-1] if stderr_lines else f"yt-dlp exited with code {rc}")
                )
                raise RuntimeError(summary + ("\n\n" + details if details and details != summary else ""))

            payload = await asyncio.to_thread(find_payload, directory)
            if payload is None:
                raise RuntimeError("Download finished without producing a media file.")

            await self._on_download_payload_ready(job, payload)

        except asyncio.CancelledError:
            proc = self._active_procs.get(job.id)
            if proc and proc.returncode is None:
                await terminate_process_group(proc, signal.SIGINT, grace_seconds=2.0)
            job.status = "cancelled"
            job.speed = None
            job.eta = None
            job.resumable = False if job.is_live else await asyncio.to_thread(has_resumable_parts, directory)
            await self._emit_job(job)
        except Exception as exc:
            logger.exception("Download job %s failed", job.id)
            raw_msg = self._sanitize_error(str(exc).strip())
            lines = [ln for ln in raw_msg.splitlines() if ln.strip()]
            job.status = "failed"
            job.speed = None
            job.eta = None
            job.error = lines[0][:240] if lines else "Download failed."
            job.error_details = raw_msg[:4000] if raw_msg else None
            job.resumable = False if job.is_live else await asyncio.to_thread(has_resumable_parts, directory)
            await self._emit_job(job)
        finally:
            self._cancel_live_timer(job.id)
            if cookie_path:
                self._active_tmp_names.discard(cookie_path.name)
                await asyncio.to_thread(cookie_path.unlink, True)
            if info_json_path:
                self._active_tmp_names.discard(info_json_path.name)
                await asyncio.to_thread(info_json_path.unlink, True)
            self._active_procs.pop(job.id, None)
            self._active_downloads.pop(job.id, None)
            self._cancel_requested.discard(job.id)
            self._stop_save_requested.discard(job.id)
            if job.id not in self._jobs:
                await asyncio.to_thread(_remove_dir_silent, directory)
            if not self._shutting_down:
                self._spawn_bg(self._schedule_downloads(), name="sched-dl")

    async def _on_download_payload_ready(self, job: DownloadJob, payload: Path) -> None:
        size = (await asyncio.to_thread(payload.stat)).st_size
        job.filename = payload.name
        job.original_filename = payload.name
        job.final_size = size
        job.original_size = size
        job.speed = None
        job.eta = None
        job.resumable = False

        if job.clip_start is not None or job.clip_end is not None:
            if not job.source_duration and job.duration:
                job.source_duration = job.duration
            expected_clip = _clip_duration_seconds(job)
            probed = await ffprobe_media(payload)
            if probed.duration is not None:
                job.duration = probed.duration
            elif expected_clip is not None:
                job.duration = expected_clip
        elif job.is_live or job.duration is None:
            probed = await ffprobe_media(payload)
            if probed.duration is not None:
                job.duration = probed.duration
                if job.source_duration is None or job.is_live:
                    job.source_duration = probed.duration

        if job.mode == "video" and job.transcode_preset in {"balanced", "compact"}:
            job.status = "transcoding"
            job.progress = 0.0
            job.transcode_speed = None
            job.transcode_requested_post = False
            await self._emit_job(job)
            self._transcode_queue.append(job.id)
            await self._schedule_transcodes()
            return

        job.status = "ready"
        job.status_detail = None
        job.progress = 100.0
        job.completed_at = time.time()
        await self._emit_job(job)
        logger.info("Job %s ready: %s (%d bytes)", job.id, payload.name, size)

    # ── HEVC Transcode Runner ─────────────────────────────────────────────

    async def _run_transcode_job(self, job: DownloadJob) -> None:
        directory = self.job_dir(job.id)
        try:
            # Always transcode from the preserved original file when available (avoids double-compression!)
            source_path = await asyncio.to_thread(self._resolve_job_file, job, prefer_original=True)
            if not source_path:
                raise RuntimeError("Video file is no longer available on disk.")
            if not job.original_filename:
                job.original_filename = source_path.name
                job.original_size = (await asyncio.to_thread(source_path.stat)).st_size

            prev_active_name = job.filename
            preset: PresetName = "compact" if job.transcode_preset == "compact" else "balanced"

            async def _on_progress(pct: float | None, spd: str | None, eta: float | None) -> None:
                job.progress = pct
                job.transcode_speed = spd
                job.eta = eta
                await self._emit_job(job)

            def _on_started(proc: asyncio.subprocess.Process) -> None:
                self._active_procs[job.id] = proc

            async with self._cpu_encode_sem:
                new_path = await run_hevc_transcode(
                    source_path,
                    preset=preset,
                    threads=self._config.transcode_threads,
                    keep_source=True,
                    timeout_seconds=float(self._config.transcode_timeout_seconds),
                    on_progress=_on_progress,
                    on_process_started=_on_started,
                )

            # Remove a superseded prior transcoded file (while keeping original_filename intact!)
            if (
                prev_active_name
                and prev_active_name != job.original_filename
                and prev_active_name != new_path.name
            ):
                await asyncio.to_thread((directory / prev_active_name).unlink, True)

            job.filename = new_path.name
            job.final_size = (await asyncio.to_thread(new_path.stat)).st_size
            job.transcoded_preset = preset
            job.transcode_speed = None
            job.eta = None
            job.progress = 100.0
            job.status = "ready"
            job.completed_at = time.time()
            await self._emit_job(job)
            logger.info(
                "Transcode %s (%s) complete: %s (%s -> %s bytes, original kept)",
                job.id,
                preset,
                new_path.name,
                job.original_size,
                job.final_size,
            )

        except asyncio.CancelledError:
            has_file = bool(job.filename and await asyncio.to_thread((directory / job.filename).is_file))
            if job.transcode_requested_post and has_file:
                job.status = job.pre_transcode_status
                job.progress = 100.0
                job.transcode_speed = None
                job.eta = None
                job.transcode_preset = job.transcoded_preset or "none"  # type: ignore[assignment]
                job.transcode_requested_post = False
            else:
                job.status = "cancelled"
                job.transcode_speed = None
                job.eta = None
                job.resumable = has_file
            await self._emit_job(job)
        except Exception as exc:
            logger.exception("Transcode job %s failed", job.id)
            clean_err = self._sanitize_error(str(exc))
            has_file = bool(job.filename and await asyncio.to_thread((directory / job.filename).is_file))
            if job.transcode_requested_post and has_file:
                job.status = job.pre_transcode_status
                job.progress = 100.0
                job.transcode_speed = None
                job.eta = None
                job.transcode_preset = job.transcoded_preset or "none"  # type: ignore[assignment]
                job.error = f"Transcode failed (original preserved): {clean_err[:200]}"
                job.transcode_requested_post = False
            else:
                job.status = "failed"
                job.error = f"Transcode failed: {clean_err[:200]}"
                job.error_details = clean_err[:4000]
            await self._emit_job(job)
        finally:
            self._active_procs.pop(job.id, None)
            self._active_transcodes.pop(job.id, None)
            self._cancel_requested.discard(job.id)
            if job.id not in self._jobs:
                await asyncio.to_thread(_remove_dir_silent, directory)
            if not self._shutting_down:
                self._spawn_bg(self._schedule_transcodes(), name="sched-xc")

    # ── Job Controls ──────────────────────────────────────────────────────

    async def cancel_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        job = self.get_job(session_id, job_id)
        if not job:
            return None

        if job.status == "queued":
            job.status = "cancelled"
            job.resumable = await asyncio.to_thread(has_resumable_parts, self.job_dir(job.id))
            await self._emit_job(job)
            return job

        if job.status in {"starting", "downloading", "recording", "processing"}:
            self._cancel_requested.add(job.id)
            self._cancel_live_timer(job.id)
            clip_task = self._active_clips.get(job.id)
            if clip_task and not clip_task.done():
                clip_task.cancel()
                return job
            proc = self._active_procs.get(job.id)
            if proc and proc.returncode is None:
                self._spawn_bg(
                    terminate_process_group(proc, signal.SIGINT, grace_seconds=3.0),
                    name=f"kill-{job.id[:8]}",
                )
            else:
                task = self._active_downloads.get(job.id)
                if task and not task.done():
                    task.cancel()
            return job

        if job.status == "transcoding":
            self._cancel_requested.add(job.id)
            try:
                self._transcode_queue.remove(job.id)
                has_file = bool(
                    job.filename and await asyncio.to_thread((self.job_dir(job.id) / job.filename).is_file)
                )
                if job.transcode_requested_post and has_file:
                    job.status = job.pre_transcode_status
                    job.progress = 100.0
                    job.transcode_preset = job.transcoded_preset or "none"  # type: ignore[assignment]
                    job.transcode_requested_post = False
                else:
                    job.status = "cancelled"
                    job.resumable = has_file
                await self._emit_job(job)
                return job
            except ValueError:
                pass
            task = self._active_transcodes.get(job.id)
            if task and not task.done():
                task.cancel()
            return job

        return job

    async def stop_and_save_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        job = self.get_job(session_id, job_id)
        if not job:
            return None
        if job.status not in {"recording", "downloading"} or not job.is_live:
            raise ValueError("Stop & Save is only available for active livestream recordings.")

        self._stop_save_requested.add(job.id)
        self._cancel_live_timer(job.id)
        job.status = "processing"
        job.speed = None
        await self._emit_job(job)

        proc = self._active_procs.get(job.id)
        if proc and proc.returncode is None:
            # Graceful SIGINT allows yt-dlp to flush and finalize recorded MPEG-TS stream cleanly
            self._spawn_bg(
                terminate_process_group(proc, signal.SIGINT, grace_seconds=12.0),
                name=f"stop-save-{job.id[:8]}",
            )
        return job

    async def resume_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        job = self.get_job(session_id, job_id)
        if not job:
            return None
        if job.status not in {"cancelled", "failed"}:
            return job
        if job.from_live:
            raise ValueError("Cannot retry a clip created from a livestream recording.")

        directory = self.job_dir(job.id)
        # If an up-front transcode was cancelled AFTER download succeeded, resume straight into transcoding!
        has_downloaded_payload = bool(
            job.mode == "video"
            and job.transcode_preset in {"balanced", "compact"}
            and job.filename
            and await asyncio.to_thread((directory / job.filename).is_file)
        )
        if has_downloaded_payload:
            job.status = "transcoding"
            job.error = None
            job.error_details = None
            job.progress = 0.0
            await self._emit_job(job)
            self._transcode_queue.append(job.id)
            await self._schedule_transcodes()
            return job

        # Re-validate target URL before re-queuing (defends against policy changes or DNS rebinding)
        await validate_url_target_async(job.url, allow_private=self._config.allow_private_urls)
        if job.id not in self._jobs or job.status not in {"cancelled", "failed"}:
            return self.get_job(session_id, job_id)

        if job.is_live:
            # Live streams cannot resume partial .ts/.part fragments cleanly
            await asyncio.to_thread(_remove_dir_silent, directory)
            job.resumable = False

        job.status = "queued"
        job.error = None
        job.error_details = None
        job.speed = None
        job.eta = None
        job.completed_at = None
        await self._emit_job(job)
        await self._schedule_downloads()
        return job

    async def request_post_transcode(
        self,
        session_id: str,
        job_id: str,
        preset: Literal["balanced", "compact"],
    ) -> DownloadJob | None:
        job = self.get_job(session_id, job_id)
        if not job:
            return None
        if job.mode != "video":
            raise ValueError("Server-side transcoding is only available for video downloads.")
        if job.status not in {"ready", "downloaded"}:
            raise ValueError("Only completed video downloads can be transcoded.")
        if job.active_transfers > 0:
            raise ValueError("Cannot transcode while the file is currently being downloaded or clipped.")
        source_path = await asyncio.to_thread(self._resolve_job_file, job, prefer_original=True)
        if not source_path:
            raise ValueError("Media file is no longer available on disk.")
        # Re-verify state after thread hop
        if job.status not in {"ready", "downloaded"} or job.active_transfers > 0:
            raise ValueError("Cannot transcode while the file is busy or no longer ready.")

        if not job.original_filename:
            job.original_filename = source_path.name
        if not job.original_size:
            job.original_size = (await asyncio.to_thread(source_path.stat)).st_size
        job.pre_transcode_status = job.status
        job.transcode_preset = preset
        job.transcode_requested_post = True
        job.status = "transcoding"
        job.progress = 0.0
        job.transcode_speed = None
        job.eta = None
        job.error = None
        await self._emit_job(job)
        self._transcode_queue.append(job.id)
        await self._schedule_transcodes()
        return job

    async def create_clip_from_job(
        self,
        session_id: str,
        source_job_id: str,
        req: ClipJobRequest,
    ) -> DownloadJob | None:
        source = self.get_job(session_id, source_job_id)
        if not source:
            return None
        if source.status not in {"ready", "downloaded"}:
            raise ValueError("Only completed downloads can be clipped.")

        start_sec = parse_timestamp_seconds(req.clip_start)
        end_sec = parse_timestamp_seconds(req.clip_end)
        if start_sec is None and end_sec is None:
            raise ValueError("Please specify a clip start and/or end time.")
        eff_start = start_sec or 0.0
        if end_sec is not None and end_sec <= eff_start:
            raise ValueError("Clip end time must be greater than start time.")

        is_source_clip = source.clip_start is not None or source.clip_end is not None
        is_from_live = bool(source.is_live or source.from_live)
        full_duration = source.source_duration or (None if is_source_clip else source.duration)

        if full_duration is not None and eff_start >= full_duration:
            raise ValueError(
                f"Clip start ({format_timestamp(eff_start)}) exceeds video duration ({format_timestamp(full_duration)})."
            )

        raw_title = source.title or source.url
        base_title = re.sub(r"\s*\[Clip [^\]]+\]$", "", raw_title).strip() or raw_title

        local_source_job = source
        local_start = eff_start
        local_end = end_sec
        use_label_bounds = False

        if is_source_clip:
            src_start = source.clip_start or 0.0
            src_end = source.clip_end
            starts_before = eff_start < (src_start - 1e-3)
            ends_after = src_end is not None and (end_sec is None or end_sec > (src_end + 1e-3))
            exceeds_source_clip = starts_before or ends_after

            if exceeds_source_clip:
                if is_from_live:
                    parent = self.get_job(session_id, source.parent_job_id) if source.parent_job_id else None
                    parent_path = (
                        await asyncio.to_thread(
                            self._resolve_job_file, parent, prefer_original=(req.source_variant == "original")
                        )
                        if parent and parent.status in {"ready", "downloaded"}
                        else None
                    )
                    if not parent or not parent_path:
                        raise ValueError(
                            "Cannot expand a clip from a livestream recording after the full recording has been dismissed."
                        )
                    local_source_job = parent
                    local_start = eff_start
                    local_end = end_sec
                else:
                    await validate_url_target_async(source.url, allow_private=self._config.allow_private_urls)
                    # Atomic capacity check + synchronous insertion after all awaits
                    self._check_job_capacity(session_id, 1)
                    transcode_preset = (
                        source.transcoded_preset
                        if (
                            source.mode == "video"
                            and req.source_variant != "original"
                            and source.transcoded_preset in {"balanced", "compact"}
                        )
                        else "none"
                    )
                    redownload_job = DownloadJob(
                        id=str(uuid.uuid4()),
                        session_id=session_id,
                        url=source.url,
                        site_key=source.site_key,
                        mode=source.mode,
                        resolution=source.resolution,
                        video_container=source.video_container,
                        audio_format=source.audio_format,
                        transcode_preset=transcode_preset,  # type: ignore[arg-type]
                        clip_start=eff_start,
                        clip_end=end_sec,
                        exact_cut=bool(req.exact_cut),
                        status="queued",
                        title=base_title[:300],
                        thumbnail=source.thumbnail,
                        thumbnail_proxy=source.thumbnail_proxy,
                        duration=full_duration,
                        source_duration=full_duration,
                    )
                    self._jobs[redownload_job.id] = redownload_job
                    await self._emit_job(redownload_job)
                    await self._schedule_downloads()
                    logger.info(
                        "Re-downloading expanded clip %s from %s (%s–%s)",
                        redownload_job.id,
                        source.id,
                        format_timestamp(eff_start),
                        format_timestamp(end_sec) if end_sec is not None else "end",
                    )
                    return redownload_job
            else:
                local_start = max(0.0, eff_start - src_start)
                local_end = (end_sec - src_start) if end_sec is not None else None
                use_label_bounds = True

        source_path = await asyncio.to_thread(
            self._resolve_job_file, local_source_job, prefer_original=(req.source_variant == "original")
        )
        if not source_path:
            raise ValueError("Source media file is no longer available on disk.")
        if local_source_job.id not in self._jobs or local_source_job.status not in {"ready", "downloaded"}:
            raise ValueError("Source download is no longer available.")

        # Atomic capacity check + synchronous insertion + transfer-protection increment
        self._check_job_capacity(session_id, 1)
        start_label = format_timestamp(eff_start)
        end_label = format_timestamp(end_sec) if end_sec is not None else "end"

        clip_job = DownloadJob(
            id=str(uuid.uuid4()),
            session_id=session_id,
            url=source.url,
            site_key=source.site_key,
            mode=source.mode,
            resolution=source.resolution,
            video_container="mp4" if req.exact_cut and source.mode == "video" else source.video_container,
            audio_format=source.audio_format,
            clip_start=eff_start,
            clip_end=end_sec,
            exact_cut=bool(req.exact_cut),
            status="processing",
            title=f"{base_title} [Clip {start_label}–{end_label}]"[:300],
            thumbnail=source.thumbnail,
            thumbnail_proxy=source.thumbnail_proxy,
            duration=full_duration,
            source_duration=full_duration,
            from_live=is_from_live,
            parent_job_id=source.parent_job_id if is_source_clip else source.id,
            progress=0.0,
        )
        self._jobs[clip_job.id] = clip_job
        # Protect source directory from deletion while clipping reads it
        local_source_job.active_transfers += 1
        await self._emit_job(clip_job)

        sem = self._cpu_encode_sem if (req.exact_cut and source.mode == "video") else self._clip_sem

        async def _run_clip() -> None:
            clip_dir = self.job_dir(clip_job.id)
            try:
                async def _on_prog(pct: float | None, spd: str | None, eta: float | None) -> None:
                    clip_job.progress = pct
                    clip_job.transcode_speed = spd
                    await self._emit_job(clip_job)

                def _on_started(proc: asyncio.subprocess.Process) -> None:
                    self._active_procs[clip_job.id] = proc

                async with sem:
                    if clip_job.id in self._cancel_requested or clip_job.id not in self._jobs:
                        raise asyncio.CancelledError()
                    out_path, out_dur = await run_local_clip(
                        source_path=source_path,
                        dest_dir=clip_dir,
                        clip_start=local_start,
                        clip_end=local_end,
                        exact_cut=bool(req.exact_cut),
                        mode=source.mode,
                        audio_format=source.audio_format,
                        threads=self._config.transcode_threads,
                        timeout_seconds=float(min(self._config.transcode_timeout_seconds, 1800)),
                        on_progress=_on_prog,
                        on_process_started=_on_started,
                        label_start=eff_start if use_label_bounds else None,
                        label_end=end_sec if use_label_bounds else None,
                    )
                if clip_job.id in self._cancel_requested or clip_job.id not in self._jobs:
                    await asyncio.to_thread(out_path.unlink, True)
                    raise asyncio.CancelledError()
                size = (await asyncio.to_thread(out_path.stat)).st_size
                clip_job.filename = out_path.name
                clip_job.original_filename = out_path.name
                clip_job.final_size = size
                clip_job.original_size = size
                clip_job.duration = out_dur
                clip_job.progress = 100.0
                clip_job.transcode_speed = None
                clip_job.status = "ready"
                clip_job.completed_at = time.time()
                await self._emit_job(clip_job)
                logger.info(
                    "Local clip %s created from %s: %s (%d bytes)",
                    clip_job.id,
                    local_source_job.id,
                    out_path.name,
                    size,
                )
            except asyncio.CancelledError:
                clip_job.status = "cancelled"
                clip_job.resumable = False
                await self._emit_job(clip_job)
            except Exception as exc:
                if clip_job.id in self._cancel_requested:
                    clip_job.status = "cancelled"
                    clip_job.resumable = False
                else:
                    logger.exception("Local clip %s failed", clip_job.id)
                    clean_err = self._sanitize_error(str(exc))
                    clip_job.status = "failed"
                    clip_job.error = clean_err.splitlines()[0][:240] if clean_err else "Clipping failed."
                    clip_job.error_details = clean_err[:4000]
                await self._emit_job(clip_job)
            finally:
                local_source_job.active_transfers = max(0, local_source_job.active_transfers - 1)
                self._active_procs.pop(clip_job.id, None)
                self._active_clips.pop(clip_job.id, None)
                self._cancel_requested.discard(clip_job.id)
                if clip_job.id not in self._jobs:
                    await asyncio.to_thread(_remove_dir_silent, clip_dir)

        task = asyncio.create_task(_run_clip(), name=f"clip-{clip_job.id[:8]}")
        self._active_clips[clip_job.id] = task
        return clip_job

    async def _wait_for_active_task(self, job_id: str, timeout: float = 8.5) -> bool:
        """Wait for an active task to finish; escalates to SIGKILL if needed. Returns True if finished."""
        task = (
            self._active_downloads.get(job_id)
            or self._active_clips.get(job_id)
            or self._active_transcodes.get(job_id)
        )
        if not task or task.done():
            return True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            proc = self._active_procs.get(job_id)
            if proc and proc.returncode is None:
                await terminate_process_group(proc, signal.SIGKILL, grace_seconds=1.5)
            if not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                except Exception:
                    pass
            return task.done()
        except Exception:
            return task.done()

    async def dismiss_job(self, session_id: str, job_id: str) -> bool:
        job = self.get_job(session_id, job_id)
        if not job:
            return False
        if job.status in {"queued", "starting", "downloading", "recording", "processing", "transcoding"}:
            await self.cancel_job(session_id, job_id)
            await self._wait_for_active_task(job_id)
        if job.active_transfers > 0:
            raise ValueError("Cannot dismiss while file transfer is in progress.")

        self._jobs.pop(job_id, None)
        # Only remove directory immediately when no task still holds it; otherwise task's finally cleans it safely
        if not self._has_active_task(job_id):
            await asyncio.to_thread(_remove_dir_silent, self.job_dir(job_id))
        await self._push_session(session_id, "job_removed", {"id": job_id})
        await self._prune_empty_playlists(session_id)
        return True

    async def mark_downloaded(self, job: DownloadJob) -> None:
        """Mark job as downloaded once the browser completes transfer; keep files until dismiss or TTL expiry."""
        if job.id not in self._jobs or job.status not in {"ready", "downloaded"}:
            return
        job.status = "downloaded"
        job.completed_at = time.time()
        await self._emit_job(job)
        logger.info("Marked download %s as downloaded (retained until dismiss or TTL expiry)", job.id)

    async def cleanup_ephemeral_for_session(self, session_id: str, *, include_failed: bool = False) -> int:
        """Remove finished ephemeral items (cancelled, downloaded, and optionally failed) for a session."""
        target_statuses = {"cancelled", "downloaded", "failed"} if include_failed else {"cancelled", "downloaded"}
        to_remove = [
            j
            for j in self._jobs.values()
            if j.session_id == session_id
            and j.status in target_statuses
            and j.active_transfers == 0
        ]
        for job in to_remove:
            self._jobs.pop(job.id, None)
            if not self._has_active_task(job.id):
                await asyncio.to_thread(_remove_dir_silent, self.job_dir(job.id))
            await self._push_session(session_id, "job_removed", {"id": job.id})
        await self._prune_empty_playlists(session_id)
        return len(to_remove)

    async def cancel_playlist_group(self, session_id: str, group_id: str) -> int:
        if not self.get_playlist_group(session_id, group_id):
            return 0
        count = 0
        for job in list(self._jobs.values()):
            if job.session_id == session_id and job.playlist_group_id == group_id:
                if job.status in {"queued", "starting", "downloading", "recording", "processing", "transcoding"}:
                    await self.cancel_job(session_id, job.id)
                    count += 1
        return count

    async def dismiss_playlist_group(self, session_id: str, group_id: str) -> int:
        if not self.get_playlist_group(session_id, group_id):
            return 0
        count = 0
        for job in list(self._jobs.values()):
            if job.session_id == session_id and job.playlist_group_id == group_id:
                if job.active_transfers == 0:
                    try:
                        if await self.dismiss_job(session_id, job.id):
                            count += 1
                    except ValueError:
                        continue
        await self._prune_empty_playlists(session_id)
        return count

    async def expire_job(self, job: DownloadJob) -> None:
        if job.active_transfers > 0:
            return
        if self._has_active_task(job.id):
            await self.cancel_job(job.session_id, job.id)
            await self._wait_for_active_task(job.id)
        self._jobs.pop(job.id, None)
        if not self._has_active_task(job.id):
            await asyncio.to_thread(_remove_dir_silent, self.job_dir(job.id))
        await self._push_session(job.session_id, "job_removed", {"id": job.id})
        await self._prune_empty_playlists(job.session_id)

    async def _prune_empty_playlists(self, session_id: str) -> None:
        active_group_ids = {
            j.playlist_group_id for j in self._jobs.values() if j.session_id == session_id and j.playlist_group_id
        }
        for gid in list(self._playlist_groups.keys()):
            grp = self._playlist_groups[gid]
            if grp.session_id == session_id and gid not in active_group_ids:
                self._playlist_groups.pop(gid, None)
                await self._push_session(session_id, "playlist_removed", {"id": gid})

    async def shutdown(self) -> None:
        self.close_sse_streams()
        procs = list(self._active_procs.values())
        if procs:
            await asyncio.gather(
                *(terminate_process_group(proc, signal.SIGTERM, grace_seconds=2.0) for proc in procs),
                return_exceptions=True,
            )
        tasks = [
            task
            for task in (
                list(self._active_downloads.values())
                + list(self._active_clips.values())
                + list(self._active_transcodes.values())
                + list(self._live_timers.values())
                + list(self._background_tasks)
            )
            if not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.5)
            except asyncio.TimeoutError:
                pass
