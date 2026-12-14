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
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse

from app.config import (
    AppConfig,
    ThumbnailSigner,
    format_timestamp,
    is_valid_http_url,
    normalize_site_key,
    parse_positive_float,
    parse_timestamp_seconds,
    sanitize_error_text,
    terminate_process_group,
    validate_url_target_async,
    write_private_file,
)
from app.cookies import CookieManager
from app.egress_proxy import ValidatingEgressProxy
from app.models import (
    ACTIVE_JOB_STATUSES,
    DONE_JOB_STATUSES,
    ClipJobRequest,
    CreateDownloadRequest,
    DownloadJob,
    PlaylistGroup,
)
from app.probe import ProbeInfoCache
from app.transcoder import (
    AUDIO_CODEC_ARGS,
    FFMPEG_QUIET,
    PRESETS,
    PresetName,
    ffprobe_media,
    run_hevc_transcode,
    run_local_clip,
    strip_clip_tag,
)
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
MULTILINE_PREFIX_RE = re.compile(r"^(\d+):\s*(?=YTDLP_(?:PROG\t|POST\t|META ))")
_VIDEO_CONTAINERS = {"mp4", "mkv", "webm"}
_HMS = r"(\d+):(\d+):(\d+(?:\.\d+)?)"
_FFMPEG_DUR_RE = re.compile(rf"\bDuration:\s*{_HMS}")
_SIZE_MULT = {"B": 1, "kB": 10**3, "KiB": 1024, "MB": 10**6, "MiB": 1024**2, "GB": 10**9, "GiB": 1024**3}
_STARTUP_PHASES = (
    (("solving js", "n challenge"), "Solving JS challenge (Deno)…"),
    (("downloading webpage", "extracting url"), "Fetching page info…"),
    (
        ("downloading player", "downloading android", "downloading tv", "downloading m3u8", "downloading mpd"),
        "Loading stream manifest…",
    ),
)
_YTDLP_PROG_FIELDS = (
    "status downloaded_bytes total_bytes total_bytes_estimate speed eta fragment_index fragment_count elapsed"
)
_YTDLP_BASE_ARGS = (
    "--no-playlist", "--no-quiet", "--newline", "--progress", "--continue", "--no-warnings", "--no-simulate",
    "--windows-filenames", "--downloader-args", "ffmpeg:-stats -stats_period 0.35",
    "--print", "before_dl:YTDLP_META %(.{title,thumbnail,duration,is_live})j",
    "--progress-template",
    "download:YTDLP_PROG\t" + "\t".join(f"%(progress.{f})s" for f in _YTDLP_PROG_FIELDS.split()),
    "--progress-template", "postprocess:YTDLP_POST\t%(progress.status)s\t%(progress.postprocessor)s",
)


def _hms(m: re.Match[str]) -> float:
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


_FFMPEG_FIELDS = (
    ("time_seconds", re.compile(rf"\btime={_HMS}"), _hms),
    (
        "size_bytes",
        re.compile(r"\bL?size=\s*(\d+(?:\.\d+)?)\s*(KiB|kB|MiB|MB|GiB|GB|B)\b"),
        lambda m: int(float(m[1]) * _SIZE_MULT.get(m[2], 1024)),
    ),
    ("speed_x", re.compile(r"\bspeed=\s*(\d+(?:\.\d+)?)x"), lambda m: float(m[1])),
    ("bitrate_bps", re.compile(r"\bbitrate=\s*(\d+(?:\.\d+)?)\s*kbits/s"), lambda m: float(m[1]) * 125.0),
)


def parse_ffmpeg_progress_line(line: str) -> dict | None:
    if "time=" not in line and "size=" not in line:
        return None
    res = {k: fn(m) for k, rx, fn in _FFMPEG_FIELDS if (m := rx.search(line))}
    return res if ("time_seconds" in res or "size_bytes" in res) else None


async def _drain_stream(stream: asyncio.StreamReader, on_line) -> None:
    buf = b""
    while chunk := await stream.read(4096):
        buf += chunk
        if b"\r" in buf or b"\n" in buf:
            *parts, buf = re.split(rb"[\r\n]+", buf)
        elif len(buf) > 16384:
            parts, buf = [buf], b""
        else:
            continue
        for part in parts:
            if text := part.decode("utf-8", "replace").strip():
                on_line(text)
    if text := buf.decode("utf-8", "replace").strip():
        on_line(text)


async def _read_bounded_bytes(stream: asyncio.StreamReader, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await stream.read(65536):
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


def _pct(num: float, den: float, cap: float = 100.0) -> float:
    return min(cap, round(num * 100.0 / den, 1))


def _clip_duration_seconds(job: DownloadJob) -> float | None:
    if job.clip_start is None and job.clip_end is None:
        return None
    start = max(0.0, job.clip_start or 0.0)
    end = job.clip_end if job.clip_end is not None else job.duration
    return (end - start) if (end is not None and end > start) else None


def _parse_clip_bounds(raw_start: str | None, raw_end: str | None, *, require_any: bool = False):
    start, end = parse_timestamp_seconds(raw_start), parse_timestamp_seconds(raw_end)
    if require_any and start is None and end is None:
        raise ValueError("Please specify a clip start and/or end time.")
    eff_start = (start or 0.0) if require_any else start
    if eff_start is not None and end is not None and end <= eff_start:
        raise ValueError("Clip end time must be greater than start time.")
    return eff_start, end


def _sanitize_thumbnail(val: object) -> str | None:
    return s if isinstance(val, str) and (s := val.strip()) and len(s) <= 2048 and is_valid_http_url(s) else None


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


def _cancel_task(registry: dict[str, asyncio.Task], job_id: str, *, pop: bool = False) -> bool:
    if (task := registry.pop(job_id, None) if pop else registry.get(job_id)) and not task.done():
        task.cancel()
        return True
    return False


def _update_ytdlp_progress(
    job: DownloadJob, parts: list[str], stream_idx: int, stats: dict[int, tuple],
    now: float, t0: float, last_emit: float,
) -> float | None:
    is_done = parts[1] == "finished"
    dl_f, tot_f, est_f, speed, eta, fi_f, fc_f, elapsed = (_safe_float(v) for v in parts[2:10])
    dl, fidx, fcnt = int(dl_f or 0), int(fi_f or 0), int(fc_f or 0)
    total = int(t) if (t := tot_f or est_f) is not None else None
    if stream_idx > 0:
        stats[stream_idx] = (
            is_done, dl, total or (dl if is_done else 0), 0.0 if is_done else (speed or 0.0),
            0.0 if is_done else eta, fidx, fcnt,
        )
    if not is_done and now - last_emit < 0.25:
        return None
    if stream_idx > 0 and len(stats) > 1:
        fins, dls, tots, spds, etas, fis, fcs = zip(*stats.values())
        is_done, dl, total, speed = all(fins), sum(dls), sum(tots) or None, sum(spds) or None
        eta, fidx, fcnt = max((e for e in etas if e is not None), default=None), sum(fis), sum(fcs)
    job.downloaded_bytes, job.speed, job.status_detail = dl, speed, None
    if job.is_live:
        job.total_bytes, job.eta, job.status, job.progress = total, eta, "recording", None
        job.elapsed_recording = elapsed if elapsed is not None else now - t0
        return now
    job.status = "downloading"
    if is_done:
        job.total_bytes, job.progress, job.speed, job.eta = total, 100.0, None, None
        return now
    clip_dur = _clip_duration_seconds(job)
    clip_ratio = clip_dur / job.duration if clip_dur and (job.duration or 0) > clip_dur else None
    has_tot, has_frags = bool(total and total > 0), fcnt > 0 and fidx > 0
    if clip_ratio is None:
        job.total_bytes, job.eta = total, eta
        job.progress = _pct(dl, total) if has_tot else (_pct(fidx, fcnt) if has_frags else None)
        return now
    job.full_video_bytes = total if has_tot else job.full_video_bytes
    est_tot = max(dl, int(total * clip_ratio)) if has_tot else None
    if has_frags:
        job.progress = _pct(fidx, fcnt, 99.9)
        if (new_tot := max(dl, int(dl * fcnt / fidx)) if dl > 0 else est_tot) is not None:
            job.total_bytes = new_tot
    else:
        job.total_bytes, job.progress = (est_tot, _pct(dl, est_tot, 99.9)) if est_tot is not None else (None, None)
    job.eta = max(0.0, (job.total_bytes - dl) / speed) if job.total_bytes and speed and speed > 0 else None
    return now


def _update_ffmpeg_progress(job: DownloadJob, ff: dict, now: float, t0: float, last_t: float, last_b: int) -> int:
    size_b, t_sec, spd_x = ff.get("size_bytes"), ff.get("time_seconds"), ff.get("speed_x")
    if size_b is not None and size_b >= 0:
        if size_b > last_b:
            job.speed, last_b = (size_b - last_b) / max(0.05, now - last_t), size_b
        job.downloaded_bytes = size_b
    elif "bitrate_bps" in ff and spd_x is not None:
        job.speed = ff["bitrate_bps"] * spd_x
    job.status_detail = None
    if job.is_live:
        job.status, job.progress = "recording", None
        job.elapsed_recording = t_sec if t_sec is not None else now - t0
        return last_b
    job.status, clip_dur = "downloading", _clip_duration_seconds(job)
    target_dur = clip_dur or job.duration
    if t_sec is not None and target_dur and target_dur > 0:
        job.progress = pct = _pct(t_sec, target_dur, 99.9)
        if size_b and pct > 2.0:
            job.total_bytes = est_tot = int(size_b * 100.0 / pct)
            if clip_dur and (job.duration or 0) > clip_dur and not job.full_video_bytes:
                job.full_video_bytes = int(est_tot * job.duration / clip_dur)
        if spd_x and spd_x > 0:
            job.eta = max(0.0, (target_dur - t_sec) / spd_x)
    return last_b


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
        self._active_downloads: dict[str, asyncio.Task] = {}
        self._active_clips: dict[str, asyncio.Task] = {}
        self._active_transcodes: dict[str, asyncio.Task] = {}
        self._task_registries = (self._active_downloads, self._active_clips, self._active_transcodes)
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._live_timers: dict[str, asyncio.Task] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._active_tmp_names: set[str] = set()
        self._cancel_requested: set[str] = set()
        self._stop_save_requested: set[str] = set()
        self._site_rr_order: deque[str] = deque()
        self._transcode_queue: deque[str] = deque()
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
            if not t.cancelled() and (exc := t.exception()) is not None:
                logger.error("Background task %s failed: %s", t.get_name(), exc)

        task.add_done_callback(_done)
        return task

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    def _emit(self, session_id: str | None, event: str | None, data: dict | None = None) -> None:
        item = None if event is None else {"event": event, "data": data}
        targets = (self._subscribers.get(session_id, ()),) if session_id is not None else self._subscribers.values()
        for subs in list(targets):
            for q in list(subs):
                while True:
                    try:
                        q.put_nowait(item)
                        break
                    except asyncio.QueueFull:
                        with suppress(asyncio.QueueEmpty):
                            q.get_nowait()

    def close_sse_streams(self) -> None:
        self._shutting_down = True
        self._emit(None, None)

    def job_dir(self, job_id: str) -> Path:
        return self._config.downloads_dir / job_id

    def tracked_job_ids(self) -> set[str]:
        return set(self._jobs)

    def active_tmp_names(self) -> set[str]:
        return set(self._active_tmp_names)

    def all_jobs(self) -> list[DownloadJob]:
        return list(self._jobs.values())

    def _has_active_task(self, job_id: str) -> bool:
        return any(job_id in reg for reg in self._task_registries)

    def _session_jobs(self, sid: str, gid: str | None = None) -> list[DownloadJob]:
        return [j for j in self._jobs.values() if j.session_id == sid and (gid is None or j.playlist_group_id == gid)]

    def _resolve_job_file(self, job: DownloadJob, *, prefer_original: bool = False) -> Path | None:
        names = (job.original_filename, job.filename) if prefer_original else (job.filename,)
        return next((p for n in names if n and (p := self.job_dir(job.id) / n).is_file()), None)

    def _check_job_capacity(self, session_id: str, count: int = 1) -> None:
        if len(self._session_jobs(session_id)) + count > MAX_JOBS_PER_SESSION:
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

    async def broadcast_settings(self, settings_data: dict) -> None:
        self._emit(None, "settings_updated", settings_data)

    def _emit_job(self, job: DownloadJob, *, register: bool = False, clear: str = "", **updates) -> None:
        for field_name in clear.split():
            setattr(job, field_name, None)
        for key, val in updates.items():
            setattr(job, key, val)
        if register:
            self._jobs[job.id] = job
        if job.id in self._jobs:
            job.updated_at = time.time()
            self._emit(job.session_id, "job_updated", job.to_dict())

    def _emit_failed(self, job: DownloadJob, exc: Exception, fallback: str, **extra) -> None:
        raw = self._sanitize_error(str(exc).strip())
        first = next((ln for ln in raw.splitlines() if ln.strip()), fallback)
        self._emit_job(
            job, status="failed", clear="speed eta", error=first[:240], error_details=raw[:4000] or None, **extra
        )

    def _complete_ready(self, job: DownloadJob) -> None:
        self._emit_job(
            job,
            status="ready",
            progress=100.0,
            completed_at=time.time(),
            clear="status_detail speed eta transcode_speed",
        )

    def _spawn(self, registry: dict[str, asyncio.Task], job_id: str, coro, prefix: str) -> None:
        registry[job_id] = asyncio.create_task(coro, name=f"{prefix}-{job_id[:8]}")

    def get_session_snapshot(self, session_id: str) -> dict:
        def _sorted(items):
            return sorted((x.to_dict() for x in items), key=lambda d: d["created_at"], reverse=True)

        groups = (g for g in self._playlist_groups.values() if g.session_id == session_id)
        return {"jobs": _sorted(self._session_jobs(session_id)), "playlists": _sorted(groups)}

    def get_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        return job if (job := self._jobs.get(job_id)) and job.session_id == session_id else None

    def get_playlist_group(self, session_id: str, group_id: str) -> PlaylistGroup | None:
        return grp if (grp := self._playlist_groups.get(group_id)) and grp.session_id == session_id else None

    def get_playlist_downloadable_jobs(self, session_id: str, group_id: str) -> list[DownloadJob]:
        ready = (j for j in self._session_jobs(session_id, group_id) if j.status in DONE_JOB_STATUSES and j.filename)
        return sorted(ready, key=lambda j: (j.playlist_index or 0, j.created_at))

    async def enqueue(self, session_id: str, req: CreateDownloadRequest) -> dict:
        url = req.url.strip()
        await validate_url_target_async(url, allow_private=self._config.allow_private_urls)
        res = req.resolution.strip().lower()
        if res != "best" and (not res.isdigit() or not 144 <= int(res) <= 8640):
            raise ValueError("Invalid resolution value.")
        clip_start, clip_end = _parse_clip_bounds(req.clip_start, req.clip_end)
        common = dict(
            session_id=session_id,
            mode=req.mode,
            resolution=res,
            video_container=req.video_container,
            audio_format=req.audio_format,
            transcode_preset=req.transcode_preset if req.mode == "video" else "none",
        )

        jobs: list[DownloadJob] = []
        group: PlaylistGroup | None = None
        if req.download_playlist:
            if not req.playlist_entries:
                raise ValueError("No valid videos selected in playlist.")
            if len(req.playlist_entries) > MAX_PLAYLIST_ENTRIES:
                raise ValueError(f"Playlists are limited to {MAX_PLAYLIST_ENTRIES} videos per request.")
            valid = [e for e in req.playlist_entries if is_valid_http_url(e.url)]
            if not valid:
                raise ValueError("No valid videos selected in playlist.")

            if not self._config.allow_private_urls:
                checked_hosts: set[tuple[str, int]] = set()
                for entry in valid:
                    e_url = entry.url.strip()
                    p = urlparse(e_url)
                    port = p.port if p.port is not None else (443 if p.scheme == "https" else 80)
                    key = ((p.hostname or "").lower(), port)
                    if key not in checked_hosts:
                        await validate_url_target_async(e_url, allow_private=False)
                        checked_hosts.add(key)

            parsed_entries: list[dict] = []
            for idx, entry in enumerate(valid, start=1):
                entry_url = entry.url.strip()
                dur_val = parse_positive_float(entry.duration)
                thumb, thumb_proxy = self._accept_client_thumbnail(session_id, entry.thumbnail)
                parsed_entries.append(
                    {
                        "url": entry_url,
                        "index": entry.index if entry.index is not None else idx,
                        "title": (entry.title or entry_url).strip()[:300] or entry_url[:300],
                        "thumbnail": thumb,
                        "thumbnail_proxy": thumb_proxy,
                        "duration": dur_val,
                    }
                )

            # Atomic capacity check + synchronous insertion (no await between check and dict writes)
            self._check_job_capacity(session_id, len(parsed_entries))
            gid, pl_title = str(uuid.uuid4()), (req.playlist_title or "Playlist").strip()[:200]
            group = PlaylistGroup(id=gid, session_id=session_id, title=pl_title, url=url)
            self._playlist_groups[gid] = group
            for item in parsed_entries:
                job = DownloadJob(
                    id=str(uuid.uuid4()),
                    url=item["url"],
                    site_key=normalize_site_key(item["url"]),
                    playlist_group_id=gid,
                    playlist_title=pl_title,
                    playlist_index=item["index"],
                    title=item["title"],
                    thumbnail=item["thumbnail"],
                    thumbnail_proxy=item["thumbnail_proxy"],
                    duration=item["duration"],
                    source_duration=item["duration"],
                    **common,
                )
                self._jobs[job.id] = job
                jobs.append(job)

            self._emit(session_id, "playlist_added", group.to_dict())
            for job in jobs:
                self._emit_job(job)
        else:
            # Atomic capacity check + synchronous insertion
            self._check_job_capacity(session_id, 1)
            safe_dur = parse_positive_float(req.duration)
            thumb, thumb_proxy = self._accept_client_thumbnail(session_id, req.thumbnail)
            live, cap = bool(req.is_live), self._config.max_live_duration_seconds
            max_dur = min(req.max_duration_seconds, cap) if live and req.max_duration_seconds else None
            job = DownloadJob(
                id=str(uuid.uuid4()),
                url=url,
                site_key=normalize_site_key(url),
                clip_start=None if live else clip_start,
                clip_end=None if live else clip_end,
                exact_cut=False if live else bool(req.exact_cut),
                is_live=live,
                live_from_start=live and bool(req.live_from_start),
                max_duration_seconds=max_dur,
                title=req.title.strip()[:300] if req.title else None,
                thumbnail=thumb,
                thumbnail_proxy=thumb_proxy,
                duration=safe_dur,
                source_duration=safe_dur,
                **common,
            )
            self._emit_job(job, register=True)
            jobs.append(job)

        await self._schedule_downloads()
        return {"jobs": [j.to_dict() for j in jobs], "playlist": group.to_dict() if group else None}

    def _pick_next_queued_job(self) -> DownloadJob | None:
        if len(self._active_downloads) >= self._config.max_concurrent_downloads:
            return None
        active = [j for jid in self._active_downloads if (j := self._jobs.get(jid))]
        per_site, eligible, site_cap = Counter(j.site_key for j in active), {}, self._config.max_concurrent_per_site
        for job in self._jobs.values():
            if job.status == "queued" and job.id not in self._active_downloads and per_site[job.site_key] < site_cap:
                eligible.setdefault(job.site_key, []).append(job)
        if not eligible:
            return None
        order = [s for s in self._site_rr_order if s in eligible]
        self._site_rr_order = deque(order + [s for s in sorted(eligible) if s not in self._site_rr_order])
        site = self._site_rr_order[0]
        self._site_rr_order.rotate(-1)
        cands = sorted(eligible[site], key=lambda j: j.created_at)
        busy = {j.session_id for j in active if j.site_key == site}
        return next((j for j in cands if j.session_id not in busy), cands[0])

    async def _schedule_downloads(self) -> None:
        if self._shutting_down:
            return
        async with self._scheduler_lock:
            while not self._shutting_down and (job := self._pick_next_queued_job()):
                self._emit_job(job, status="starting", progress=0.0, clear="error error_details speed eta")
                self._spawn(self._active_downloads, job.id, self._run_download_job(job), "dl")

    async def _schedule_transcodes(self) -> None:
        if self._shutting_down:
            return
        async with self._scheduler_lock:
            limit = self._config.max_concurrent_transcodes
            while not self._shutting_down and self._transcode_queue and len(self._active_transcodes) < limit:
                job = self._jobs.get(job_id := self._transcode_queue.popleft())
                if job and job.status == "transcoding" and job_id not in self._active_transcodes:
                    self._spawn(self._active_transcodes, job_id, self._run_transcode_job(job), "xc")

    async def _enqueue_transcode(self, job: DownloadJob) -> None:
        self._emit_job(
            job, status="transcoding", progress=0.0, clear="speed transcode_speed eta error error_details"
        )
        self._transcode_queue.append(job.id)
        await self._schedule_transcodes()

    def _ffmpeg_callbacks(self, job: DownloadJob):
        async def _on_progress(pct: float | None, spd: str | None, eta: float | None) -> None:
            self._emit_job(job, progress=pct, transcode_speed=spd, eta=eta)

        return _on_progress, lambda proc: self._active_procs.__setitem__(job.id, proc)

    def _signal_job_proc(self, job_id: str, grace: float, *, name_prefix: str = "kill") -> bool:
        if (proc := self._active_procs.get(job_id)) and proc.returncode is None:
            self._spawn_bg(
                terminate_process_group(proc, signal.SIGINT, grace_seconds=grace),
                name=f"{name_prefix}-{job_id[:8]}",
            )
            return True
        return False

    async def _cleanup_task_state(self, job_id: str, registry: dict[str, asyncio.Task], directory: Path) -> None:
        self._active_procs.pop(job_id, None)
        registry.pop(job_id, None)
        self._cancel_requested.discard(job_id)
        if job_id not in self._jobs:
            await asyncio.to_thread(_remove_dir_silent, directory)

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
        out_tmpl = f"{escaped_dir}{os.sep}%(title).150B [%(id)s].%(ext)s"
        prefix = command_prefix if command_prefix is not None else self._ytdlp.command_prefix()
        cmd = [*prefix, *_YTDLP_BASE_ARGS, "-o", out_tmpl]
        if not job.is_live and self._config.max_download_filesize_mb > 0:
            cmd += ["--max-filesize", f"{self._config.max_download_filesize_mb}M"]
        if proxy_url:
            cmd += ["--proxy", proxy_url]
        if impersonate:
            cmd += ["--impersonate", impersonate]
        if cookie_path:
            cmd += ["--cookies", str(cookie_path)]
        if job.mode == "audio":
            cmd += [
                "-f", "bestaudio/best", "-x", "--audio-format", job.audio_format,
                "--audio-quality", "0", "--embed-metadata",
            ]
        else:
            h = None if job.resolution == "best" else int(job.resolution)
            fmt = (
                "bestvideo*+bestaudio/best"
                if h is None
                else f"bestvideo*[height<={h}]+bestaudio/best[height<={h}]/best"
            )
            cmd += ["-f", fmt]
            if job.video_container in _VIDEO_CONTAINERS:
                cmd += ["--merge-output-format", job.video_container]
        if not job.is_live and (job.clip_start is not None or job.clip_end is not None):
            end_s = format_timestamp(job.clip_end) if job.clip_end is not None else "inf"
            cmd += ["--download-sections", f"*{format_timestamp(job.clip_start or 0.0)}-{end_s}"]
            if job.exact_cut:
                cmd.append("--force-keyframes-at-cuts")
        if job.is_live:
            cmd += ["--hls-use-mpegts", *(["--live-from-start"] if job.live_from_start else [])]
        return [*cmd, *(["--load-info-json", str(info_json_path)] if info_json_path else ["--", job.url])]

    def _start_live_failsafe_timer(self, job: DownloadJob) -> None:
        if job.id in self._live_timers:
            return
        max_live = self._config.max_live_duration_seconds
        limit = min(job.max_duration_seconds or max_live, max_live)

        async def _timer() -> None:
            with suppress(asyncio.CancelledError):
                await asyncio.sleep(limit)
                if job.id in self._active_downloads and job.id not in self._cancel_requested:
                    logger.info("Live recording %s reached max duration (%ds); triggering Stop & Save", job.id, limit)
                    await self.stop_and_save_job(job.session_id, job.id)

        self._spawn(self._live_timers, job.id, _timer(), "live-cap")

    async def _finalize_live_raw_file(self, job: DownloadJob, raw_file: Path, directory: Path) -> Path:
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

        last_err = b""
        for ext, extra in (primary, ("mkv", ["-c", "copy"])):
            out_path, tmp_out = directory / f"{stem}.{ext}", directory / f".finalizing.{ext}"
            rc, stderr_b = await _run_remux([*FFMPEG_QUIET, "-i", str(raw_file), *extra, str(tmp_out)], tmp_out)
            if job.id in self._cancel_requested:
                await asyncio.to_thread(tmp_out.unlink, True)
                raise asyncio.CancelledError()
            ok = await asyncio.to_thread(lambda p=tmp_out: rc == 0 and p.is_file() and p.stat().st_size > 0)
            if ok:
                await asyncio.to_thread(os.replace, tmp_out, out_path)
                if out_path != raw_file:
                    await asyncio.to_thread(raw_file.unlink, True)
                return out_path
            await asyncio.to_thread(tmp_out.unlink, True)
            if not last_err:
                last_err = stderr_b

        if raw_file.name.endswith(".part"):
            fallback = directory / raw_file.name[:-5]
            await asyncio.to_thread(os.replace, raw_file, fallback)
            return fallback
        logger.warning("Live remux fallback used for %s (%s)", job.id, last_err.decode("utf-8", errors="replace").strip())
        return raw_file

    async def _exec_ytdlp(
        self,
        job: DownloadJob,
        cmd: list[str],
        stderr_lines: deque[str],
        active_proxy: ValidatingEgressProxy | None,
    ) -> int:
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
            self._start_live_failsafe_timer(job)
            self._emit_job(job, status="recording", elapsed_recording=0.0)
        last_emit, last_ff_bytes, stream_stats = 0.0, 0, {}
        live_start = last_ff_time = time.monotonic()

        def _handle(raw: str, is_stderr: bool) -> None:
            nonlocal last_emit, last_ff_bytes, last_ff_time
            m_idx = MULTILINE_PREFIX_RE.match(raw)
            s_idx, line = (int(m_idx[1]), raw[m_idx.end():]) if m_idx else (0, raw)
            if not is_stderr and line.startswith("YTDLP_META "):
                with suppress(json.JSONDecodeError):
                    if isinstance(meta := json.loads(line[11:]), dict):
                        if isinstance(t := meta.get("title"), str) and (clean := t.strip()) and clean != "NA":
                            job.title = clean[:300]
                        if thumb := _sanitize_thumbnail(meta.get("thumbnail")):
                            job.thumbnail = thumb
                            if self._thumb_signer is not None:
                                job.thumbnail_proxy = self._thumb_signer.register_and_sign(job.session_id, thumb)
                        if (dur := parse_positive_float(meta.get("duration"))) is not None:
                            job.duration = dur
                            if not job.source_duration:
                                job.source_duration = dur
                        if meta.get("is_live") and not job.is_live:
                            job.is_live, job.status = True, "recording"
                            self._start_live_failsafe_timer(job)
                        elif job.status == "starting":
                            job.status_detail = "Connecting to media stream…"
                        self._emit_job(job)
            elif line.startswith("YTDLP_POST\t"):
                self._emit_job(
                    job,
                    status="processing",
                    status_detail="Merging / finalizing media…",
                    progress=100.0,
                    clear="speed eta",
                )
            elif line.startswith("YTDLP_PROG\t"):
                if len(parts := line.split("\t")) >= 10:
                    emitted = _update_ytdlp_progress(
                        job, parts, s_idx, stream_stats, time.monotonic(), live_start, last_emit
                    )
                    if emitted is not None:
                        last_emit = emitted
                        self._emit_job(job)
            elif is_stderr:
                if not job.duration and (dm := _FFMPEG_DUR_RE.search(line)) and (dur := _hms(dm)) > 0:
                    job.duration = dur
                    if not job.source_duration:
                        job.source_duration = dur
                if (ff := parse_ffmpeg_progress_line(line)) is None:
                    stderr_lines.append(line)
                elif (now := time.monotonic()) - last_emit >= 0.25:
                    last_ff_bytes = _update_ffmpeg_progress(job, ff, now, live_start, last_ff_time, last_ff_bytes)
                    last_emit = last_ff_time = now
                    self._emit_job(job)
            elif job.status == "starting":
                low = line.lower()
                detail = next((msg for keys, msg in _STARTUP_PHASES if any(k in low for k in keys)), None)
                if detail is None and line.startswith("[info]") and "downloading" in low:
                    detail = "Starting stream transfer…"
                if detail and detail != job.status_detail:
                    self._emit_job(job, status_detail=detail)

        assert proc.stdout is not None and proc.stderr is not None
        await asyncio.gather(
            _drain_stream(proc.stdout, lambda s: _handle(s, False)),
            _drain_stream(proc.stderr, lambda s: _handle(s, True)),
        )
        return await proc.wait()

    async def _run_download_job(self, job: DownloadJob) -> None:
        directory = self.job_dir(job.id)
        await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
        tmps: list[Path] = []
        info_path: Path | None = None
        stderr_lines: deque[str] = deque(maxlen=40)

        active_proxy = None if self._config.allow_private_urls else self._egress_proxy
        proxy_url = active_proxy.proxy_url if active_proxy is not None else None

        try:
            # Re-validate target URL right before execution (defends against DNS rebinding while queued)
            await validate_url_target_async(job.url, allow_private=self._config.allow_private_urls)
            await asyncio.to_thread(self._check_free_disk_sync)

            cookie_path = await asyncio.to_thread(
                self._cookies.build_job_cookie_file, job.session_id, job.url, self._config.tmp_dir
            )
            if cookie_path:
                tmps.append(cookie_path)
            if not job.is_live and self._probe_cache is not None:
                if (raw_cached := self._probe_cache.get_raw_json(job.session_id, job.url)) is not None:
                    info_path = self._config.tmp_dir / f".info-{job.id}.json"
                    await asyncio.to_thread(write_private_file, info_path, raw_cached, 0o600)
                    tmps.append(info_path)
            self._active_tmp_names.update(p.name for p in tmps)

            with self._ytdlp.acquire_command_prefix() as prefix:
                logger.info(
                    "Starting yt-dlp job %s (%s, site=%s, cached_probe=%s, cookies=%s)",
                    job.id, job.mode, job.site_key, info_path is not None, cookie_path is not None,
                )

                async def _run(**kw) -> int:
                    cmd = self.build_ytdlp_command(
                        job, directory, cookie_path, command_prefix=prefix, proxy_url=proxy_url, **kw
                    )
                    return await self._exec_ytdlp(job, cmd, stderr_lines, active_proxy)

                rc = await _run(info_json_path=info_path)

                def _should_impersonate() -> bool:
                    return self._ytdlp.has_impersonate_support() and should_retry_with_impersonate(
                        "\n".join(stderr_lines)
                    )

                retries = (
                    (lambda: bool(info_path), "cached probe info failed", None),
                    (_should_impersonate, "hit bot/403 block; retrying with browser impersonation", IMPERSONATE_FALLBACK_TARGET),
                )
                for cond, reason, imp in retries:
                    if (
                        rc != 0
                        and job.id not in self._cancel_requested
                        and job.id not in self._stop_save_requested
                        and cond()
                    ):
                        logger.info("Job %s %s (rc=%s); retrying", job.id, reason, rc)
                        if self._probe_cache is not None:
                            self._probe_cache.evict(job.session_id, job.url)
                        stderr_lines.clear()
                        rc = await _run(info_json_path=None, impersonate=imp)

            _cancel_task(self._live_timers, job.id, pop=True)
            if job.id in self._cancel_requested:
                raise asyncio.CancelledError()

            if job.id in self._stop_save_requested:
                self._emit_job(job, status="processing", clear="speed eta")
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

            if rc != 0:
                details = "\n".join(stderr_lines).strip()
                cands = [ln for ln in stderr_lines if ln.startswith("ERROR:")] or list(stderr_lines)
                summary = cands[-1] if cands else f"yt-dlp exited with code {rc}"
                raise RuntimeError(summary + (f"\n\n{details}" if details and details != summary else ""))

            payload = await asyncio.to_thread(find_payload, directory)
            if payload is None:
                raise RuntimeError("Download finished without producing a media file.")
            await self._on_download_payload_ready(job, payload)
        except asyncio.CancelledError:
            if (proc := self._active_procs.get(job.id)) and proc.returncode is None:
                await terminate_process_group(proc, signal.SIGINT, grace_seconds=2.0)
            resumable = False if job.is_live else await asyncio.to_thread(has_resumable_parts, directory)
            self._emit_job(job, status="cancelled", clear="speed eta", resumable=resumable)
            logger.info("Job %s cancelled (resumable=%s)", job.id, job.resumable)
        except Exception as exc:
            logger.exception("Download job %s failed", job.id)
            resumable = False if job.is_live else await asyncio.to_thread(has_resumable_parts, directory)
            self._emit_failed(job, exc, "Download failed.", resumable=resumable)
        finally:
            _cancel_task(self._live_timers, job.id, pop=True)
            for tmp in tmps:
                self._active_tmp_names.discard(tmp.name)
                await asyncio.to_thread(tmp.unlink, True)
            self._stop_save_requested.discard(job.id)
            await self._cleanup_task_state(job.id, self._active_downloads, directory)
            if not self._shutting_down:
                self._spawn_bg(self._schedule_downloads(), name="sched-dl")

    async def _on_download_payload_ready(self, job: DownloadJob, payload: Path) -> None:
        size = (await asyncio.to_thread(payload.stat)).st_size
        job.filename = job.original_filename = payload.name
        job.final_size = job.original_size = size
        job.speed = job.eta = None
        job.resumable = False

        if job.clip_start is not None or job.clip_end is not None:
            job.source_duration = job.source_duration or job.duration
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

        if job.mode == "video" and job.transcode_preset in PRESETS:
            job.transcode_requested_post = False
            await self._enqueue_transcode(job)
        else:
            self._complete_ready(job)
            logger.info("Job %s ready: %s (%d bytes)", job.id, payload.name, size)

    async def _revert_transcode(self, job: DownloadJob, *, error: Exception | None = None) -> None:
        has_file = bool(job.filename and await asyncio.to_thread((self.job_dir(job.id) / job.filename).is_file))
        job.transcode_speed = job.eta = None
        if job.transcode_requested_post and has_file:
            job.status, job.progress, job.transcode_requested_post = job.pre_transcode_status, 100.0, False
            job.transcode_preset = job.transcoded_preset or "none"  # type: ignore[assignment]
            if error is not None:
                clean_err = self._sanitize_error(str(error))
                job.error = f"Transcode failed (original preserved): {clean_err[:200]}"
        elif error is not None:
            clean_err = self._sanitize_error(str(error))
            job.status = "failed"
            job.error = f"Transcode failed: {clean_err[:200]}"
            job.error_details = clean_err[:4000]
        else:
            job.status, job.resumable = "cancelled", has_file
        self._emit_job(job)

    async def _run_transcode_job(self, job: DownloadJob) -> None:
        directory = self.job_dir(job.id)
        try:
            source_path = await asyncio.to_thread(self._resolve_job_file, job, prefer_original=True)
            if not source_path:
                raise RuntimeError("Video file is no longer available on disk.")
            if not job.original_filename:
                job.original_filename = source_path.name
                job.original_size = (await asyncio.to_thread(source_path.stat)).st_size
            prev_name = job.filename
            preset: PresetName = "compact" if job.transcode_preset == "compact" else "balanced"
            on_prog, on_started = self._ffmpeg_callbacks(job)
            async with self._cpu_encode_sem:
                new_path = await run_hevc_transcode(
                    source_path,
                    preset=preset,
                    threads=self._config.transcode_threads,
                    keep_source=True,
                    timeout_seconds=float(self._config.transcode_timeout_seconds),
                    on_progress=on_prog,
                    on_process_started=on_started,
                )
            if prev_name and prev_name not in {job.original_filename, new_path.name}:
                await asyncio.to_thread((directory / prev_name).unlink, True)
            job.filename = new_path.name
            job.final_size = (await asyncio.to_thread(new_path.stat)).st_size
            job.transcoded_preset = preset
            self._complete_ready(job)
            logger.info(
                "Transcode %s (%s): %s (%s -> %s bytes)",
                job.id, preset, new_path.name, job.original_size, job.final_size,
            )
        except asyncio.CancelledError:
            await self._revert_transcode(job)
        except Exception as exc:
            logger.exception("Transcode job %s failed", job.id)
            await self._revert_transcode(job, error=exc)
        finally:
            await self._cleanup_task_state(job.id, self._active_transcodes, directory)
            if not self._shutting_down:
                self._spawn_bg(self._schedule_transcodes(), name="sched-xc")

    # ── Job Controls ──────────────────────────────────────────────────────

    async def cancel_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        if not (job := self.get_job(session_id, job_id)):
            return None
        if job.status == "queued":
            resumable = await asyncio.to_thread(has_resumable_parts, self.job_dir(job.id))
            self._emit_job(job, status="cancelled", resumable=resumable)
        elif job.status in {"starting", "downloading", "recording", "processing"}:
            self._cancel_requested.add(job.id)
            _cancel_task(self._live_timers, job.id, pop=True)
            if not _cancel_task(self._active_clips, job.id) and not self._signal_job_proc(job.id, 3.0):
                _cancel_task(self._active_downloads, job.id)
        elif job.status == "transcoding":
            if job.id in self._transcode_queue:
                self._transcode_queue.remove(job.id)
                await self._revert_transcode(job)
            else:
                self._cancel_requested.add(job.id)
                _cancel_task(self._active_transcodes, job.id)
        return job

    async def stop_and_save_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        if not (job := self.get_job(session_id, job_id)):
            return None
        if job.status not in {"recording", "downloading"} or not job.is_live:
            raise ValueError("Stop & Save is only available for active livestream recordings.")
        self._stop_save_requested.add(job.id)
        _cancel_task(self._live_timers, job.id, pop=True)
        self._emit_job(job, status="processing", speed=None)
        self._signal_job_proc(job.id, 12.0, name_prefix="stop-save")
        return job

    async def resume_job(self, session_id: str, job_id: str) -> DownloadJob | None:
        if not (job := self.get_job(session_id, job_id)) or job.status not in {"cancelled", "failed"}:
            return job
        if job.from_live:
            raise ValueError("Cannot retry a clip created from a livestream recording.")

        directory = self.job_dir(job.id)
        has_downloaded_payload = bool(
            job.mode == "video"
            and job.transcode_preset in PRESETS
            and job.filename
            and await asyncio.to_thread((directory / job.filename).is_file)
        )
        if has_downloaded_payload:
            await self._enqueue_transcode(job)
            return job

        # Re-validate target URL before re-queuing (defends against policy changes or DNS rebinding)
        await validate_url_target_async(job.url, allow_private=self._config.allow_private_urls)
        if job.id not in self._jobs or job.status not in {"cancelled", "failed"}:
            return self.get_job(session_id, job_id)

        if job.is_live:
            await asyncio.to_thread(_remove_dir_silent, directory)
            job.resumable = False
        self._emit_job(job, status="queued", clear="error error_details speed eta completed_at")
        await self._schedule_downloads()
        return job

    async def request_post_transcode(self, session_id: str, job_id: str, preset: PresetName) -> DownloadJob | None:
        if not (job := self.get_job(session_id, job_id)):
            return None
        if job.mode != "video":
            raise ValueError("Server-side transcoding is only available for video downloads.")
        if job.status not in DONE_JOB_STATUSES:
            raise ValueError("Only completed video downloads can be transcoded.")
        if job.active_transfers > 0:
            raise ValueError("Cannot transcode while the file is currently being downloaded or clipped.")
        source_path = await asyncio.to_thread(self._resolve_job_file, job, prefer_original=True)
        if not source_path:
            raise ValueError("Media file is no longer available on disk.")
        # Re-verify state after thread hop
        if job.status not in DONE_JOB_STATUSES or job.active_transfers > 0:
            raise ValueError("Cannot transcode while the file is busy or no longer ready.")

        job.original_filename = job.original_filename or source_path.name
        if not job.original_size:
            job.original_size = (await asyncio.to_thread(source_path.stat)).st_size
        job.pre_transcode_status, job.transcode_preset, job.transcode_requested_post = job.status, preset, True
        await self._enqueue_transcode(job)
        return job

    async def create_clip_from_job(
        self, session_id: str, source_job_id: str, req: ClipJobRequest
    ) -> DownloadJob | None:
        if not (source := self.get_job(session_id, source_job_id)):
            return None
        if source.status not in DONE_JOB_STATUSES:
            raise ValueError("Only completed downloads can be clipped.")

        eff_start, end_sec = _parse_clip_bounds(req.clip_start, req.clip_end, require_any=True)
        assert eff_start is not None
        is_src_clip = source.clip_start is not None or source.clip_end is not None
        is_from_live = bool(source.is_live or source.from_live)
        full_dur = source.source_duration or (None if is_src_clip else source.duration)
        start_lbl = format_timestamp(eff_start)
        end_lbl = format_timestamp(end_sec) if end_sec is not None else "end"
        if full_dur is not None and eff_start >= full_dur:
            raise ValueError(f"Clip start ({start_lbl}) exceeds video duration ({format_timestamp(full_dur)}).")

        base_title, prefer_orig = strip_clip_tag(source.title or source.url), req.source_variant == "original"
        is_exact_video = bool(req.exact_cut) and source.mode == "video"
        common = dict(
            id=str(uuid.uuid4()),
            session_id=session_id,
            url=source.url,
            site_key=source.site_key,
            mode=source.mode,
            resolution=source.resolution,
            audio_format=source.audio_format,
            clip_start=eff_start,
            clip_end=end_sec,
            exact_cut=bool(req.exact_cut),
            thumbnail=source.thumbnail,
            thumbnail_proxy=source.thumbnail_proxy,
            duration=full_dur,
            source_duration=full_dur,
        )

        local_src, local_start, local_end, use_label = source, eff_start, end_sec, False
        if is_src_clip:
            src_start, src_end = source.clip_start or 0.0, source.clip_end
            exceeds = eff_start < (src_start - 1e-3) or (
                src_end is not None and (end_sec is None or end_sec > (src_end + 1e-3))
            )
            if not exceeds:
                local_start = max(0.0, eff_start - src_start)
                local_end = (end_sec - src_start) if end_sec is not None else None
                use_label = True
            elif is_from_live:
                parent = self.get_job(session_id, source.parent_job_id) if source.parent_job_id else None
                parent_path = (
                    await asyncio.to_thread(self._resolve_job_file, parent, prefer_original=prefer_orig)
                    if parent and parent.status in DONE_JOB_STATUSES
                    else None
                )
                if not parent or not parent_path:
                    raise ValueError(
                        "Cannot expand a clip from a livestream recording after the full recording has been dismissed."
                    )
                local_src = parent
            else:
                await validate_url_target_async(source.url, allow_private=self._config.allow_private_urls)
                # Atomic capacity check + synchronous insertion after all awaits
                self._check_job_capacity(session_id, 1)
                keep_preset = source.mode == "video" and not prefer_orig and source.transcoded_preset in PRESETS
                preset = source.transcoded_preset if keep_preset else "none"
                job = DownloadJob(
                    **common,
                    video_container=source.video_container,
                    transcode_preset=preset,  # type: ignore[arg-type]
                    status="queued",
                    title=base_title[:300],
                )
                self._emit_job(job, register=True)
                await self._schedule_downloads()
                logger.info("Re-downloading expanded clip %s from %s (%s–%s)", job.id, source.id, start_lbl, end_lbl)
                return job

        source_path = await asyncio.to_thread(self._resolve_job_file, local_src, prefer_original=prefer_orig)
        if not source_path:
            raise ValueError("Source media file is no longer available on disk.")
        if local_src.id not in self._jobs or local_src.status not in DONE_JOB_STATUSES:
            raise ValueError("Source download is no longer available.")

        # Atomic capacity check + synchronous insertion + transfer-protection increment
        self._check_job_capacity(session_id, 1)
        clip_job = DownloadJob(
            **common,
            video_container="mp4" if is_exact_video else source.video_container,
            status="processing",
            progress=0.0,
            title=f"{base_title} [Clip {start_lbl}–{end_lbl}]"[:300],
            from_live=is_from_live,
            parent_job_id=source.parent_job_id if is_src_clip else source.id,
        )
        local_src.active_transfers += 1
        self._emit_job(clip_job, register=True)
        sem = self._cpu_encode_sem if is_exact_video else self._clip_sem

        async def _run_clip() -> None:
            clip_dir = self.job_dir(clip_job.id)

            def _aborted() -> bool:
                return clip_job.id in self._cancel_requested or clip_job.id not in self._jobs

            try:
                on_prog, on_started = self._ffmpeg_callbacks(clip_job)
                async with sem:
                    if _aborted():
                        raise asyncio.CancelledError()
                    out_path, out_dur = await run_local_clip(
                        source_path,
                        clip_dir,
                        local_start,
                        local_end,
                        exact_cut=bool(req.exact_cut),
                        mode=source.mode,
                        audio_format=source.audio_format,
                        threads=self._config.transcode_threads,
                        timeout_seconds=float(min(self._config.transcode_timeout_seconds, 1800)),
                        on_progress=on_prog,
                        on_process_started=on_started,
                        label_start=eff_start if use_label else None,
                        label_end=end_sec if use_label else None,
                    )
                if _aborted():
                    await asyncio.to_thread(out_path.unlink, True)
                    raise asyncio.CancelledError()
                size = (await asyncio.to_thread(out_path.stat)).st_size
                clip_job.filename = clip_job.original_filename = out_path.name
                clip_job.final_size = clip_job.original_size = size
                if out_dur is not None:
                    clip_job.duration = out_dur
                self._complete_ready(clip_job)
                logger.info("Local clip %s from %s: %s (%d bytes)", clip_job.id, local_src.id, out_path.name, size)
            except (asyncio.CancelledError, Exception) as exc:
                if isinstance(exc, asyncio.CancelledError) or clip_job.id in self._cancel_requested:
                    self._emit_job(clip_job, status="cancelled", resumable=False)
                else:
                    logger.exception("Local clip %s failed", clip_job.id)
                    self._emit_failed(clip_job, exc, "Clipping failed.")
            finally:
                local_src.active_transfers = max(0, local_src.active_transfers - 1)
                await self._cleanup_task_state(clip_job.id, self._active_clips, clip_dir)

        self._spawn(self._active_clips, clip_job.id, _run_clip(), "clip")
        return clip_job

    async def _wait_for_active_task(self, job_id: str, timeout: float = 8.5) -> bool:
        """Wait for an active task to finish; escalates to SIGKILL if needed. Returns True if finished."""
        task = next((m[job_id] for m in self._task_registries if m.get(job_id)), None)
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
                with suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            return task.done()
        except Exception:
            return task.done()

    async def _remove_job_record(self, session_id: str, job_id: str, *, prune: bool = True) -> None:
        self._jobs.pop(job_id, None)
        # Only remove directory immediately when no task still holds it; otherwise task's finally cleans it safely
        if not self._has_active_task(job_id):
            await asyncio.to_thread(_remove_dir_silent, self.job_dir(job_id))
        self._emit(session_id, "job_removed", {"id": job_id})
        if prune:
            self._prune_empty_playlists(session_id)

    async def dismiss_job(self, session_id: str, job_id: str) -> bool:
        if not (job := self.get_job(session_id, job_id)):
            return False
        if job.status in ACTIVE_JOB_STATUSES:
            await self.cancel_job(session_id, job_id)
            await self._wait_for_active_task(job_id)
        if job.active_transfers > 0:
            raise ValueError("Cannot dismiss while file transfer is in progress.")
        await self._remove_job_record(session_id, job_id)
        return True

    async def mark_downloaded(self, job: DownloadJob) -> None:
        if job.id in self._jobs and job.status in DONE_JOB_STATUSES:
            self._emit_job(job, status="downloaded", completed_at=time.time())
            logger.info("Marked download %s as downloaded (retained until dismiss or TTL expiry)", job.id)

    async def cleanup_ephemeral_for_session(self, session_id: str, *, include_failed: bool = False) -> int:
        """Remove finished ephemeral items (cancelled, downloaded, and optionally failed) for a session."""
        target_statuses = {"cancelled", "downloaded", "failed"} if include_failed else {"cancelled", "downloaded"}
        stale = [
            j for j in self._session_jobs(session_id)
            if j.status in target_statuses and j.active_transfers == 0
        ]
        for job in stale:
            await self._remove_job_record(session_id, job.id, prune=False)
        self._prune_empty_playlists(session_id)
        return len(stale)

    async def cancel_playlist_group(self, session_id: str, group_id: str) -> int:
        if not self.get_playlist_group(session_id, group_id):
            return 0
        jobs = [j for j in self._session_jobs(session_id, group_id) if j.status in ACTIVE_JOB_STATUSES]
        for job in jobs:
            await self.cancel_job(session_id, job.id)
        return len(jobs)

    async def dismiss_playlist_group(self, session_id: str, group_id: str) -> int:
        if not self.get_playlist_group(session_id, group_id):
            return 0
        count = 0
        for job in self._session_jobs(session_id, group_id):
            if job.active_transfers == 0:
                with suppress(ValueError):
                    count += bool(await self.dismiss_job(session_id, job.id))
        self._prune_empty_playlists(session_id)
        return count

    async def expire_job(self, job: DownloadJob) -> None:
        if job.active_transfers > 0:
            return
        if self._has_active_task(job.id):
            await self.cancel_job(job.session_id, job.id)
            await self._wait_for_active_task(job.id)
        await self._remove_job_record(job.session_id, job.id)

    def _prune_empty_playlists(self, session_id: str) -> None:
        active = {j.playlist_group_id for j in self._session_jobs(session_id) if j.playlist_group_id}
        for gid, grp in list(self._playlist_groups.items()):
            if grp.session_id == session_id and gid not in active:
                self._playlist_groups.pop(gid, None)
                self._emit(session_id, "playlist_removed", {"id": gid})

    async def shutdown(self) -> None:
        self.close_sse_streams()
        if procs := list(self._active_procs.values()):
            await asyncio.gather(
                *(terminate_process_group(p, signal.SIGTERM, 2.0) for p in procs),
                return_exceptions=True,
            )
        tasks = [
            t
            for t in (
                *(t for m in (*self._task_registries, self._live_timers) for t in m.values()),
                *self._background_tasks,
            )
            if t and not t.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.5)
