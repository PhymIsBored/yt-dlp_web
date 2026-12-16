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
from asyncio import to_thread
from collections import Counter, deque
from contextlib import suppress
from pathlib import Path

from app.config import (
    AppConfig,
    cancel_tasks,
    check,
    format_timestamp,
    iter_lines,
    normalize_site_key,
    parse_http_url,
    parse_positive_float,
    parse_timestamp_seconds,
    require,
    run_subprocess,
    sanitize_error_text,
    sanitize_thumbnail,
    sweep_dir,
    terminate_process_group,
    validate_url_target_async,
    write_private_file,
)
from app.models import (
    ACTIVE_JOB_STATUSES,
    DONE_JOB_STATUSES,
    ClipJobRequest,
    CreateDownloadRequest,
    DownloadJob,
    PlaylistGroup,
)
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
from app.ytdlp_manager import IMPERSONATE_FALLBACK_TARGET, should_retry_with_impersonate

logger = logging.getLogger(__name__)
MAX_PLAYLIST_ENTRIES = 250
MAX_JOBS_PER_SESSION = 500
MAX_TOTAL_JOBS = 2000
MAX_SSE_PER_SESSION = 16
MAX_SSE_GLOBAL = 256
PART_FRAG_RE = re.compile(r"\.part-Frag\d+", re.I)
MULTILINE_RE = re.compile(r"^(\d+):\s*(?=YTDLP_(?:PROG\t|POST\t|META ))")
INTERNAL_TMP = (".transcoding-", ".finalizing.", ".clipping", ".cookies-", ".info-")
_CONTAINERS, _HMS = {"mp4", "mkv", "webm"}, r"(\d+):(\d+):(\d+(?:\.\d+)?)"
_FF_DUR_RE = re.compile(rf"\bDuration:\s*{_HMS}")
_SZ = {"B": 1, "kB": 10**3, "KiB": 1024, "MB": 10**6, "MiB": 1024**2, "GB": 10**9, "GiB": 1024**3}
_PHASES = (
    (("solving js", "n challenge"), "Solving JS challenge (Deno)…"),
    (("downloading webpage", "extracting url"), "Fetching page info…"),
    (
        ("downloading player", "downloading android", "downloading tv", "downloading m3u8", "downloading mpd"),
        "Loading stream manifest…",
    ),
)
_BASE_ARGS = (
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
    "download:YTDLP_PROG\t"
    + "\t".join(
        f"%(progress.{f})s"
        for f in (
            "status",
            "downloaded_bytes",
            "total_bytes",
            "total_bytes_estimate",
            "speed",
            "eta",
            "fragment_index",
            "fragment_count",
            "elapsed",
        )
    ),
    "--progress-template",
    "postprocess:YTDLP_POST\t%(progress.status)s\t%(progress.postprocessor)s",
)


def _hms(m) -> float:
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


_FF_FIELDS = (
    ("time_seconds", re.compile(rf"\btime={_HMS}"), _hms),
    (
        "size_bytes",
        re.compile(r"\bL?size=\s*(\d+(?:\.\d+)?)\s*(KiB|kB|MiB|MB|GiB|GB|B)\b"),
        lambda m: int(float(m[1]) * _SZ[m[2]]),
    ),
    ("speed_x", re.compile(r"\bspeed=\s*(\d+(?:\.\d+)?)x"), lambda m: float(m[1])),
    ("bitrate_bps", re.compile(r"\bbitrate=\s*(\d+(?:\.\d+)?)\s*kbits/s"), lambda m: float(m[1]) * 125.0),
)


def parse_ffmpeg_progress_line(line: str) -> dict | None:
    if "time=" not in line and "size=" not in line:
        return None
    res = {k: fn(m) for k, rx, fn in _FF_FIELDS if (m := rx.search(line))}
    return res if "time_seconds" in res or "size_bytes" in res else None


def _sf(v: str | None) -> float | None:
    if v and v not in {"NA", "None", "null"}:
        with suppress(ValueError):
            return n if math.isfinite(n := float(v)) else None
    return None


def _pct(num: float, den: float, cap: float = 100.0) -> float:
    return min(cap, round(num * 100.0 / den, 1))


def _clip_dur(j: DownloadJob) -> float | None:
    if j.clip_start is None and j.clip_end is None:
        return None
    s, e = max(0.0, j.clip_start or 0.0), j.clip_end if j.clip_end is not None else j.duration
    return (e - s) if e is not None and e > s else None


def _clip_bounds(rs, re_, *, req: bool = False):
    s, e = parse_timestamp_seconds(rs), parse_timestamp_seconds(re_)
    check(not req or s is not None or e is not None, "Please specify a clip start and/or end time.")
    eff = (s or 0.0) if req else s
    check(eff is None or e is None or e > eff, "Clip end time must be greater than start time.")
    return eff, e


def _job_files(d: Path) -> list[tuple[int, Path]]:
    out = []
    if d.is_dir():
        for p in d.iterdir():
            if p.is_file() and not p.name.startswith(INTERNAL_TMP):
                with suppress(OSError):
                    if (sz := p.stat().st_size) > 0:
                        out.append((sz, p))
    return out


def _largest(d: Path, ignored: tuple[str, ...], skip_frags: bool = True) -> Path | None:
    cands = [
        (sz, p)
        for sz, p in _job_files(d)
        if not p.name.lower().endswith(ignored) and not (skip_frags and PART_FRAG_RE.search(p.name))
    ]
    return max(cands, key=lambda x: x[0])[1] if cands else None


def find_payload(d: Path) -> Path | None:
    return _largest(d, (".part", ".ytdl", ".tmp", ".temp", ".aria2"))


def has_resumable_parts(d: Path) -> bool:
    return any(p.name.lower().endswith((".part", ".ytdl")) or PART_FRAG_RE.search(p.name) for _, p in _job_files(d))


def _cancel_reg(reg: dict[str, asyncio.Task], jid: str, pop: bool = False) -> bool:
    if not (t := reg.pop(jid, None) if pop else reg.get(jid)) or t.done():
        return False
    t.cancel()
    return True


def _upd_ytdlp(
    j: DownloadJob, parts: list[str], si: int, stats: dict, now: float, t0: float, last: float
) -> float | None:
    done = parts[1] == "finished"
    dl_f, tot_f, est_f, spd, eta, fi_f, fc_f, el = (_sf(v) for v in parts[2:10])
    dl = int(dl_f or 0)
    fi = int(fi_f or 0)
    fc = int(fc_f or 0)
    tot = int(t) if (t := tot_f or est_f) is not None else None
    if si > 0:
        stats[si] = (done, dl, tot or (dl if done else 0), 0.0 if done else (spd or 0.0), 0.0 if done else eta, fi, fc)
    if not done and now - last < 0.25:
        return None
    if si > 0 and len(stats) > 1:
        fins, dls, tots, spds, etas, fis, fcs = zip(*stats.values())
        done = all(fins)
        dl = sum(dls)
        tot = sum(tots) or None
        spd = sum(spds) or None
        eta = max((e for e in etas if e is not None), default=None)
        fi = sum(fis)
        fc = sum(fcs)
    j.downloaded_bytes = dl
    j.speed = spd
    j.status_detail = None
    if j.is_live:
        j.total_bytes = tot
        j.eta = eta
        j.status = "recording"
        j.progress = None
        j.elapsed_recording = el if el is not None else now - t0
        return now
    j.status = "downloading"
    if done:
        j.total_bytes = tot
        j.progress = 100.0
        j.speed = None
        j.eta = None
        return now
    cd = _clip_dur(j)
    ratio = cd / j.duration if cd and (j.duration or 0) > cd else None
    ht = bool(tot and tot > 0)
    hf = fc > 0 and fi > 0
    if ratio is None:
        j.total_bytes, j.eta, j.progress = tot, eta, _pct(dl, tot) if ht and tot else (_pct(fi, fc) if hf else None)
        return now
    j.full_video_bytes = tot if ht else j.full_video_bytes
    est = max(dl, int(tot * ratio)) if ht and tot else None
    if hf:
        j.progress = _pct(fi, fc, 99.9)
        if (nt := max(dl, int(dl * fc / fi)) if dl > 0 else est) is not None:
            j.total_bytes = nt
    else:
        j.total_bytes, j.progress = (est, _pct(dl, est, 99.9)) if est is not None else (None, None)
    j.eta = max(0.0, (j.total_bytes - dl) / spd) if j.total_bytes and spd and spd > 0 else None
    return now


def _upd_ff(j: DownloadJob, ff: dict, now: float, t0: float, lt: float, lb: int) -> int:
    sb = ff.get("size_bytes")
    ts = ff.get("time_seconds")
    sx = ff.get("speed_x")
    if sb is not None and sb >= 0:
        if sb > lb:
            j.speed, lb = (sb - lb) / max(0.05, now - lt), sb
        j.downloaded_bytes = sb
    elif "bitrate_bps" in ff and sx is not None:
        j.speed = ff["bitrate_bps"] * sx
    j.status_detail = None
    if j.is_live:
        j.status = "recording"
        j.progress = None
        j.elapsed_recording = ts if ts is not None else now - t0
        return lb
    j.status, cd = "downloading", _clip_dur(j)
    if ts is not None and (td := cd or j.duration) and td > 0:
        j.progress = pct = _pct(ts, td, 99.9)
        if sb and pct > 2.0:
            j.total_bytes = est = int(sb * 100.0 / pct)
            if cd and (j.duration or 0) > cd and not j.full_video_bytes:
                j.full_video_bytes = int(est * j.duration / cd)
        if sx and sx > 0:
            j.eta = max(0.0, (td - ts) / sx)
    return lb


class QueueManager:
    def __init__(
        self, config: AppConfig, ytdlp, cookies, probe_cache=None, egress_proxy=None, thumbnail_signer=None
    ) -> None:
        self._config = config
        self._ytdlp = ytdlp
        self._cookies = cookies
        self._probe_cache = probe_cache
        self._proxy = egress_proxy
        self._signer = thumbnail_signer
        self._jobs = {}
        self._playlist_groups = {}
        self._subs = {}
        self._procs = {}
        self._timers = {}
        self._active_downloads = {}
        self._active_clips = {}
        self._active_transcodes = {}
        self._regs = (self._active_downloads, self._active_clips, self._active_transcodes)
        self._bg, self._active_tmp_names, self._cancel_req, self._stop_req = set(), set(), set(), set()
        self._rr = deque()
        self._xcq = deque()
        self._slock = asyncio.Lock()
        self.shutting_down = False
        self._clip_sem = asyncio.Semaphore(max(2, config.max_concurrent_downloads))
        self._cpu_sem = asyncio.Semaphore(config.max_concurrent_transcodes)

    def _spawn_bg(self, coro, name: str | None = None) -> None:
        t = asyncio.create_task(coro, name=name)
        self._bg.add(t)
        t.add_done_callback(
            lambda x: (
                self._bg.discard(x),
                not x.cancelled() and x.exception() and logger.error("Task %s failed: %s", x.get_name(), x.exception()),
            )
        )

    def _emit(self, sid: str | None, event: str | None, data: dict | None = None) -> None:
        item = None if event is None else {"event": event, "data": data}
        for subs in list((self._subs.get(sid, ()),) if sid is not None else self._subs.values()):
            for q in list(subs):
                while True:
                    try:
                        q.put_nowait(item)
                        break
                    except asyncio.QueueFull:
                        with suppress(asyncio.QueueEmpty):
                            q.get_nowait()

    def close_sse_streams(self) -> None:
        self.shutting_down = True
        self._emit(None, None)

    def job_dir(self, jid: str) -> Path:
        return self._config.downloads_dir / jid

    def _sjobs(self, sid: str, gid: str | None = None) -> list[DownloadJob]:
        return [j for j in self._jobs.values() if j.session_id == sid and (gid is None or j.playlist_group_id == gid)]

    def _resolve(self, j: DownloadJob, orig: bool = False) -> Path | None:
        return next(
            (
                p
                for n in ((j.original_filename, j.filename) if orig else (j.filename,))
                if n and (p := self.job_dir(j.id) / n).is_file()
            ),
            None,
        )

    def _san(self, text: str) -> str:
        return sanitize_error_text(text, extra_redactions=(self._proxy.token,) if self._proxy else ())

    def _cap(self, sid: str, n: int = 1) -> None:
        check(
            len(self._sjobs(sid)) + n <= MAX_JOBS_PER_SESSION,
            f"Queue limit reached ({MAX_JOBS_PER_SESSION} items per browser). Please dismiss finished items first.",
        )
        check(len(self._jobs) + n <= MAX_TOTAL_JOBS, "Server queue capacity reached. Please try again later.")

    def _thumb(self, sid: str, raw: str | None) -> tuple[str | None, str | None]:
        if not (c := sanitize_thumbnail(raw)):
            return None, None
        if not self._signer:
            return c, None
        return (c, s) if (s := self._signer.sign_if_observed(sid, c)) else (None, None)

    def subscribe(self, sid: str) -> asyncio.Queue:
        check(sum(len(s) for s in self._subs.values()) < MAX_SSE_GLOBAL, "Server event stream capacity reached.")
        check(len(self._subs.get(sid, ())) < MAX_SSE_PER_SESSION, "Too many open browser connections for this session.")
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subs.setdefault(sid, set()).add(q)
        return q

    def unsubscribe(self, sid: str, q: asyncio.Queue) -> None:
        if (subs := self._subs.get(sid)) is not None:
            subs.discard(q)
            if not subs:
                self._subs.pop(sid, None)

    def _emit_job(self, j: DownloadJob, *, register: bool = False, clear: str = "", **up) -> None:
        for f in clear.split():
            setattr(j, f, None)
        for k, v in up.items():
            setattr(j, k, v)
        if register:
            self._jobs[j.id] = j
        if j.id in self._jobs:
            j.updated_at = time.time()
            self._emit(j.session_id, "job_updated", j.to_dict())

    def _fail(self, j: DownloadJob, exc: Exception, fb: str, **extra) -> None:
        raw = self._san(str(exc).strip())
        self._emit_job(
            j,
            status="failed",
            clear="speed eta",
            error=next((ln for ln in raw.splitlines() if ln.strip()), fb)[:240],
            error_details=raw[:4000] or None,
            **extra,
        )

    def _ready(self, j: DownloadJob) -> None:
        self._emit_job(
            j, status="ready", progress=100.0, completed_at=time.time(), clear="status_detail speed eta transcode_speed"
        )

    def _spawn(self, reg: dict, jid: str, coro, pfx: str) -> None:
        reg[jid] = asyncio.create_task(coro, name=f"{pfx}-{jid[:8]}")

    def get_job(self, sid: str, jid: str) -> DownloadJob | None:
        return j if (j := self._jobs.get(jid)) and j.session_id == sid else None

    def get_playlist_group(self, sid: str, gid: str) -> PlaylistGroup | None:
        return g if (g := self._playlist_groups.get(gid)) and g.session_id == sid else None

    def get_playlist_downloadable_jobs(self, sid: str, gid: str) -> list[DownloadJob]:
        return sorted(
            (j for j in self._sjobs(sid, gid) if j.status in DONE_JOB_STATUSES and j.filename),
            key=lambda j: (j.playlist_index or 0, j.created_at),
        )

    def get_session_snapshot(self, sid: str) -> dict:
        def key(d: dict) -> float:
            return d["created_at"]

        return {
            "jobs": sorted((j.to_dict() for j in self._sjobs(sid)), key=key, reverse=True),
            "playlists": sorted(
                (g.to_dict() for g in self._playlist_groups.values() if g.session_id == sid), key=key, reverse=True
            ),
        }

    async def enqueue(self, sid: str, req: CreateDownloadRequest) -> dict:
        url, res = req.url.strip(), req.resolution.strip().lower()
        await validate_url_target_async(url, allow_private=self._config.allow_private_urls)
        check(res == "best" or (res.isdigit() and 144 <= int(res) <= 8640), "Invalid resolution value.")
        cs, ce = _clip_bounds(req.clip_start, req.clip_end)
        common = dict(
            session_id=sid,
            mode=req.mode,
            resolution=res,
            video_container=req.video_container,
            audio_format=req.audio_format,
            transcode_preset=req.transcode_preset if req.mode == "video" else "none",
        )
        jobs, group = [], None
        if req.download_playlist:
            entries = require(req.playlist_entries, "No valid videos selected in playlist.")
            check(
                len(entries) <= MAX_PLAYLIST_ENTRIES,
                f"Playlists are limited to {MAX_PLAYLIST_ENTRIES} videos per request.",
            )
            valid = require(
                [(e, info) for e in entries if (info := parse_http_url(e.url))], "No valid videos selected in playlist."
            )
            if not self._config.allow_private_urls:
                seen = set()
                for e, (_, h, p, _) in valid:
                    if (k := (h.lower(), p)) not in seen:
                        await validate_url_target_async(e.url.strip(), allow_private=False)
                        seen.add(k)
            self._cap(sid, len(valid))
            gid, pt = str(uuid.uuid4()), (req.playlist_title or "Playlist").strip()[:200]
            self._playlist_groups[gid] = group = PlaylistGroup(gid, sid, pt, url)
            for idx, (e, _) in enumerate(valid, 1):
                eu = e.url.strip()
                dur = parse_positive_float(e.duration)
                (th, thp) = self._thumb(sid, e.thumbnail)
                j = DownloadJob(
                    id=str(uuid.uuid4()),
                    url=eu,
                    site_key=normalize_site_key(eu),
                    playlist_group_id=gid,
                    playlist_title=pt,
                    playlist_index=idx if e.index is None else e.index,
                    title=(e.title or eu).strip()[:300] or eu[:300],
                    thumbnail=th,
                    thumbnail_proxy=thp,
                    duration=dur,
                    source_duration=dur,
                    **common,
                )
                self._jobs[j.id] = j
                jobs.append(j)
            self._emit(sid, "playlist_added", group.to_dict())
            for j in jobs:
                self._emit_job(j)
        else:
            self._cap(sid, 1)
            dur = parse_positive_float(req.duration)
            (th, thp) = self._thumb(sid, req.thumbnail)
            live = bool(req.is_live)
            md = (
                min(req.max_duration_seconds, self._config.max_live_duration_seconds)
                if live and req.max_duration_seconds
                else None
            )
            j = DownloadJob(
                id=str(uuid.uuid4()),
                url=url,
                site_key=normalize_site_key(url),
                clip_start=None if live else cs,
                clip_end=None if live else ce,
                exact_cut=False if live else bool(req.exact_cut),
                is_live=live,
                live_from_start=live and bool(req.live_from_start),
                max_duration_seconds=md,
                title=req.title.strip()[:300] if req.title else None,
                thumbnail=th,
                thumbnail_proxy=thp,
                duration=dur,
                source_duration=dur,
                **common,
            )
            self._emit_job(j, register=True)
            jobs.append(j)
        await self._schedule_downloads()
        return {"jobs": [j.to_dict() for j in jobs], "playlist": group.to_dict() if group else None}

    def _pick_next_queued_job(self) -> DownloadJob | None:
        if len(self._active_downloads) >= self._config.max_concurrent_downloads:
            return None
        active = [j for jid in self._active_downloads if (j := self._jobs.get(jid))]
        ps, elig = Counter(j.site_key for j in active), {}
        for j in self._jobs.values():
            if (
                j.status == "queued"
                and j.id not in self._active_downloads
                and ps[j.site_key] < self._config.max_concurrent_per_site
            ):
                elig.setdefault(j.site_key, []).append(j)
        if not elig:
            return None
        self._rr = deque([s for s in self._rr if s in elig] + [s for s in sorted(elig) if s not in self._rr])
        site = self._rr[0]
        self._rr.rotate(-1)
        cands = sorted(elig[site], key=lambda j: j.created_at)
        busy = {j.session_id for j in active if j.site_key == site}
        return next((j for j in cands if j.session_id not in busy), cands[0])

    async def _schedule_downloads(self) -> None:
        if self.shutting_down:
            return
        async with self._slock:
            while not self.shutting_down and (j := self._pick_next_queued_job()):
                self._emit_job(j, status="starting", progress=0.0, clear="error error_details speed eta")
                self._spawn(self._active_downloads, j.id, self._run_download_job(j), "dl")

    async def _schedule_transcodes(self) -> None:
        if self.shutting_down:
            return
        async with self._slock:
            while (
                not self.shutting_down
                and self._xcq
                and len(self._active_transcodes) < self._config.max_concurrent_transcodes
            ):
                if (
                    (j := self._jobs.get(jid := self._xcq.popleft()))
                    and j.status == "transcoding"
                    and jid not in self._active_transcodes
                ):
                    self._spawn(self._active_transcodes, jid, self._run_transcode_job(j), "xc")

    async def _enqueue_xc(self, j: DownloadJob) -> None:
        self._emit_job(j, status="transcoding", progress=0.0, clear="speed transcode_speed eta error error_details")
        self._xcq.append(j.id)
        await self._schedule_transcodes()

    def _ff_cbs(self, j: DownloadJob):
        async def _p(pct, spd, eta):
            self._emit_job(j, progress=pct, transcode_speed=spd, eta=eta)

        return _p, lambda proc: self._procs.__setitem__(j.id, proc)

    def _sig_proc(self, jid: str, grace: float, pfx: str = "kill") -> bool:
        if not (proc := self._procs.get(jid)) or proc.returncode is not None:
            return False
        self._spawn_bg(terminate_process_group(proc, signal.SIGINT, grace), f"{pfx}-{jid[:8]}")
        return True

    async def _cleanup_task(self, jid: str, reg: dict, d: Path) -> None:
        self._procs.pop(jid, None)
        reg.pop(jid, None)
        self._cancel_req.discard(jid)
        if jid not in self._jobs:
            await to_thread(shutil.rmtree, d, True)

    def build_ytdlp_command(
        self,
        j: DownloadJob,
        d: Path,
        cpath: Path | None,
        info_json_path: Path | None = None,
        impersonate: str | None = None,
        *,
        command_prefix: list[str] | None = None,
        proxy_url: str | None = None,
    ) -> list[str]:
        cmd = [
            *(command_prefix if command_prefix is not None else self._ytdlp.command_prefix()),
            *_BASE_ARGS,
            "-o",
            f"{str(d).replace('%', '%%')}{os.sep}%(title).150B [%(id)s].%(ext)s",
        ]
        if not j.is_live and self._config.max_download_filesize_mb > 0:
            cmd += ["--max-filesize", f"{self._config.max_download_filesize_mb}M"]
        for fl, val in (
            ("--proxy", proxy_url),
            ("--impersonate", impersonate),
            ("--cookies", str(cpath) if cpath else None),
        ):
            if val:
                cmd += [fl, val]
        if j.mode == "audio":
            cmd += [
                "-f",
                "bestaudio/best",
                "-x",
                "--audio-format",
                j.audio_format,
                "--audio-quality",
                "0",
                "--embed-metadata",
            ]
        else:
            fmt = (
                "bestvideo*+bestaudio/best"
                if j.resolution == "best"
                else f"bestvideo*[height<={int(j.resolution)}]+bestaudio/best[height<={int(j.resolution)}]/best"
            )
            cmd += [
                "-f",
                fmt,
                *(("--merge-output-format", j.video_container) if j.video_container in _CONTAINERS else ()),
            ]
        if not j.is_live and (j.clip_start is not None or j.clip_end is not None):
            cmd += [
                "--download-sections",
                f"*{format_timestamp(j.clip_start or 0.0)}"
                f"-{format_timestamp(j.clip_end) if j.clip_end is not None else 'inf'}",
                *(("--force-keyframes-at-cuts",) if j.exact_cut else ()),
            ]
        if j.is_live:
            cmd += ["--hls-use-mpegts", *(("--live-from-start",) if j.live_from_start else ())]
        return [*cmd, *(("--load-info-json", str(info_json_path)) if info_json_path else ("--", j.url))]

    def _start_live_timer(self, j: DownloadJob) -> None:
        if j.id in self._timers:
            return
        lim = min(
            j.max_duration_seconds or self._config.max_live_duration_seconds, self._config.max_live_duration_seconds
        )

        async def _t():
            with suppress(asyncio.CancelledError):
                await asyncio.sleep(lim)
                if j.id in self._active_downloads and j.id not in self._cancel_req:
                    await self.stop_and_save_job(j.session_id, j.id)

        self._spawn(self._timers, j.id, _t(), "live-cap")

    async def _finalize_live_raw_file(self, j: DownloadJob, raw: Path, d: Path) -> Path:
        stem = raw.name
        for suf in (".part", ".ts", ".mp4", ".mkv", ".webm"):
            if stem.lower().endswith(suf):
                stem = stem[: -len(suf)]
        stem = stem.strip() or f"livestream-{j.id[:8]}"
        e0 = j.video_container if j.video_container in _CONTAINERS else "mp4"
        prim = (
            (j.audio_format, ["-vn", *AUDIO_CODEC_ARGS[j.audio_format]])
            if j.mode == "audio"
            else (e0, ["-c", "copy", *(("-movflags", "+faststart") if e0 == "mp4" else ())])
        )
        last_err = ""
        for ext, extra in (prim, ("mkv", ["-c", "copy"])):
            out_p, tmp_p = d / f"{stem}.{ext}", d / f".finalizing.{ext}"
            await to_thread(tmp_p.unlink, True)
            try:
                try:
                    rc, _, err = await run_subprocess(
                        [*FFMPEG_QUIET, "-i", str(raw), *extra, str(tmp_p)],
                        600.0,
                        max_stdout=65536,
                        max_stderr=256 * 1024,
                        on_proc=lambda p: self._procs.__setitem__(j.id, p),
                        kill_sig=signal.SIGTERM,
                        grace=2.0,
                    )
                except TimeoutError:
                    rc, err = 124, "Livestream finalization timed out."
                if j.id in self._cancel_req:
                    raise asyncio.CancelledError()
                if rc == 0 and await to_thread(lambda p=tmp_p: p.is_file() and p.stat().st_size > 0):
                    await to_thread(os.replace, tmp_p, out_p)
                    if out_p != raw:
                        await to_thread(raw.unlink, True)
                    return out_p
                last_err = last_err or err
            finally:
                await to_thread(tmp_p.unlink, True)
        if raw.name.endswith(".part"):
            fb = d / raw.name[:-5]
            await to_thread(os.replace, raw, fb)
            return fb
        logger.warning("Live remux fallback used for %s (%s)", j.id, last_err.strip())
        return raw

    async def _exec_ytdlp(self, j: DownloadJob, cmd: list[str], errs: deque[str], proxy) -> int:
        base_env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=proxy.subprocess_env(base_env) if proxy else base_env,
            start_new_session=True,
        )
        self._procs[j.id] = proc
        if j.is_live:
            self._start_live_timer(j)
            self._emit_job(j, status="recording", elapsed_recording=0.0)
        last_emit = 0.0
        lb = 0
        stats = {}
        t0 = time.monotonic()
        lt = t0

        def _handle(raw: str, is_err: bool) -> None:
            nonlocal last_emit, lb, lt
            m = MULTILINE_RE.match(raw)
            si, ln = (int(m[1]), raw[m.end() :]) if m else (0, raw)
            if not is_err and ln.startswith("YTDLP_META "):
                with suppress(json.JSONDecodeError):
                    if isinstance(meta := json.loads(ln[11:]), dict):
                        if isinstance(t := meta.get("title"), str) and (cl := t.strip()) and cl != "NA":
                            j.title = cl[:300]
                        if th := sanitize_thumbnail(meta.get("thumbnail")):
                            j.thumbnail = th
                            if self._signer:
                                j.thumbnail_proxy = self._signer.register_and_sign(j.session_id, th)
                        if (dur := parse_positive_float(meta.get("duration"))) is not None:
                            j.duration, j.source_duration = dur, j.source_duration or dur
                        if meta.get("is_live") and not j.is_live:
                            j.is_live, j.status = True, "recording"
                            self._start_live_timer(j)
                        elif j.status == "starting":
                            j.status_detail = "Connecting to media stream…"
                        self._emit_job(j)
            elif ln.startswith("YTDLP_POST\t"):
                self._emit_job(
                    j,
                    status="processing",
                    status_detail="Merging / finalizing media…",
                    progress=100.0,
                    clear="speed eta",
                )
            elif ln.startswith("YTDLP_PROG\t") and len(p := ln.split("\t")) >= 10:
                if (em := _upd_ytdlp(j, p, si, stats, time.monotonic(), t0, last_emit)) is not None:
                    last_emit = em
                    self._emit_job(j)
            elif is_err:
                if not j.duration and (dm := _FF_DUR_RE.search(ln)) and (dur := _hms(dm)) > 0:
                    j.duration, j.source_duration = dur, j.source_duration or dur
                if (ff := parse_ffmpeg_progress_line(ln)) is None:
                    errs.append(ln)
                elif (now := time.monotonic()) - last_emit >= 0.25:
                    lb = _upd_ff(j, ff, now, t0, lt, lb)
                    last_emit = lt = now
                    self._emit_job(j)
            elif j.status == "starting":
                low = ln.lower()
                det = next(
                    (msg for ks, msg in _PHASES if any(k in low for k in ks)),
                    "Starting stream transfer…" if ln.startswith("[info]") and "downloading" in low else None,
                )
                if det and det != j.status_detail:
                    self._emit_job(j, status_detail=det)

        async def _pump(st, is_err):
            async for ln in iter_lines(st):
                _handle(ln, is_err)

        await asyncio.gather(_pump(proc.stdout, False), _pump(proc.stderr, True))
        return await proc.wait()

    async def _run_download_job(self, j: DownloadJob) -> None:
        d = self.job_dir(j.id)
        tmps = []
        ipath = None
        errs = deque(maxlen=40)
        await to_thread(d.mkdir, parents=True, exist_ok=True)
        proxy = None if self._config.allow_private_urls else self._proxy
        purl = proxy.proxy_url if proxy else None
        try:
            await validate_url_target_async(j.url, allow_private=self._config.allow_private_urls)
            if (mm := self._config.min_free_disk_mb) > 0:
                free = None
                with suppress(OSError):
                    free = (await to_thread(shutil.disk_usage, self._config.downloads_dir)).free
                check(
                    free is None or free >= mm * 1024 * 1024,
                    f"Insufficient free disk space in downloads directory (less than {mm} MB remaining).",
                    RuntimeError,
                )
            if cpath := await to_thread(self._cookies.build_job_cookie_file, j.session_id, j.url, self._config.tmp_dir):
                tmps.append(cpath)
            if (
                not j.is_live
                and self._probe_cache
                and (raw := self._probe_cache.get_raw_json(j.session_id, j.url)) is not None
            ):
                ipath = self._config.tmp_dir / f".info-{j.id}.json"
                await to_thread(write_private_file, ipath, raw)
                tmps.append(ipath)
            self._active_tmp_names.update(p.name for p in tmps)
            with self._ytdlp.acquire_command_prefix() as pfx:

                def run(**kw):
                    cmd = self.build_ytdlp_command(j, d, cpath, command_prefix=pfx, proxy_url=purl, **kw)
                    return self._exec_ytdlp(j, cmd, errs, proxy)

                rc = await run(info_json_path=ipath)
                for cond, imp in (
                    (lambda: bool(ipath), None),
                    (
                        lambda: (
                            self._ytdlp.has_impersonate_support() and should_retry_with_impersonate("\n".join(errs))
                        ),
                        IMPERSONATE_FALLBACK_TARGET,
                    ),
                ):
                    if rc != 0 and j.id not in self._cancel_req and j.id not in self._stop_req and cond():
                        if self._probe_cache:
                            self._probe_cache.evict(j.session_id, j.url)
                        errs.clear()
                        rc = await run(info_json_path=None, impersonate=imp)
            _cancel_reg(self._timers, j.id, True)
            if j.id in self._cancel_req:
                raise asyncio.CancelledError()
            if j.id in self._stop_req:
                self._emit_job(j, status="processing", clear="speed eta")
                pay = await to_thread(find_payload, d)
                if (
                    not pay
                    or pay.suffix.lower() == ".ts"
                    or (j.mode == "audio" and pay.suffix.lower() != f".{j.audio_format}")
                ):
                    pay = await self._finalize_live_raw_file(
                        j,
                        require(
                            pay or await to_thread(_largest, d, (".ytdl", ".tmp", ".temp", ".json", ".txt"), False),
                            "No livestream media was recorded before stopping.",
                            RuntimeError,
                        ),
                        d,
                    )
                if j.id in self._cancel_req:
                    raise asyncio.CancelledError()
                return await self._on_download_payload_ready(j, pay)
            if rc != 0:
                det, cands = "\n".join(errs).strip(), [ln for ln in errs if ln.startswith("ERROR:")] or list(errs)
                summ = cands[-1] if cands else f"yt-dlp exited with code {rc}"
                raise RuntimeError(summ + (f"\n\n{det}" if det and det != summ else ""))
            await self._on_download_payload_ready(
                j,
                require(
                    await to_thread(find_payload, d), "Download finished without producing a media file.", RuntimeError
                ),
            )
        except asyncio.CancelledError:
            if (proc := self._procs.get(j.id)) and proc.returncode is None:
                await terminate_process_group(proc, signal.SIGINT, 2.0)
            self._emit_job(
                j,
                status="cancelled",
                clear="speed eta",
                resumable=False if j.is_live else await to_thread(has_resumable_parts, d),
            )
        except Exception as exc:
            logger.exception("Download job %s failed", j.id)
            self._fail(
                j, exc, "Download failed.", resumable=False if j.is_live else await to_thread(has_resumable_parts, d)
            )
        finally:
            _cancel_reg(self._timers, j.id, True)
            for tmp in tmps:
                self._active_tmp_names.discard(tmp.name)
                await to_thread(tmp.unlink, True)
            self._stop_req.discard(j.id)
            await self._cleanup_task(j.id, self._active_downloads, d)
            if not self.shutting_down:
                self._spawn_bg(self._schedule_downloads(), "sched-dl")

    async def _on_download_payload_ready(self, j: DownloadJob, pay: Path) -> None:
        j.filename, j.original_filename = pay.name, pay.name
        j.final_size = j.original_size = (await to_thread(pay.stat)).st_size
        j.speed = None
        j.eta = None
        j.resumable = False
        if j.clip_start is not None or j.clip_end is not None:
            j.source_duration = j.source_duration or j.duration
            j.duration = (await ffprobe_media(pay)).duration or _clip_dur(j) or j.duration
        elif (j.is_live or j.duration is None) and (dur := (await ffprobe_media(pay)).duration) is not None:
            j.duration, j.source_duration = dur, dur if j.source_duration is None or j.is_live else j.source_duration
        if j.mode == "video" and j.transcode_preset in PRESETS:
            j.transcode_requested_post = False
            await self._enqueue_xc(j)
        else:
            self._ready(j)

    async def _revert_xc(self, j: DownloadJob, err: Exception | None = None) -> None:
        hf = bool(j.filename and await to_thread((self.job_dir(j.id) / j.filename).is_file))
        j.transcode_speed = None
        j.eta = None
        clean = self._san(str(err)) if err else ""
        if j.transcode_requested_post and hf:
            j.status = j.pre_transcode_status
            j.progress = 100.0
            j.transcode_requested_post = False
            j.transcode_preset = j.transcoded_preset or "none"
            if err:
                j.error = f"Transcode failed (original preserved): {clean[:200]}"
        elif err:
            j.status = "failed"
            j.error = f"Transcode failed: {clean[:200]}"
            j.error_details = clean[:4000]
        else:
            j.status, j.resumable = "cancelled", hf
        self._emit_job(j)

    async def _run_transcode_job(self, j: DownloadJob) -> None:
        d = self.job_dir(j.id)
        try:
            src = require(
                await to_thread(self._resolve, j, True), "Video file is no longer available on disk.", RuntimeError
            )
            if not j.original_filename:
                j.original_filename, j.original_size = src.name, (await to_thread(src.stat)).st_size
            prev, preset = j.filename, ("compact" if j.transcode_preset == "compact" else "balanced")
            async with self._cpu_sem:
                out = await run_hevc_transcode(
                    src,
                    preset,
                    self._config.transcode_threads,
                    float(self._config.transcode_timeout_seconds),
                    *self._ff_cbs(j),
                )
            if prev and prev not in {j.original_filename, out.name}:
                await to_thread((d / prev).unlink, True)
            j.filename, j.final_size, j.transcoded_preset = out.name, (await to_thread(out.stat)).st_size, preset
            self._ready(j)
        except asyncio.CancelledError:
            await self._revert_xc(j)
        except Exception as exc:
            logger.exception("Transcode job %s failed", j.id)
            await self._revert_xc(j, exc)
        finally:
            await self._cleanup_task(j.id, self._active_transcodes, d)
            if not self.shutting_down:
                self._spawn_bg(self._schedule_transcodes(), "sched-xc")

    async def cancel_job(self, sid: str, jid: str) -> DownloadJob | None:
        if not (j := self.get_job(sid, jid)):
            return None
        if j.status == "queued":
            self._emit_job(j, status="cancelled", resumable=await to_thread(has_resumable_parts, self.job_dir(jid)))
        elif j.status in {"starting", "downloading", "recording", "processing"}:
            self._cancel_req.add(jid)
            _cancel_reg(self._timers, jid, True)
            if not _cancel_reg(self._active_clips, jid) and not self._sig_proc(jid, 3.0):
                _cancel_reg(self._active_downloads, jid)
        elif j.status == "transcoding":
            if jid in self._xcq:
                self._xcq.remove(jid)
                await self._revert_xc(j)
            else:
                self._cancel_req.add(jid)
                _cancel_reg(self._active_transcodes, jid)
        return j

    async def stop_and_save_job(self, sid: str, jid: str) -> DownloadJob | None:
        if not (j := self.get_job(sid, jid)):
            return None
        check(
            j.status in {"recording", "downloading"} and j.is_live,
            "Stop & Save is only available for active livestream recordings.",
        )
        self._stop_req.add(jid)
        _cancel_reg(self._timers, jid, True)
        self._emit_job(j, status="processing", speed=None)
        self._sig_proc(jid, 12.0, "stop-save")
        return j

    async def resume_job(self, sid: str, jid: str) -> DownloadJob | None:
        if not (j := self.get_job(sid, jid)) or j.status not in {"cancelled", "failed"}:
            return j
        check(not j.from_live, "Cannot retry a clip created from a livestream recording.")
        d = self.job_dir(jid)
        if (
            j.mode == "video"
            and j.transcode_preset in PRESETS
            and j.filename
            and await to_thread((d / j.filename).is_file)
        ):
            await self._enqueue_xc(j)
            return j
        await validate_url_target_async(j.url, allow_private=self._config.allow_private_urls)
        if jid not in self._jobs or j.status not in {"cancelled", "failed"}:
            return self.get_job(sid, jid)
        if j.is_live:
            await to_thread(shutil.rmtree, d, True)
            j.resumable = False
        self._emit_job(j, status="queued", clear="error error_details speed eta completed_at")
        await self._schedule_downloads()
        return j

    async def request_post_transcode(self, sid: str, jid: str, preset: PresetName) -> DownloadJob | None:
        if not (j := self.get_job(sid, jid)):
            return None
        check(j.mode == "video", "Server-side transcoding is only available for video downloads.")
        check(j.status in DONE_JOB_STATUSES, "Only completed video downloads can be transcoded.")
        check(j.active_transfers == 0, "Cannot transcode while the file is currently being downloaded or clipped.")
        src = require(await to_thread(self._resolve, j, True), "Media file is no longer available on disk.")
        check(
            j.status in DONE_JOB_STATUSES and j.active_transfers == 0,
            "Cannot transcode while the file is busy or no longer ready.",
        )
        j.original_filename = j.original_filename or src.name
        j.original_size = j.original_size or (await to_thread(src.stat)).st_size
        j.pre_transcode_status = j.status
        j.transcode_preset = preset
        j.transcode_requested_post = True
        await self._enqueue_xc(j)
        return j

    async def create_clip_from_job(self, sid: str, src_id: str, req: ClipJobRequest) -> DownloadJob | None:
        if not (src := self.get_job(sid, src_id)):
            return None
        check(src.status in DONE_JOB_STATUSES, "Only completed downloads can be clipped.")
        es, ee = _clip_bounds(req.clip_start, req.clip_end, req=True)
        is_sc, fl = src.clip_start is not None or src.clip_end is not None, bool(src.is_live or src.from_live)
        fd = src.source_duration or (None if is_sc else src.duration)
        sl, el = format_timestamp(es), format_timestamp(ee) if ee is not None else "end"
        check(fd is None or es < fd, f"Clip start ({sl}) exceeds video duration ({format_timestamp(fd or 0)}).")
        bt = strip_clip_tag(src.title or src.url)
        po = req.source_variant == "original"
        ev = bool(req.exact_cut) and src.mode == "video"
        common = dict(
            id=str(uuid.uuid4()),
            session_id=sid,
            url=src.url,
            site_key=src.site_key,
            mode=src.mode,
            resolution=src.resolution,
            audio_format=src.audio_format,
            clip_start=es,
            clip_end=ee,
            exact_cut=bool(req.exact_cut),
            thumbnail=src.thumbnail,
            thumbnail_proxy=src.thumbnail_proxy,
            duration=fd,
            source_duration=fd,
        )
        lsrc = src
        ls = es
        le = ee
        ul = False
        if is_sc:
            ss, se = src.clip_start or 0.0, src.clip_end
            if not (es < ss - 1e-3 or (se is not None and (ee is None or ee > se + 1e-3))):
                ls = max(0.0, es - ss)
                le = (ee - ss) if ee is not None else None
                ul = True
            elif fl:
                par = self.get_job(sid, src.parent_job_id) if src.parent_job_id else None
                check(
                    par and par.status in DONE_JOB_STATUSES and await to_thread(self._resolve, par, po),
                    "Cannot expand a clip from a livestream recording after the full recording has been dismissed.",
                )
                lsrc = par
            else:
                await validate_url_target_async(src.url, allow_private=self._config.allow_private_urls)
                self._cap(sid, 1)
                pr = (
                    src.transcoded_preset
                    if src.mode == "video" and not po and src.transcoded_preset in PRESETS
                    else "none"
                )
                j = DownloadJob(
                    **common, video_container=src.video_container, transcode_preset=pr, status="queued", title=bt[:300]
                )
                self._emit_job(j, register=True)
                await self._schedule_downloads()
                return j
        sp = require(await to_thread(self._resolve, lsrc, po), "Source media file is no longer available on disk.")
        check(lsrc.id in self._jobs and lsrc.status in DONE_JOB_STATUSES, "Source download is no longer available.")
        self._cap(sid, 1)
        clip = DownloadJob(
            **common,
            video_container="mp4" if ev else src.video_container,
            status="processing",
            progress=0.0,
            title=f"{bt} [Clip {sl}–{el}]"[:300],
            from_live=fl,
            parent_job_id=src.parent_job_id if is_sc else src.id,
        )
        lsrc.active_transfers += 1
        self._emit_job(clip, register=True)

        async def _run():
            cd = self.job_dir(clip.id)
            try:
                async with self._cpu_sem if ev else self._clip_sem:
                    if clip.id in self._cancel_req or clip.id not in self._jobs:
                        raise asyncio.CancelledError()
                    out, od = await run_local_clip(
                        sp,
                        cd,
                        ls,
                        le,
                        bool(req.exact_cut),
                        src.mode,
                        src.audio_format,
                        self._config.transcode_threads,
                        float(min(self._config.transcode_timeout_seconds, 1800)),
                        *self._ff_cbs(clip),
                        es if ul else None,
                        ee if ul else None,
                    )
                if clip.id in self._cancel_req or clip.id not in self._jobs:
                    await to_thread(out.unlink, True)
                    raise asyncio.CancelledError()
                clip.filename = clip.original_filename = out.name
                clip.final_size = clip.original_size = (await to_thread(out.stat)).st_size
                if od is not None:
                    clip.duration = od
                self._ready(clip)
            except (asyncio.CancelledError, Exception) as exc:
                if isinstance(exc, asyncio.CancelledError) or clip.id in self._cancel_req:
                    self._emit_job(clip, status="cancelled", resumable=False)
                else:
                    logger.exception("Local clip %s failed", clip.id)
                    self._fail(clip, exc, "Clipping failed.")
            finally:
                lsrc.active_transfers = max(0, lsrc.active_transfers - 1)
                await self._cleanup_task(clip.id, self._active_clips, cd)

        self._spawn(self._active_clips, clip.id, _run(), "clip")
        return clip

    async def _stop_wait(self, sid: str, jid: str) -> None:
        await self.cancel_job(sid, jid)
        if not (t := next((m[jid] for m in self._regs if m.get(jid)), None)) or t.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(t), 8.5)
        except TimeoutError:
            if (p := self._procs.get(jid)) and p.returncode is None:
                await terminate_process_group(p, signal.SIGKILL, 1.5)
            await cancel_tasks(t, timeout=2.0)
        except Exception:
            pass

    async def _remove(self, sid: str, jid: str, prune: bool = True) -> None:
        self._jobs.pop(jid, None)
        if not any(jid in r for r in self._regs):
            await to_thread(shutil.rmtree, self.job_dir(jid), True)
        self._emit(sid, "job_removed", {"id": jid})
        if prune:
            self._prune_playlists(sid)

    async def dismiss_job(self, sid: str, jid: str) -> bool:
        if not (j := self.get_job(sid, jid)):
            return False
        if j.status in ACTIVE_JOB_STATUSES:
            await self._stop_wait(sid, jid)
        check(j.active_transfers == 0, "Cannot dismiss while file transfer is in progress.")
        await self._remove(sid, jid)
        return True

    async def mark_downloaded(self, j: DownloadJob) -> None:
        if j.id in self._jobs and j.status in DONE_JOB_STATUSES:
            self._emit_job(j, status="downloaded", completed_at=time.time())

    async def cleanup_ephemeral_for_session(self, sid: str, *, include_failed: bool = False) -> int:
        targets = {"cancelled", "downloaded", *({"failed"} if include_failed else ())}
        stale = [j for j in self._sjobs(sid) if j.status in targets and j.active_transfers == 0]
        for j in stale:
            await self._remove(sid, j.id, False)
        self._prune_playlists(sid)
        return len(stale)

    async def cancel_playlist_group(self, sid: str, gid: str) -> int:
        jobs = (
            [j for j in self._sjobs(sid, gid) if j.status in ACTIVE_JOB_STATUSES]
            if self.get_playlist_group(sid, gid)
            else []
        )
        for j in jobs:
            await self.cancel_job(sid, j.id)
        return len(jobs)

    async def dismiss_playlist_group(self, sid: str, gid: str) -> int:
        if not self.get_playlist_group(sid, gid):
            return 0
        cnt = 0
        for j in self._sjobs(sid, gid):
            if j.active_transfers == 0:
                with suppress(ValueError):
                    cnt += bool(await self.dismiss_job(sid, j.id))
        self._prune_playlists(sid)
        return cnt

    async def expire_job(self, j: DownloadJob) -> None:
        if j.active_transfers > 0:
            return
        if any(j.id in r for r in self._regs):
            await self._stop_wait(j.session_id, j.id)
        await self._remove(j.session_id, j.id)

    def _prune_playlists(self, sid: str) -> None:
        active = {j.playlist_group_id for j in self._sjobs(sid) if j.playlist_group_id}
        for gid, grp in list(self._playlist_groups.items()):
            if grp.session_id == sid and gid not in active:
                self._playlist_groups.pop(gid, None)
                self._emit(sid, "playlist_removed", {"id": gid})

    async def shutdown(self) -> None:
        self.close_sse_streams()
        if procs := list(self._procs.values()):
            await asyncio.gather(
                *(terminate_process_group(p, signal.SIGTERM, 2.0) for p in procs), return_exceptions=True
            )
        await cancel_tasks(*(t for m in (*self._regs, self._timers) for t in m.values()), *self._bg, timeout=2.5)


class CleanupWorker:
    def __init__(self, config: AppConfig, qm: QueueManager, cookies) -> None:
        self._cfg = config
        self._q = qm
        self._ck = cookies
        self._task = None

    def startup_sweep(self) -> int:
        return sweep_dir(self._cfg.downloads_dir)

    async def cleanup_once(self) -> dict[str, int]:
        now = time.time()
        c = self._cfg
        exp = 0
        ttls = (
            dict.fromkeys(DONE_JOB_STATUSES, c.ready_ttl_seconds)
            | dict.fromkeys(("cancelled", "failed"), c.cancelled_ttl_seconds)
            | dict.fromkeys(ACTIVE_JOB_STATUSES, c.active_ttl_seconds)
        )
        for j in list(self._q._jobs.values()):
            if j.active_transfers <= 0 and (age := now - j.updated_at) > ttls.get(j.status, float("inf")):
                if j.status in ACTIVE_JOB_STATUSES:
                    logger.warning("Expiring stuck job %s (status=%s, age=%.0fs)", j.id, j.status, age)
                await self._q.expire_job(j)
                exp += 1
        tr, at = set(self._q._jobs), set(self._q._active_tmp_names)
        orph = await to_thread(
            lambda: (
                sweep_dir(c.tmp_dir, skip={"cache", "deno"} | at, min_age=max(3600, c.active_ttl_seconds), now=now),
                sweep_dir(c.downloads_dir, skip=tr, min_age=60.0, now=now),
            )[1]
        )
        return {
            "expired_jobs": exp,
            "orphan_dirs": orph,
            "stale_cookie_sessions": await to_thread(self._ck.cleanup_stale_sessions, c.session_cookie_ttl_days),
        }

    def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="stale-cleanup")

    async def stop(self) -> None:
        await cancel_tasks(self._task)

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._cfg.cleanup_interval_seconds)
                await self.cleanup_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in cleanup loop")
