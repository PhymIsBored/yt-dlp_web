from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from asyncio.subprocess import PIPE, Process
from collections import namedtuple
from contextlib import suppress
from pathlib import Path
from typing import Awaitable, Callable, Literal

from app.config import parse_positive_float, run_subprocess, terminate_process_group

logger = logging.getLogger(__name__)
PresetName = Literal["balanced", "compact"]
ProgressCallback = Callable[[float | None, str | None, float | None], Awaitable[None]]
ProcessStartedCallback = Callable[[Process], None]
FFMPEG_QUIET = ("ffmpeg", "-y", "-hide_banner", "-loglevel", "error")
_FFMPEG_BASE = (*FFMPEG_QUIET, "-progress", "pipe:1", "-nostats")
_CLIP_TAG_RE = re.compile(r"\s*\[Clip [^\]]+\]$")
_AUDIO_SPECS = (("mp3", "libmp3lame -q:a 2"), ("m4a", "aac -b:a 192k"), ("opus", "libopus -b:a 128k"))
AUDIO_CODEC_ARGS: dict[str, list[str]] = {k: ["-c:a", *v.split()] for k, v in _AUDIO_SPECS}
_PRESET_FIELDS = "name label crf ffmpeg_preset max_short_side opus_bitrate suffix"
TranscodePresetSpec = namedtuple("TranscodePresetSpec", _PRESET_FIELDS)
PRESETS: dict[PresetName, TranscodePresetSpec] = {
    "balanced": TranscodePresetSpec("balanced", "HEVC Balanced", 24, "fast", 1080, "128k", "HEVC-Balanced"),
    "compact": TranscodePresetSpec("compact", "HEVC Compact", 29, "fast", 720, "64k", "HEVC-Compact"),
}
MediaProbe = namedtuple("MediaProbe", "duration width height has_audio", defaults=(None, None, None, True))

def strip_clip_tag(text: str) -> str:
    return _CLIP_TAG_RE.sub("", text).strip() or text

def _is_rotated_90(stream: dict) -> bool:
    sides = (s.get("rotation") for s in stream.get("side_data_list") or [] if isinstance(s, dict))
    for raw in (*sides, (stream.get("tags") or {}).get("rotate")):
        with suppress(TypeError, ValueError):
            return abs(int(round(float(raw)))) % 180 == 90
    return False

async def ffprobe_media(filepath: Path) -> MediaProbe:
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(filepath)]
    with suppress(OSError, asyncio.TimeoutError, ValueError):
        rc, stdout, _ = await run_subprocess(cmd, timeout=30)
        if rc == 0 and isinstance(data := json.loads(stdout), dict):
            streams = data.get("streams") or []
            duration = parse_positive_float((data.get("format") or {}).get("duration"), allow_str=True)
            width = height = None
            for stream in streams:
                if stream.get("codec_type") == "video" and width is None:
                    w, h = stream.get("width"), stream.get("height")
                    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                        width, height = (h, w) if _is_rotated_90(stream) else (w, h)
                    duration = duration or parse_positive_float(stream.get("duration"), allow_str=True)
            return MediaProbe(duration, width, height, any(s.get("codec_type") == "audio" for s in streams))
    return MediaProbe()

def compute_scale_filter(width: int | None, height: int | None, max_short_side: int) -> str | None:
    if not width or not height:
        return f"scale=trunc(oh*a/2)*2:min({max_short_side}\\,ih)"
    if (short := min(width, height)) <= max_short_side:
        return None if not (width % 2 or height % 2) else f"scale={max(2, width & ~1)}:{max(2, height & ~1)}"
    ratio = max_short_side / float(short)
    new_w, new_h = (max(2, int(round(dim * ratio)) & ~1) for dim in (width, height))
    return f"scale={new_w}:{new_h}:flags=lanczos"

def _hevc_stream_args(
    media: MediaProbe, crf: int, max_short_side: int, opus_bitrate: str, threads: int, ffmpeg_preset: str = "fast"
) -> list[str]:
    x265 = f"pools={threads}:log-level=error" if threads > 0 else "log-level=error"
    scale = compute_scale_filter(media.width, media.height, max_short_side)
    return ["-map", "0:v:0", *(("-map", "0:a:0?") if media.has_audio else ()),
            *(("-threads", str(threads)) if threads > 0 else ()), *(("-vf", scale) if scale else ()),
            "-c:v", "libx265", "-preset", ffmpeg_preset, "-crf", str(crf), "-pix_fmt", "yuv420p", "-tag:v", "hvc1",
            "-x265-params", x265, *(("-c:a", "libopus", "-b:a", opus_bitrate, "-ac", "2") if media.has_audio else ()),
            "-movflags", "+faststart"]

def build_ffmpeg_transcode_command(
    input_path: Path, output_path: Path, preset: PresetName, media: MediaProbe, threads: int = 0
) -> list[str]:
    spec = PRESETS[preset]
    args = _hevc_stream_args(media, spec.crf, spec.max_short_side, spec.opus_bitrate, threads, spec.ffmpeg_preset)
    return [*_FFMPEG_BASE, "-i", str(input_path), *args, "-f", "mp4", str(output_path)]

async def run_ffmpeg_to_file(
    cmd: list[str], temp_out: Path, final_path: Path, total_duration: float | None = None, *,
    emit_interval: float = 0.35, compute_eta: bool = False, error_label: str = "ffmpeg",
    on_progress: ProgressCallback | None = None, on_process_started: ProcessStartedCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    temp_out.unlink(missing_ok=True)
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=PIPE, stderr=PIPE, start_new_session=True)
    if on_process_started:
        on_process_started(proc)
    async def _drain_stderr() -> bytes:
        chunks: list[bytes] = []
        while proc.stderr and (chunk := await proc.stderr.read(4096)):
            if len(chunks) < 64:
                chunks.append(chunk)
        return b"".join(chunks)
    stderr_task = asyncio.create_task(_drain_stderr())
    try:
        out_time_us, speed_str, speed_val, last_emit = -1, None, None, 0.0
        async for raw_line in proc.stdout:  # type: ignore[union-attr]
            key, sep, val = raw_line.decode(errors="replace").strip().partition("=")
            if not sep:
                continue
            if key == "out_time_us":
                with suppress(ValueError):
                    out_time_us = int(val)
            elif key == "speed" and (cleaned := val.strip()) and cleaned != "N/A":
                speed_str = cleaned
                speed_val = parse_positive_float(cleaned[:-1], allow_str=True) if cleaned.endswith("x") else None
            elif key == "progress" and on_progress and (val == "end" or time.monotonic() - last_emit >= emit_interval):
                last_emit, pct, eta = time.monotonic(), None, None
                if total_duration and out_time_us >= 0:
                    elapsed = out_time_us / 1_000_000.0
                    pct = min(100.0 if val == "end" else 99.9, round(elapsed * 100.0 / total_duration, 1))
                    eta = max(0.0, (total_duration - elapsed) / speed_val) if compute_eta and speed_val else None
                await on_progress(pct, speed_str, eta)
        rc, err = await proc.wait(), await stderr_task
        if cancel_check and cancel_check():
            raise asyncio.CancelledError()
        if rc != 0:
            raise RuntimeError(err.decode(errors="replace").strip() or f"{error_label} failed with exit code {rc}")
        if not temp_out.is_file() or temp_out.stat().st_size == 0:
            raise RuntimeError(f"{error_label} finished without producing a valid media file.")
        os.replace(temp_out, final_path)
    except BaseException:
        await terminate_process_group(proc)
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        temp_out.unlink(missing_ok=True)
        raise

async def run_hevc_transcode(
    input_path: Path, preset: PresetName, threads: int = 0, keep_source: bool = True,
    on_progress: ProgressCallback | None = None, on_process_started: ProcessStartedCallback | None = None,
) -> Path:
    spec, media, parent, stem = PRESETS[preset], await ffprobe_media(input_path), input_path.parent, input_path.stem
    for p in PRESETS.values():
        stem = stem.removesuffix(f" [{p.suffix}]")
    temp_out, final_path = parent / f".transcoding-{preset}.mp4", parent / f"{stem} [{spec.suffix}].mp4"
    cmd = build_ffmpeg_transcode_command(input_path, temp_out, preset, media, threads=threads)
    logger.info("Starting HEVC transcode (%s) on %s", preset, input_path.name)
    await run_ffmpeg_to_file(cmd, temp_out, final_path, media.duration, compute_eta=True,
        error_label="ffmpeg transcode", on_progress=on_progress, on_process_started=on_process_started)
    if not keep_source and final_path != input_path:
        input_path.unlink(missing_ok=True)
    return final_path

def _fmt_clip_tag(sec: float | None) -> str:
    return "end" if sec is None else f"{int(sec // 60):02d}m{int(sec % 60):02d}s"

async def run_local_clip(
    source_path: Path, dest_dir: Path, clip_start: float | None, clip_end: float | None,
    exact_cut: bool = False, mode: Literal["video", "audio"] = "video",
    audio_format: Literal["mp3", "m4a", "opus"] = "opus", threads: int = 0,
    on_progress: ProgressCallback | None = None, on_process_started: ProcessStartedCallback | None = None,
    label_start: float | None = None, label_end: float | None = None,
) -> tuple[Path, float | None]:
    media, start_sec = await ffprobe_media(source_path), max(0.0, clip_start or 0.0)
    if (dur := media.duration) is not None and start_sec >= dur:
        raise ValueError(f"Clip start ({start_sec:.1f}s) exceeds media duration ({dur:.1f}s).")
    end_sec = min(clip_end, dur) if (clip_end is not None and dur is not None) else clip_end
    if end_sec is not None and end_sec <= start_sec:
        raise ValueError("Clip end time must be greater than start time.")
    clip_duration = end_sec - start_sec if end_sec is not None else (max(0.1, dur - start_sec) if dur else None)
    dest_dir.mkdir(parents=True, exist_ok=True)
    tag_s, tag_e = (start_sec, end_sec) if label_start is None else (max(0.0, label_start), label_end)
    clip_tag = f"{_fmt_clip_tag(tag_s)}-{_fmt_clip_tag(tag_e)}"
    default_ext = f".{audio_format}" if mode == "audio" else ".mp4"
    ext = default_ext if exact_cut else (source_path.suffix.lower() or default_ext)
    final_path = dest_dir / f"{strip_clip_tag(source_path.stem)} [Clip {clip_tag}]{ext}"
    temp_out, pre_seek = dest_dir / f".clipping{ext}", max(0.0, start_sec - 5.0) if exact_cut else start_sec
    encode = (
        [*(("-threads", str(threads)) if exact_cut and threads > 0 else ()), "-vn",
         *(AUDIO_CODEC_ARGS[audio_format] if exact_cut else ("-c:a", "copy"))] if mode == "audio" else
        _hevc_stream_args(media, 22, 8640, "128k", threads) if exact_cut else
        ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
         *(("-movflags", "+faststart") if ext == ".mp4" else ())]
    )
    cmd = [*_FFMPEG_BASE, *(("-ss", f"{pre_seek:.3f}") if pre_seek > 0 else ()), "-i", str(source_path),
           *(("-ss", f"{fine:.3f}") if (fine := start_sec - pre_seek) > 0 else ()),
           *(("-t", f"{clip_duration:.3f}") if end_sec is not None else ()), *encode, str(temp_out)]
    logger.info("Clipping %s (%s, exact=%s)", source_path.name, clip_tag, exact_cut)
    await run_ffmpeg_to_file(cmd, temp_out, final_path, clip_duration, emit_interval=0.3,
        error_label="ffmpeg clip", on_progress=on_progress, on_process_started=on_process_started)
    return final_path, (await ffprobe_media(final_path)).duration or clip_duration
