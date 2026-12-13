from __future__ import annotations

import asyncio
import contextlib
import json
import logging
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
    AppConfig, format_timestamp, is_valid_http_url, normalize_site_key,
    parse_positive_float, parse_timestamp_seconds, terminate_process_group, validate_url_target,
)
from app.cookies import CookieManager
from app.models import (
    ACTIVE_JOB_STATUSES, DONE_JOB_STATUSES, ClipJobRequest, CreateDownloadRequest, DownloadJob, PlaylistGroup,
)
from app.probe import ProbeInfoCache
from app.transcoder import (
    AUDIO_CODEC_ARGS, FFMPEG_QUIET, PresetName, ffprobe_media,
    run_ffmpeg_to_file, run_hevc_transcode, run_local_clip, strip_clip_tag,
)
from app.ytdlp_manager import IMPERSONATE_FALLBACK_TARGET, YtdlpManager, should_retry_with_impersonate

logger = logging.getLogger(__name__)

MAX_PLAYLIST_ENTRIES = 250
MAX_JOBS_PER_SESSION = 500
MAX_TOTAL_JOBS = 2000
MAX_SSE_PER_SESSION = 16
MAX_SSE_GLOBAL = 256

PART_FRAG_RE = re.compile(r"\.part-Frag\d+", re.IGNORECASE)
IGNORED_PAYLOAD_SUFFIXES = (".part", ".ytdl", ".tmp", ".temp", ".aria2")
RESUMABLE_SUFFIXES = (".part", ".ytdl")
MULTILINE_PREFIX_RE = re.compile(r"^(?P<idx>\d+):\s*")
FFMPEG_SIZE_RE = re.compile(r"\bL?size=\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>KiB|kB|MiB|MB|GiB|GB|B)\b")
FFMPEG_TIME_RE = re.compile(r"\btime=(?P<h>\d+):(?P<m>\d+):(?P<s>\d+(?:\.\d+)?)")
FFMPEG_BITRATE_RE = re.compile(r"\bbitrate=\s*(?P<val>\d+(?:\.\d+)?)\s*kbits/s")
FFMPEG_SPEED_RE = re.compile(r"\bspeed=\s*(?P<val>\d+(?:\.\d+)?)x")
FFMPEG_DURATION_RE = re.compile(r"\bDuration:\s*(?P<h>\d+):(?P<m>\d+):(?P<s>\d+(?:\.\d+)?)")

_SIZE_UNIT_MULT = {
    "B": 1, "kB": 1000, "KiB": 1024,
    "MB": 1_000_000, "MiB": 1024**2, "GB": 1_000_000_000, "GiB": 1024**3,
}
_TRANSCODE_PRESETS = {"balanced", "compact"}
_VIDEO_CONTAINERS = {"mp4", "mkv", "webm"}
_RAW_LIVE_IGNORED = (".ytdl", ".tmp", ".temp", ".json", ".txt")
_STARTUP_PHASES = (
    (("solving js", "n challenge"), "Solving JS challenge (Deno)…"),
    (("downloading webpage", "extracting url"), "Fetching page info…"),
    (
        ("downloading player", "downloading android", "downloading tv", "downloading m3u8", "downloading mpd"),
        "Loading stream manifest…",
    ),
)
_YTDLP_PROG_TEMPLATE = (
    "download:YTDLP_PROG\t%(progress.status)s\t%(progress.downloaded_bytes)s\t%(progress.total_bytes)s\t"
    "%(progress.total_bytes_estimate)s\t%(progress.speed)s\t%(progress.eta)s\t"
    "%(progress.fragment_index)s\t%(progress.fragment_count)s\t%(progress.elapsed)s"
)


def _hms_to_seconds(match: re.Match[str]) -> float:
    return int(match.group("h")) * 3600 + int(match.group("m")) * 60 + float(match.group("s"))


def parse_ffmpeg_progress_line(line: str) -> dict | None:
    """Parse ffmpeg stderr status lines emitted by FFmpegFD."""
    time_m, size_m = FFMPEG_TIME_RE.search(line), FFMPEG_SIZE_RE.search(line)
    if not time_m and not size_m:
        return None
    result: dict = {}
    if time_m:
        result["time_seconds"] = _hms_to_seconds(time_m)
    if size_m:
        result["size_bytes"] = int(float(size_m.group("val")) * _SIZE_UNIT_MULT.get(size_m.group("unit"), 1024))
    if spd_m := FFMPEG_SPEED_RE.search(line):
        result["speed_x"] = float(spd_m.group("val"))
    if br_m := FFMPEG_BITRATE_RE.search(line):
        result["bitrate_bps"] = float(br_m.group("val")) * 1000.0 / 8.0
    return result


async def _iter_stream_lines(stream: asyncio.StreamReader):
    """Yield lines split on \\r or \\n without asyncio.readline buffer limits."""
    buf = b""
    while chunk := await stream.read(4096):
        buf += chunk
        if b"\r" in buf or b"\n" in buf:
            parts = re.split(rb"[\r\n]+", buf)
            buf = parts.pop()
        elif len(buf) > 16384:
            parts, buf = [buf], b""
        else:
            continue
        for part in parts:
            if text := part.decode("utf-8", errors="replace").strip():
                yield text
    if text := buf.decode("utf-8", errors="replace").strip():
        yield text


def _safe_float(val: str | None) -> float | None:
    if not val or val in {"NA", "None", "null"}:
        return None
    try:
        num = float(val)
        return num if num == num else None
    except ValueError:
        return None


def _safe_int(val: str | None) -> int | None:
    return int(f) if (f := _safe_float(val)) is not None else None


def _clip_duration_seconds(job: DownloadJob) -> float | None:
    if job.clip_start is None and job.clip_end is None:
        return None
    start = max(0.0, job.clip_start or 0.0)
    end = job.clip_end if job.clip_end is not None else job.duration
    return (end - start) if (end is not None and end > start) else None


def _sanitize_thumbnail(val: object) -> str | None:
    clean = val.strip() if isinstance(val, str) else ""
    return clean if clean and len(clean) <= 2048 and is_valid_http_url(clean) else None


def _validate_playlist_entries(entries: list[dict]) -> None:
    checked_hosts: set[tuple[str, int]] = set()
    for entry in entries:
        e_url = str(entry["url"]).strip()
        parsed = urlparse(e_url)
        key = ((parsed.hostname or "").lower(), parsed.port or (443 if parsed.scheme == "https" else 80))
        if key not in checked_hosts:
            validate_url_target(e_url, allow_private=False)
            checked_hosts.add(key)


def _iter_nonempty_files(directory: Path):
    if directory.is_dir():
        for path in directory.iterdir():
            if path.is_file() and not path.name.startswith(".") and path.stat().st_size > 0:
                yield path


def _largest_file(
    directory: Path, ignored_suffixes: tuple[str, ...] = IGNORED_PAYLOAD_SUFFIXES, *, ignore_part_frags: bool = True
) -> Path | None:
    return max(
        (
            p for p in _iter_nonempty_files(directory)
            if not p.name.lower().endswith(ignored_suffixes)
            and not (ignore_part_frags and PART_FRAG_RE.search(p.name))
        ),
        key=lambda p: p.stat().st_size, default=None,
    )


def has_resumable_parts(directory: Path) -> bool:
    return any(
        p.name.lower().endswith(RESUMABLE_SUFFIXES) or PART_FRAG_RE.search(p.name)
        for p in _iter_nonempty_files(directory)
    )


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
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()


def _set_job_failed(job: DownloadJob, exc: Exception, fallback: str) -> None:
    raw_msg = str(exc).strip()
    lines = [ln for ln in raw_msg.splitlines() if ln.strip()]
    job.status = "failed"
    job.speed = job.eta = None
    job.error = lines[0][:240] if lines else fallback
    job.error_details = raw_msg[:4000] if raw_msg else None


class QueueManager:
    """Manages per-session queues, fair global+per-site scheduling, yt-dlp/live runners, transcoding, and SSE."""

    def __init__(
        self, config: AppConfig, ytdlp_manager: YtdlpManager,
        cookie_manager: CookieManager, probe_cache: ProbeInfoCache | None = None,
    ) -> None:
        self._config = config
        self._ytdlp = ytdlp_manager
        self._cookies = cookie_manager
        self._probe_cache = probe_cache
        self._jobs: dict[str, DownloadJob] = {}
        self._playlist_groups: dict[str, PlaylistGroup] = {}
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        self._active_downloads: dict[str, asyncio.Task] = {}
        self._active_clips: dict[str, asyncio.Task] = {}
        self._active_transcodes: dict[str, asyncio.Task] = {}
        self._task_registries = (self._active_downloads, self._active_clips, self._active_transcodes)
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._active_tmp_names: set[str] = set()
        self._cancel_requested: set[str] = set()
        self._stop_save_requested: set[str] = set()
        self._live_timers: dict[str, asyncio.Task] = {}
        self._site_rr_order: deque[str] = deque()
        self._transcode_queue: deque[str] = deque()
        self._clip_sem = asyncio.Semaphore(max(2, config.max_concurrent_downloads))
        self._cpu_encode_sem = asyncio.Semaphore(config.max_concurrent_transcodes)
        self._scheduler_lock = asyncio.Lock()
        self._shutting_down = False

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    def _broadcast_all(self, item: object) -> None:
        for subs in list(self._subscribers.values()):
            for q in list(subs):
                _queue_put_drop_oldest(q, item)

    def close_sse_streams(self) -> None:
        self._shutting_down = True
        self._broadcast_all(None)

    def job_dir(self, job_id: str) -> Path:
        return self._config.downloads_dir / job_id

    def tracked_job_ids(self) -> set[str]:
        return set(self._jobs)

    def active_tmp_names(self) -> set[str]:
        return set(self._active_tmp_names)

    def all_jobs(self) -> list[DownloadJob]:
        return list(self._jobs.values())

    def _session_jobs(self, session_id: str) -> list[DownloadJob]:
        return [j for j in self._jobs.values() if j.session_id == session_id]

    def _resolve_job_file(self, job: DownloadJob, *, prefer_original: bool = False) -> Path | None:
        directory = self.job_dir(job.id)
        names = (job.original_filename, job.filename) if prefer_original else (job.filename,)
        for name in names:
            if name and (path := directory / name).is_file():
                return path
        return None

    def _check_job_capacity(self, session_id: str, count: int = 1) -> None:
        if len(self._session_jobs(session_id)) + count > MAX_JOBS_PER_SESSION:
            raise ValueError(
                f"Queue limit reached ({MAX_JOBS_PER_SESSION} items per browser). Please dismiss finished items first."
            )
        if len(self._jobs) + count > MAX_TOTAL_JOBS:
            raise ValueError("Server queue capacity reached. Please try again later.")

    def subscribe(self, session_id: str) -> asyncio.Queue:
        if sum(len(s) for s in self._subscribers.values()) >= MAX_SSE_GLOBAL:
            raise ValueError("Server event stream capacity reached.")
        if len(self._subscribers.get(session_id, ())) >= MAX_SSE_PER_SESSION:
            raise ValueError("Too many open browser connections for this session.")
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subscribers.setdefault(session_id, set()).add(q)
        return q

    def unsubscribe(self, session_id: str, q: asyncio.Queue) -> None:
        if subs := self._subscribers.get(session_id):
            subs.discard(q)
            if not subs:
                self._subscribers.pop(session_id, None)

    async def _push_session(self, session_id: str, event: str, data: dict) -> None:
        payload = {"event": event, "data": data}
        for q in list(self._subscribers.get(session_id, ())):
            _queue_put_drop_oldest(q, payload)

    async def broadcast_settings(self, settings_data: dict) -> None:
        self._broadcast_all({"event": "settings_updated", "data": settings_data})

    async def _emit_job(self, job: DownloadJob) -> None:
        if job.id not in self._jobs:
            return
        job.updated_at = time.time()
        await self._push_session(job.session_id, "job_updated", job.to_dict())

    def get_session_snapshot(self, session_id: str) -> dict:
        def _sorted_dicts(items):
            return sorted((x.to_dict() for x in items), key=lambda d: d["created_at"], reverse=True)
        groups = (g for g in self._playlist_groups.values() if g.session_id == session_id)
        return {"jobs": _sorted_dicts(self._session_jobs(session_id)), "playlists": _sorted_dicts(groups)}

    def get_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        job = self._jobs.get(job_id)
        return job if job and job.session_id == session_id else None

    def get_playlist_group(self, session_id: str, group_id: str) -> PlaylistGroup | None:
        group = self._playlist_groups.get(group_id)
        return group if group and group.session_id == session_id else None

    def _group_jobs(self, session_id: str, group_id: str) -> list[DownloadJob]:
        return [j for j in self._session_jobs(session_id) if j.playlist_group_id == group_id]

    def get_playlist_downloadable_jobs(self, session_id: str, group_id: str) -> list[DownloadJob]:
        return sorted(
            (j for j in self._group_jobs(session_id, group_id) if j.status in DONE_JOB_STATUSES and j.filename),
            key=lambda j: (j.playlist_index or 0, j.created_at),
        )

    async def enqueue(self, session_id: str, req: CreateDownloadRequest) -> dict:
        url = req.url.strip()
        await asyncio.to_thread(validate_url_target, url, allow_private=self._config.allow_private_urls)
        resolution = req.resolution.strip().lower()
        if resolution != "best" and (not resolution.isdigit() or not 144 <= int(resolution) <= 8640):
            raise ValueError("Invalid resolution value.")
        clip_start = parse_timestamp_seconds(req.clip_start)
        clip_end = parse_timestamp_seconds(req.clip_end)
        if clip_start is not None and clip_end is not None and clip_end <= clip_start:
            raise ValueError("Clip end time must be greater than start time.")

        common = dict(
            session_id=session_id, mode=req.mode, resolution=resolution,
            video_container=req.video_container, audio_format=req.audio_format,
            transcode_preset=req.transcode_preset if req.mode == "video" else "none",
        )

        def _make_job(target_url: str, raw_dur: object, raw_thumb: object, **extra) -> DownloadJob:
            dur = parse_positive_float(raw_dur)
            return DownloadJob(
                id=str(uuid.uuid4()), url=target_url, site_key=normalize_site_key(target_url),
                thumbnail=_sanitize_thumbnail(raw_thumb), duration=dur, source_duration=dur, **common, **extra,
            )

        created_jobs: list[DownloadJob] = []
        created_group: PlaylistGroup | None = None
        if req.download_playlist and req.playlist_entries:
            if len(req.playlist_entries) > MAX_PLAYLIST_ENTRIES:
                raise ValueError(f"Playlists are limited to {MAX_PLAYLIST_ENTRIES} videos per request.")
            valid_entries = [
                e for e in req.playlist_entries if isinstance(e, dict) and is_valid_http_url(str(e.get("url", "")))
            ]
            if not valid_entries:
                raise ValueError("No valid videos selected in playlist.")
            self._check_job_capacity(session_id, len(valid_entries))
            if not self._config.allow_private_urls:
                await asyncio.to_thread(_validate_playlist_entries, valid_entries)
            group_id = str(uuid.uuid4())
            created_group = PlaylistGroup(
                id=group_id, session_id=session_id, title=(req.playlist_title or "Playlist").strip()[:200], url=url
            )
            for idx, entry in enumerate(valid_entries, start=1):
                entry_url = str(entry["url"]).strip()
                raw_idx = entry.get("index")
                try:
                    pl_idx = idx if raw_idx is None or isinstance(raw_idx, bool) else int(raw_idx)
                except (TypeError, ValueError):
                    pl_idx = idx
                created_jobs.append(_make_job(
                    entry_url, entry.get("duration"), entry.get("thumbnail"),
                    playlist_group_id=group_id, playlist_title=created_group.title, playlist_index=pl_idx,
                    title=str(entry.get("title") or entry_url)[:300],
                ))
        else:
            self._check_job_capacity(session_id, 1)
            is_live = bool(req.is_live)
            max_dur = (
                min(req.max_duration_seconds, self._config.max_live_duration_seconds)
                if is_live and req.max_duration_seconds else None
            )
            created_jobs.append(_make_job(
                url, req.duration, req.thumbnail,
                clip_start=None if is_live else clip_start, clip_end=None if is_live else clip_end,
                exact_cut=False if is_live else bool(req.exact_cut), is_live=is_live,
                live_from_start=is_live and bool(req.live_from_start), max_duration_seconds=max_dur,
                title=req.title.strip()[:300] if req.title else None,
            ))

        if created_group:
            self._playlist_groups[created_group.id] = created_group
            await self._push_session(session_id, "playlist_added", created_group.to_dict())
        for job in created_jobs:
            self._jobs[job.id] = job
            await self._emit_job(job)
        await self._schedule_downloads()
        return {
            "jobs": [j.to_dict() for j in created_jobs],
            "playlist": created_group.to_dict() if created_group else None,
        }

    def _pick_next_queued_job(self) -> DownloadJob | None:
        if len(self._active_downloads) >= self._config.max_concurrent_downloads:
            return None
        active_per_site = Counter(j.site_key for jid in self._active_downloads if (j := self._jobs.get(jid)))
        eligible_by_site: dict[str, list[DownloadJob]] = {}
        for job in self._jobs.values():
            if (
                job.status == "queued"
                and job.id not in self._active_downloads
                and active_per_site[job.site_key] < self._config.max_concurrent_per_site
            ):
                eligible_by_site.setdefault(job.site_key, []).append(job)
        if not eligible_by_site:
            return None
        self._site_rr_order = deque(site for site in self._site_rr_order if site in eligible_by_site)
        for site in sorted(eligible_by_site):
            if site not in self._site_rr_order:
                self._site_rr_order.append(site)
        chosen_site = self._site_rr_order.popleft()
        self._site_rr_order.append(chosen_site)
        candidates = sorted(eligible_by_site[chosen_site], key=lambda j: j.created_at)
        active_sessions = {
            j.session_id for jid in self._active_downloads
            if (j := self._jobs.get(jid)) and j.site_key == chosen_site
        }
        return next((j for j in candidates if j.session_id not in active_sessions), candidates[0])

    async def _schedule_downloads(self) -> None:
        if self._shutting_down:
            return
        async with self._scheduler_lock:
            while not self._shutting_down and len(self._active_downloads) < self._config.max_concurrent_downloads:
                if (next_job := self._pick_next_queued_job()) is None:
                    break
                next_job.status = "starting"
                next_job.progress = 0.0
                next_job.error = next_job.error_details = next_job.speed = next_job.eta = None
                await self._emit_job(next_job)
                self._active_downloads[next_job.id] = asyncio.create_task(
                    self._run_download_job(next_job), name=f"dl-{next_job.id[:8]}"
                )

    async def _schedule_transcodes(self) -> None:
        if self._shutting_down:
            return
        async with self._scheduler_lock:
            while (
                not self._shutting_down
                and len(self._active_transcodes) < self._config.max_concurrent_transcodes
                and self._transcode_queue
            ):
                job_id = self._transcode_queue.popleft()
                job = self._jobs.get(job_id)
                if job and job.status == "transcoding" and job_id not in self._active_transcodes:
                    self._active_transcodes[job_id] = asyncio.create_task(
                        self._run_transcode_job(job), name=f"xc-{job.id[:8]}"
                    )

    async def _enqueue_transcode(self, job: DownloadJob) -> None:
        job.status = "transcoding"
        job.progress = 0.0
        job.transcode_speed = job.eta = job.error = job.error_details = None
        await self._emit_job(job)
        self._transcode_queue.append(job.id)
        await self._schedule_transcodes()

    async def _complete_ready(self, job: DownloadJob) -> None:
        job.status = "ready"
        job.status_detail = job.speed = job.eta = job.transcode_speed = None
        job.progress = 100.0
        job.completed_at = time.time()
        await self._emit_job(job)

    def _ffmpeg_callbacks(self, job: DownloadJob):
        async def _on_progress(pct: float | None, spd: str | None, eta: float | None) -> None:
            job.progress = pct
            job.transcode_speed = spd
            job.eta = eta
            await self._emit_job(job)

        def _on_started(proc: asyncio.subprocess.Process) -> None:
            self._active_procs[job.id] = proc

        return _on_progress, _on_started

    def _cleanup_task_state(self, job_id: str, registry: dict[str, asyncio.Task], directory: Path) -> None:
        self._active_procs.pop(job_id, None)
        registry.pop(job_id, None)
        self._cancel_requested.discard(job_id)
        if job_id not in self._jobs:
            _remove_dir_silent(directory)

    def build_ytdlp_command(
        self, job: DownloadJob, directory: Path, cookie_path: Path | None,
        info_json_path: Path | None = None, impersonate: str | None = None,
    ) -> list[str]:
        cmd = [
            *self._ytdlp.command_prefix(),
            "--no-playlist", "--no-quiet", "--newline", "--progress", "--continue",
            "--no-warnings", "--no-simulate", "--windows-filenames",
            "--downloader-args", "ffmpeg:-stats -stats_period 0.35",
            "--print", "before_dl:YTDLP_META %(.{title,thumbnail,duration,is_live})j",
            "--progress-template", _YTDLP_PROG_TEMPLATE,
            "--progress-template", "postprocess:YTDLP_POST\t%(progress.status)s\t%(progress.postprocessor)s",
            "-o", str(directory / "%(title).150B [%(id)s].%(ext)s"),
        ]
        if impersonate:
            cmd.extend(["--impersonate", impersonate])
        if cookie_path:
            cmd.extend(["--cookies", str(cookie_path)])
        if job.mode == "audio":
            cmd.extend([
                "-f", "bestaudio/best", "-x",
                "--audio-format", job.audio_format, "--audio-quality", "0", "--embed-metadata",
            ])
        else:
            fmt = (
                "bestvideo*+bestaudio/best" if job.resolution == "best"
                else f"bestvideo*[height<={int(job.resolution)}]+bestaudio/best[height<={int(job.resolution)}]/best"
            )
            cmd.extend(["-f", fmt])
            if job.video_container in _VIDEO_CONTAINERS:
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
        cmd.extend(["--load-info-json", str(info_json_path)] if info_json_path else ["--", job.url])
        return cmd

    def _start_live_failsafe_timer(self, job: DownloadJob) -> None:
        if job.id in self._live_timers:
            return
        max_live = self._config.max_live_duration_seconds
        limit = min(job.max_duration_seconds or max_live, max_live)

        async def _timer() -> None:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(limit)
                if job.id in self._active_downloads and job.id not in self._cancel_requested:
                    logger.info("Live recording %s reached max duration (%ds); triggering Stop & Save", job.id, limit)
                    await self.stop_and_save_job(job.session_id, job.id)

        self._live_timers[job.id] = asyncio.create_task(_timer(), name=f"live-cap-{job.id[:8]}")

    def _cancel_live_timer(self, job_id: str) -> None:
        if (task := self._live_timers.pop(job_id, None)) and not task.done():
            task.cancel()

    async def _finalize_live_raw_file(self, job: DownloadJob, raw_file: Path, directory: Path) -> Path:
        """Remux a raw livestream capture into the requested video container or audio format."""
        stem = raw_file.name
        for suf in (".part", ".ts", ".mp4", ".mkv", ".webm"):
            if stem.lower().endswith(suf):
                stem = stem[: -len(suf)]
        stem = stem.strip() or f"livestream-{job.id[:8]}"
        if job.mode == "audio":
            primary = (job.audio_format, ["-vn", *AUDIO_CODEC_ARGS[job.audio_format]])
        else:
            ext = job.video_container if job.video_container in _VIDEO_CONTAINERS else "mp4"
            primary = (ext, ["-c", "copy", *(["-movflags", "+faststart"] if ext == "mp4" else [])])

        _, on_started = self._ffmpeg_callbacks(job)
        last_err = ""
        for ext, extra_args in (primary, ("mkv", ["-c", "copy"])):
            out_path, tmp_target = directory / f"{stem}.{ext}", directory / f".finalizing.{ext}"
            cmd = [*FFMPEG_QUIET, "-i", str(raw_file), *extra_args, str(tmp_target)]
            try:
                await run_ffmpeg_to_file(
                    cmd, tmp_target, out_path, error_label="ffmpeg remux",
                    on_process_started=on_started, cancel_check=lambda: job.id in self._cancel_requested,
                )
                if out_path != raw_file:
                    raw_file.unlink(missing_ok=True)
                return out_path
            except RuntimeError as exc:
                last_err = last_err or str(exc)

        if raw_file.name.endswith(".part"):
            fallback = directory / raw_file.name[:-5]
            os.replace(raw_file, fallback)
            return fallback
        logger.warning("Live remux fallback used for %s (%s)", job.id, last_err)
        return raw_file

    async def _run_download_job(self, job: DownloadJob) -> None:
        directory = self.job_dir(job.id)
        directory.mkdir(parents=True, exist_ok=True)
        cookie_path: Path | None = None
        info_json_path: Path | None = None
        stderr_lines: deque[str] = deque(maxlen=40)

        async def _exec_ytdlp(cmd: list[str]) -> int:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "PYTHONUNBUFFERED": "1"}, start_new_session=True,
            )
            self._active_procs[job.id] = proc
            if job.is_live:
                job.status = "recording"
                job.elapsed_recording = 0.0
                self._start_live_failsafe_timer(job)
                await self._emit_job(job)

            last_emit = 0.0
            live_started_at = last_ff_time = time.monotonic()
            stream_stats: dict[int, tuple] = {}
            last_ff_bytes = 0

            async def _handle_output_line(raw_text: str, is_stderr: bool) -> None:
                nonlocal last_emit, last_ff_bytes, last_ff_time
                stream_idx, line = 0, raw_text
                if m_idx := MULTILINE_PREFIX_RE.match(raw_text):
                    remainder = raw_text[m_idx.end():]
                    if remainder.startswith(("YTDLP_PROG\t", "YTDLP_POST\t", "YTDLP_META ")):
                        stream_idx, line = int(m_idx.group("idx")), remainder

                if not is_stderr and line.startswith("YTDLP_META "):
                    with contextlib.suppress(json.JSONDecodeError):
                        if isinstance(meta := json.loads(line[11:]), dict):
                            title = meta.get("title")
                            if isinstance(title, str) and (clean := title.strip()) and clean != "NA":
                                job.title = clean[:300]
                            if thumb := _sanitize_thumbnail(meta.get("thumbnail")):
                                job.thumbnail = thumb
                            if (dur := parse_positive_float(meta.get("duration"))) is not None:
                                job.duration = job.source_duration = dur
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
                    job.speed = job.eta = None
                    await self._emit_job(job)
                    return

                if line.startswith("YTDLP_PROG\t"):
                    parts = line.split("\t")
                    if len(parts) < 10:
                        return
                    is_done = parts[1] == "finished"
                    downloaded = _safe_int(parts[2]) or 0
                    total = _safe_int(parts[3]) or _safe_int(parts[4])
                    speed, eta, elapsed = _safe_float(parts[5]), _safe_float(parts[6]), _safe_float(parts[9])
                    frag_idx, frag_cnt = _safe_int(parts[7]) or 0, _safe_int(parts[8]) or 0
                    if stream_idx > 0:
                        stream_stats[stream_idx] = (
                            is_done, downloaded, total or (downloaded if is_done else 0),
                            0.0 if is_done else (speed or 0.0), 0.0 if is_done else eta, frag_idx, frag_cnt,
                        )
                    now = time.monotonic()
                    if not is_done and now - last_emit < 0.25:
                        return
                    last_emit = now
                    if stream_idx > 0 and len(stream_stats) > 1:
                        fins, dls, tots, spds, etas, fidxs, fcnts = zip(*stream_stats.values())
                        is_done, cur_dl = all(fins), sum(dls)
                        cur_tot, cur_spd = sum(tots) or None, sum(spds) or None
                        cur_eta = max((e for e in etas if e is not None), default=None)
                        cur_fidx, cur_fcnt = sum(fidxs), sum(fcnts)
                    else:
                        cur_dl, cur_tot, cur_spd, cur_eta, cur_fidx, cur_fcnt = (
                            downloaded, total, speed, eta, frag_idx, frag_cnt,
                        )

                    job.downloaded_bytes = cur_dl
                    job.speed = cur_spd
                    job.status_detail = None
                    if job.is_live:
                        job.total_bytes, job.eta = cur_tot, cur_eta
                        job.status = "recording"
                        job.elapsed_recording = elapsed if elapsed is not None else now - live_started_at
                        job.progress = None
                    elif is_done:
                        job.total_bytes = cur_tot
                        job.status = "downloading"
                        job.progress = 100.0
                        job.speed = job.eta = None
                    else:
                        job.status = "downloading"
                        clip_dur = _clip_duration_seconds(job)
                        clip_ratio = clip_dur / job.duration if clip_dur and (job.duration or 0) > clip_dur else None
                        has_tot = bool(cur_tot and cur_tot > 0)
                        has_frags = cur_fcnt > 0 and cur_fidx > 0
                        if clip_ratio is not None:
                            if has_tot:
                                job.full_video_bytes = cur_tot
                            est_tot = max(cur_dl, int(cur_tot * clip_ratio)) if has_tot else None
                            if has_frags:
                                job.progress = min(99.9, round(cur_fidx * 100.0 / cur_fcnt, 1))
                                if cur_dl > 0:
                                    job.total_bytes = max(cur_dl, int(cur_dl * cur_fcnt / cur_fidx))
                                elif est_tot is not None:
                                    job.total_bytes = est_tot
                            elif est_tot is not None:
                                job.total_bytes = est_tot
                                job.progress = min(99.9, round(cur_dl * 100.0 / est_tot, 1))
                            else:
                                job.total_bytes = job.progress = None
                            job.eta = (
                                max(0.0, (job.total_bytes - cur_dl) / cur_spd)
                                if job.total_bytes and cur_spd and cur_spd > 0 else None
                            )
                        else:
                            job.total_bytes, job.eta = cur_tot, cur_eta
                            job.progress = (
                                min(100.0, round(cur_dl * 100.0 / cur_tot, 1)) if has_tot
                                else (min(100.0, round(cur_fidx * 100.0 / cur_fcnt, 1)) if has_frags else None)
                            )
                    await self._emit_job(job)
                    return

                if is_stderr:
                    if not job.duration and (dur_m := FFMPEG_DURATION_RE.search(line)):
                        if (parsed_dur := _hms_to_seconds(dur_m)) > 0:
                            job.duration = parsed_dur
                            job.source_duration = job.source_duration or parsed_dur
                    if (ff_prog := parse_ffmpeg_progress_line(line)) is not None:
                        now = time.monotonic()
                        if now - last_emit < 0.25:
                            return
                        dt = max(0.05, now - last_ff_time)
                        last_emit = last_ff_time = now
                        size_b = ff_prog.get("size_bytes")
                        if size_b is not None and size_b >= 0:
                            if size_b > last_ff_bytes:
                                job.speed = (size_b - last_ff_bytes) / dt
                                last_ff_bytes = size_b
                            job.downloaded_bytes = size_b
                        elif "bitrate_bps" in ff_prog and "speed_x" in ff_prog:
                            job.speed = ff_prog["bitrate_bps"] * ff_prog["speed_x"]
                        t_sec, spd_x = ff_prog.get("time_seconds"), ff_prog.get("speed_x")
                        job.status_detail = None
                        if job.is_live:
                            job.status = "recording"
                            job.elapsed_recording = t_sec if t_sec is not None else now - live_started_at
                            job.progress = None
                        else:
                            job.status = "downloading"
                            clip_dur = _clip_duration_seconds(job)
                            target_dur = clip_dur or job.duration
                            if t_sec is not None and target_dur and target_dur > 0:
                                job.progress = pct = min(99.9, round(t_sec * 100.0 / target_dur, 1))
                                if size_b and pct > 2.0:
                                    job.total_bytes = est_total = int(size_b * 100.0 / pct)
                                    if clip_dur and (job.duration or 0) > clip_dur and not job.full_video_bytes:
                                        job.full_video_bytes = int(est_total * job.duration / clip_dur)
                                if spd_x and spd_x > 0:
                                    job.eta = max(0.0, (target_dur - t_sec) / spd_x)
                        await self._emit_job(job)
                        return
                    stderr_lines.append(line)
                    return

                if job.status == "starting":
                    low = line.lower()
                    detail = next((msg for keys, msg in _STARTUP_PHASES if any(k in low for k in keys)), None)
                    if detail is None and line.startswith("[info]") and "downloading" in low:
                        detail = "Starting stream transfer…"
                    if detail and detail != job.status_detail:
                        job.status_detail = detail
                        await self._emit_job(job)

            async def _drain(stream: asyncio.StreamReader, is_stderr: bool) -> None:
                async for text in _iter_stream_lines(stream):
                    await _handle_output_line(text, is_stderr)

            assert proc.stdout is not None and proc.stderr is not None
            await asyncio.gather(_drain(proc.stdout, False), _drain(proc.stderr, True))
            return await proc.wait()

        try:
            if cookie_path := self._cookies.build_job_cookie_file(job.session_id, job.url, self._config.tmp_dir):
                self._active_tmp_names.add(cookie_path.name)
            if not job.is_live and self._probe_cache is not None:
                if (cached_info := self._probe_cache.get(job.session_id, job.url)) is not None:
                    self._config.tmp_dir.mkdir(parents=True, exist_ok=True)
                    info_json_path = self._config.tmp_dir / f".info-{job.id}.json"
                    info_json_path.write_text(json.dumps(cached_info), encoding="utf-8")
                    self._active_tmp_names.add(info_json_path.name)

            logger.info(
                "Starting yt-dlp job %s (%s, site=%s, cached_probe=%s, cookies=%s)",
                job.id, job.mode, job.site_key, info_json_path is not None, cookie_path is not None,
            )
            rc = await _exec_ytdlp(self.build_ytdlp_command(job, directory, cookie_path, info_json_path=info_json_path))

            def _can_retry() -> bool:
                return rc != 0 and job.id not in self._cancel_requested and job.id not in self._stop_save_requested

            async def _retry(reason: str, impersonate: str | None = None) -> int:
                logger.info("Job %s %s (rc=%s); retrying", job.id, reason, rc)
                if self._probe_cache is not None:
                    self._probe_cache.evict(job.session_id, job.url)
                stderr_lines.clear()
                return await _exec_ytdlp(self.build_ytdlp_command(job, directory, cookie_path, impersonate=impersonate))

            if info_json_path and _can_retry():
                rc = await _retry("cached probe info failed")
            if (
                _can_retry()
                and self._ytdlp.has_impersonate_support()
                and should_retry_with_impersonate("\n".join(stderr_lines))
            ):
                rc = await _retry("hit bot/403 block with impersonation", impersonate=IMPERSONATE_FALLBACK_TARGET)

            self._cancel_live_timer(job.id)
            if job.id in self._cancel_requested:
                raise asyncio.CancelledError()

            if job.id in self._stop_save_requested:
                job.status = "processing"
                job.speed = job.eta = None
                await self._emit_job(job)
                payload = _largest_file(directory)
                if (
                    payload is None
                    or payload.suffix.lower() == ".ts"
                    or (job.mode == "audio" and payload.suffix.lower() != f".{job.audio_format}")
                ):
                    raw_rec = payload or _largest_file(directory, _RAW_LIVE_IGNORED, ignore_part_frags=False)
                    if raw_rec is None:
                        raise RuntimeError("No livestream media was recorded before stopping.")
                    payload = await self._finalize_live_raw_file(job, raw_rec, directory)
                if job.id in self._cancel_requested:
                    raise asyncio.CancelledError()
            else:
                if rc != 0:
                    details = "\n".join(stderr_lines).strip()
                    candidates = [ln for ln in stderr_lines if ln.startswith("ERROR:")] or stderr_lines
                    summary = candidates[-1] if candidates else f"yt-dlp exited with code {rc}"
                    raise RuntimeError(summary + ("\n\n" + details if details and details != summary else ""))
                if (payload := _largest_file(directory)) is None:
                    raise RuntimeError("Download finished without producing a media file.")
            await self._on_download_payload_ready(job, payload)

        except asyncio.CancelledError:
            if (proc := self._active_procs.get(job.id)) and proc.returncode is None:
                await terminate_process_group(proc, signal.SIGINT, grace_seconds=2.0)
            job.status = "cancelled"
            job.speed = job.eta = None
            job.resumable = not job.is_live and has_resumable_parts(directory)
            await self._emit_job(job)
            logger.info("Job %s cancelled (resumable=%s)", job.id, job.resumable)
        except Exception as exc:
            logger.exception("Download job %s failed", job.id)
            _set_job_failed(job, exc, "Download failed.")
            job.resumable = not job.is_live and has_resumable_parts(directory)
            await self._emit_job(job)
        finally:
            self._cancel_live_timer(job.id)
            for tmp in (cookie_path, info_json_path):
                if tmp:
                    self._active_tmp_names.discard(tmp.name)
                    tmp.unlink(missing_ok=True)
            self._stop_save_requested.discard(job.id)
            self._cleanup_task_state(job.id, self._active_downloads, directory)
            if not self._shutting_down:
                asyncio.create_task(self._schedule_downloads())

    async def _on_download_payload_ready(self, job: DownloadJob, payload: Path) -> None:
        size = payload.stat().st_size
        job.filename = job.original_filename = payload.name
        job.final_size = job.original_size = size
        job.speed = job.eta = None
        job.resumable = False
        if job.clip_start is not None or job.clip_end is not None:
            job.source_duration = job.source_duration or job.duration
            expected_clip = _clip_duration_seconds(job)
            probed = await ffprobe_media(payload)
            if (dur := probed.duration if probed.duration is not None else expected_clip) is not None:
                job.duration = dur
        if job.mode == "video" and job.transcode_preset in _TRANSCODE_PRESETS:
            job.transcode_requested_post = False
            await self._enqueue_transcode(job)
            return
        await self._complete_ready(job)
        logger.info("Job %s ready: %s (%d bytes)", job.id, payload.name, size)

    def _revert_transcode(self, job: DownloadJob, *, error: Exception | None = None) -> None:
        has_file = bool(job.filename and (self.job_dir(job.id) / job.filename).is_file())
        job.transcode_speed = job.eta = None
        if job.transcode_requested_post and has_file:
            job.status = job.pre_transcode_status
            job.progress = 100.0
            job.transcode_preset = job.transcoded_preset or "none"  # type: ignore[assignment]
            job.transcode_requested_post = False
            if error is not None:
                job.error = f"Transcode failed (original preserved): {str(error)[:200]}"
        elif error is not None:
            job.status = "failed"
            job.error = f"Transcode failed: {str(error)[:200]}"
            job.error_details = str(error)[:4000]
        else:
            job.status = "cancelled"
            job.resumable = has_file

    async def _run_transcode_job(self, job: DownloadJob) -> None:
        directory = self.job_dir(job.id)
        try:
            if not (source_path := self._resolve_job_file(job, prefer_original=True)):
                raise RuntimeError("Video file is no longer available on disk.")
            if not job.original_filename:
                job.original_filename = source_path.name
                job.original_size = source_path.stat().st_size
            prev_active_name = job.filename
            preset: PresetName = "compact" if job.transcode_preset == "compact" else "balanced"
            on_progress, on_started = self._ffmpeg_callbacks(job)
            async with self._cpu_encode_sem:
                new_path = await run_hevc_transcode(
                    source_path, preset=preset, threads=self._config.transcode_threads,
                    keep_source=True, on_progress=on_progress, on_process_started=on_started,
                )
            if prev_active_name and prev_active_name not in {job.original_filename, new_path.name}:
                (directory / prev_active_name).unlink(missing_ok=True)
            job.filename = new_path.name
            job.final_size = new_path.stat().st_size
            job.transcoded_preset = preset
            await self._complete_ready(job)
            logger.info(
                "Transcode %s (%s) complete: %s (%s -> %s bytes, original kept)",
                job.id, preset, new_path.name, job.original_size, job.final_size,
            )
        except asyncio.CancelledError:
            self._revert_transcode(job)
            await self._emit_job(job)
        except Exception as exc:
            logger.exception("Transcode job %s failed", job.id)
            self._revert_transcode(job, error=exc)
            await self._emit_job(job)
        finally:
            self._cleanup_task_state(job.id, self._active_transcodes, directory)
            if not self._shutting_down:
                asyncio.create_task(self._schedule_transcodes())

    async def cancel_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        job = self.get_job(session_id, job_id)
        if not job:
            return None
        if job.status == "queued":
            job.status = "cancelled"
            job.resumable = has_resumable_parts(self.job_dir(job.id))
            await self._emit_job(job)
        elif job.status in {"starting", "downloading", "recording", "processing"}:
            self._cancel_requested.add(job.id)
            self._cancel_live_timer(job.id)
            if (clip_task := self._active_clips.get(job.id)) and not clip_task.done():
                clip_task.cancel()
            elif (proc := self._active_procs.get(job.id)) and proc.returncode is None:
                asyncio.create_task(terminate_process_group(proc, signal.SIGINT, grace_seconds=3.0))
            elif (task := self._active_downloads.get(job.id)) and not task.done():
                task.cancel()
        elif job.status == "transcoding":
            if job.id in self._transcode_queue:
                self._transcode_queue.remove(job.id)
                self._revert_transcode(job)
                await self._emit_job(job)
            else:
                self._cancel_requested.add(job.id)
                if (task := self._active_transcodes.get(job.id)) and not task.done():
                    task.cancel()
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
        if (proc := self._active_procs.get(job.id)) and proc.returncode is None:
            asyncio.create_task(terminate_process_group(proc, signal.SIGINT, grace_seconds=12.0))
        return job

    async def resume_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        job = self.get_job(session_id, job_id)
        if not job or job.status not in {"cancelled", "failed"}:
            return job
        if job.from_live:
            raise ValueError("Cannot retry a clip created from a livestream recording.")
        directory = self.job_dir(job.id)
        if (
            job.mode == "video"
            and job.transcode_preset in _TRANSCODE_PRESETS
            and job.filename
            and (directory / job.filename).is_file()
        ):
            await self._enqueue_transcode(job)
            return job
        if job.is_live:
            _remove_dir_silent(directory)
            job.resumable = False
        job.status = "queued"
        job.error = job.error_details = job.speed = job.eta = job.completed_at = None
        await self._emit_job(job)
        await self._schedule_downloads()
        return job

    async def request_post_transcode(
        self, session_id: str, job_id: str, preset: Literal["balanced", "compact"]
    ) -> DownloadJob | None:
        job = self.get_job(session_id, job_id)
        if not job:
            return None
        if job.mode != "video":
            raise ValueError("Server-side transcoding is only available for video downloads.")
        if job.status not in DONE_JOB_STATUSES:
            raise ValueError("Only completed video downloads can be transcoded.")
        if job.active_transfers > 0:
            raise ValueError("Cannot transcode while the file is currently being downloaded or clipped.")
        if not (source_path := self._resolve_job_file(job, prefer_original=True)):
            raise ValueError("Media file is no longer available on disk.")
        job.original_filename = job.original_filename or source_path.name
        job.original_size = job.original_size or source_path.stat().st_size
        job.pre_transcode_status = job.status
        job.transcode_preset = preset
        job.transcode_requested_post = True
        await self._enqueue_transcode(job)
        return job

    async def create_clip_from_job(
        self, session_id: str, source_job_id: str, req: ClipJobRequest
    ) -> DownloadJob | None:
        source = self.get_job(session_id, source_job_id)
        if not source:
            return None
        if source.status not in DONE_JOB_STATUSES:
            raise ValueError("Only completed downloads can be clipped.")
        self._check_job_capacity(session_id, 1)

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
        start_label = format_timestamp(eff_start)
        end_label = format_timestamp(end_sec) if end_sec is not None else "end"
        if full_duration is not None and eff_start >= full_duration:
            raise ValueError(f"Clip start ({start_label}) exceeds video duration ({format_timestamp(full_duration)}).")

        base_title = strip_clip_tag(source.title or source.url)
        prefer_original = req.source_variant == "original"
        is_exact_video = bool(req.exact_cut) and source.mode == "video"
        common_fields = dict(
            id=str(uuid.uuid4()), session_id=session_id, url=source.url, site_key=source.site_key,
            mode=source.mode, resolution=source.resolution, audio_format=source.audio_format,
            clip_start=eff_start, clip_end=end_sec, exact_cut=bool(req.exact_cut),
            thumbnail=source.thumbnail, duration=full_duration, source_duration=full_duration,
        )

        local_source_job = source
        local_start, local_end = eff_start, end_sec
        use_label_bounds = False

        if is_source_clip:
            src_start, src_end = source.clip_start or 0.0, source.clip_end
            exceeds = eff_start < src_start - 1e-3 or (
                src_end is not None and (end_sec is None or end_sec > src_end + 1e-3)
            )
            if exceeds and is_from_live:
                parent = self.get_job(session_id, source.parent_job_id) if source.parent_job_id else None
                if not (
                    parent and parent.status in DONE_JOB_STATUSES
                    and self._resolve_job_file(parent, prefer_original=prefer_original)
                ):
                    raise ValueError(
                        "Cannot expand a clip from a livestream recording after the full recording has been dismissed."
                    )
                local_source_job = parent
            elif exceeds:
                await asyncio.to_thread(validate_url_target, source.url, allow_private=self._config.allow_private_urls)
                preset = (
                    source.transcoded_preset
                    if source.mode == "video" and not prefer_original and source.transcoded_preset in _TRANSCODE_PRESETS
                    else "none"
                )
                redownload_job = DownloadJob(
                    **common_fields, video_container=source.video_container,
                    transcode_preset=preset, status="queued", title=base_title[:300],  # type: ignore[arg-type]
                )
                self._jobs[redownload_job.id] = redownload_job
                await self._emit_job(redownload_job)
                await self._schedule_downloads()
                logger.info(
                    "Re-downloading expanded clip %s from %s (%s–%s)",
                    redownload_job.id, source.id, start_label, end_label,
                )
                return redownload_job
            else:
                local_start = max(0.0, eff_start - src_start)
                local_end = (end_sec - src_start) if end_sec is not None else None
                use_label_bounds = True

        source_path = self._resolve_job_file(local_source_job, prefer_original=prefer_original)
        if not source_path:
            raise ValueError("Source media file is no longer available on disk.")

        clip_job = DownloadJob(
            **common_fields,
            video_container="mp4" if is_exact_video else source.video_container,
            status="processing", progress=0.0,
            title=f"{base_title} [Clip {start_label}–{end_label}]"[:300],
            from_live=is_from_live,
            parent_job_id=source.parent_job_id if is_source_clip else source.id,
        )
        self._jobs[clip_job.id] = clip_job
        await self._emit_job(clip_job)

        local_source_job.active_transfers += 1
        sem = self._cpu_encode_sem if is_exact_video else self._clip_sem

        async def _run_clip() -> None:
            clip_dir = self.job_dir(clip_job.id)
            try:
                on_prog, on_started = self._ffmpeg_callbacks(clip_job)
                async with sem:
                    if clip_job.id in self._cancel_requested or clip_job.id not in self._jobs:
                        raise asyncio.CancelledError()
                    out_path, out_dur = await run_local_clip(
                        source_path=source_path, dest_dir=clip_dir, clip_start=local_start, clip_end=local_end,
                        exact_cut=bool(req.exact_cut), mode=source.mode, audio_format=source.audio_format,
                        threads=self._config.transcode_threads, on_progress=on_prog, on_process_started=on_started,
                        label_start=eff_start if use_label_bounds else None,
                        label_end=end_sec if use_label_bounds else None,
                    )
                if clip_job.id in self._cancel_requested or clip_job.id not in self._jobs:
                    out_path.unlink(missing_ok=True)
                    raise asyncio.CancelledError()
                size = out_path.stat().st_size
                clip_job.filename = clip_job.original_filename = out_path.name
                clip_job.final_size = clip_job.original_size = size
                clip_job.duration = out_dur
                await self._complete_ready(clip_job)
                logger.info(
                    "Local clip %s created from %s: %s (%d bytes)",
                    clip_job.id, local_source_job.id, out_path.name, size,
                )
            except (asyncio.CancelledError, Exception) as exc:
                if isinstance(exc, asyncio.CancelledError) or clip_job.id in self._cancel_requested:
                    clip_job.status = "cancelled"
                    clip_job.resumable = False
                else:
                    logger.exception("Local clip %s failed", clip_job.id)
                    _set_job_failed(clip_job, exc, "Clipping failed.")
                await self._emit_job(clip_job)
            finally:
                local_source_job.active_transfers = max(0, local_source_job.active_transfers - 1)
                self._cleanup_task_state(clip_job.id, self._active_clips, clip_dir)

        self._active_clips[clip_job.id] = asyncio.create_task(_run_clip(), name=f"clip-{clip_job.id[:8]}")
        return clip_job

    async def _wait_for_active_task(self, job_id: str, timeout: float = 2.0) -> None:
        task = next((m[job_id] for m in self._task_registries if m.get(job_id)), None)
        if task:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def _remove_job_record(self, session_id: str, job_id: str, *, prune: bool = True) -> None:
        self._jobs.pop(job_id, None)
        _remove_dir_silent(self.job_dir(job_id))
        await self._push_session(session_id, "job_removed", {"id": job_id})
        if prune:
            await self._prune_empty_playlists(session_id)

    async def dismiss_job(self, session_id: str, job_id: str) -> bool:
        job = self.get_job(session_id, job_id)
        if not job:
            return False
        if job.status in ACTIVE_JOB_STATUSES:
            await self.cancel_job(session_id, job_id)
            await self._wait_for_active_task(job_id)
        if job.active_transfers > 0:
            raise ValueError("Cannot dismiss while file transfer is in progress.")
        await self._remove_job_record(session_id, job_id)
        return True

    async def mark_downloaded(self, job: DownloadJob) -> None:
        if job.id not in self._jobs or job.status not in DONE_JOB_STATUSES:
            return
        job.status = "downloaded"
        job.completed_at = time.time()
        await self._emit_job(job)
        logger.info("Marked download %s as downloaded (retained until dismiss or TTL expiry)", job.id)

    async def cleanup_ephemeral_for_session(self, session_id: str) -> int:
        to_remove = [
            j for j in self._session_jobs(session_id)
            if j.status in {"cancelled", "downloaded"} and j.active_transfers == 0
        ]
        for job in to_remove:
            await self._remove_job_record(session_id, job.id, prune=False)
        await self._prune_empty_playlists(session_id)
        return len(to_remove)

    async def cancel_playlist_group(self, session_id: str, group_id: str) -> int:
        if not self.get_playlist_group(session_id, group_id):
            return 0
        count = 0
        for job in self._group_jobs(session_id, group_id):
            if job.status in ACTIVE_JOB_STATUSES:
                await self.cancel_job(session_id, job.id)
                count += 1
        return count

    async def dismiss_playlist_group(self, session_id: str, group_id: str) -> int:
        if not self.get_playlist_group(session_id, group_id):
            return 0
        count = 0
        for job in self._group_jobs(session_id, group_id):
            if job.active_transfers == 0:
                with contextlib.suppress(ValueError):
                    if await self.dismiss_job(session_id, job.id):
                        count += 1
        await self._prune_empty_playlists(session_id)
        return count

    async def expire_job(self, job: DownloadJob) -> None:
        if job.active_transfers > 0:
            return
        if any(job.id in m for m in self._task_registries):
            await self.cancel_job(job.session_id, job.id)
            await self._wait_for_active_task(job.id)
        await self._remove_job_record(job.session_id, job.id)

    async def _prune_empty_playlists(self, session_id: str) -> None:
        active = {j.playlist_group_id for j in self._session_jobs(session_id) if j.playlist_group_id}
        for gid, grp in list(self._playlist_groups.items()):
            if grp.session_id == session_id and gid not in active:
                self._playlist_groups.pop(gid, None)
                await self._push_session(session_id, "playlist_removed", {"id": gid})

    async def shutdown(self) -> None:
        self.close_sse_streams()
        if procs := list(self._active_procs.values()):
            await asyncio.gather(
                *(terminate_process_group(p, signal.SIGTERM, grace_seconds=2.0) for p in procs),
                return_exceptions=True,
            )
        tasks = [t for m in (*self._task_registries, self._live_timers) for t in m.values() if t and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
