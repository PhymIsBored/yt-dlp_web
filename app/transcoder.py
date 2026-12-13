from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Literal

from app.config import parse_positive_float, run_subprocess, terminate_process_group

logger = logging.getLogger(__name__)

PresetName = Literal["balanced", "compact"]
ProgressCallback = Callable[[float | None, str | None, float | None], Awaitable[None]]
ProcessStartedCallback = Callable[[asyncio.subprocess.Process], None]

FFMPEG_QUIET = ("ffmpeg", "-y", "-hide_banner", "-loglevel", "error")
_FFMPEG_BASE = (*FFMPEG_QUIET, "-progress", "pipe:1", "-nostats")
_CLIP_TAG_RE = re.compile(r"\s*\[Clip [^\]]+\]$")

AUDIO_CODEC_ARGS: dict[str, list[str]] = {
    "mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
    "m4a": ["-c:a", "aac", "-b:a", "192k"],
    "opus": ["-c:a", "libopus", "-b:a", "128k"],
}


@dataclass(frozen=True)
class TranscodePresetSpec:
    name: PresetName
    label: str
    crf: int
    ffmpeg_preset: str
    max_short_side: int
    opus_bitrate: str
    suffix: str


PRESETS: dict[PresetName, TranscodePresetSpec] = {
    "balanced": TranscodePresetSpec("balanced", "HEVC Balanced", 24, "fast", 1080, "128k", "HEVC-Balanced"),
    "compact": TranscodePresetSpec("compact", "HEVC Compact", 29, "fast", 720, "64k", "HEVC-Compact"),
}


@dataclass
class MediaProbe:
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    has_audio: bool = True


def strip_clip_tag(text: str) -> str:
    return _CLIP_TAG_RE.sub("", text).strip() or text


def _extract_stream_rotation(stream: dict) -> int | None:
    sides = [s.get("rotation") for s in (stream.get("side_data_list") or []) if isinstance(s, dict)]
    for raw in (*sides, (stream.get("tags") or {}).get("rotate")):
        if raw is not None:
            with suppress(TypeError, ValueError):
                return int(round(float(raw)))
    return None


async def ffprobe_media(filepath: Path) -> MediaProbe:
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(filepath)]
    try:
        rc, stdout, _ = await run_subprocess(cmd, timeout=30)
        data = json.loads(stdout) if rc == 0 else None
    except (OSError, asyncio.TimeoutError, ValueError):
        return MediaProbe()
    if not isinstance(data, dict):
        return MediaProbe()

    duration = parse_positive_float((data.get("format") or {}).get("duration"), allow_str=True)
    width = height = None
    has_audio = False
    for stream in data.get("streams") or []:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and width is None:
            w, h = stream.get("width"), stream.get("height")
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                rotation = _extract_stream_rotation(stream)
                width, height = (h, w) if rotation is not None and abs(rotation) % 180 == 90 else (w, h)
            if duration is None:
                duration = parse_positive_float(stream.get("duration"), allow_str=True)
        elif codec_type == "audio":
            has_audio = True
    return MediaProbe(duration=duration, width=width, height=height, has_audio=has_audio)


def compute_scale_filter(width: int | None, height: int | None, max_short_side: int) -> str | None:
    if not width or not height:
        return f"scale=trunc(oh*a/2)*2:min({max_short_side}\\,ih)"
    short_side = min(width, height)
    if short_side <= max_short_side:
        if width % 2 == 0 and height % 2 == 0:
            return None
        return f"scale={max(2, width - width % 2)}:{max(2, height - height % 2)}"
    scale_ratio = max_short_side / float(short_side)
    new_w = max(2, int(round(width * scale_ratio)) // 2 * 2)
    new_h = max(2, int(round(height * scale_ratio)) // 2 * 2)
    return f"scale={new_w}:{new_h}:flags=lanczos"


def _hevc_stream_args(
    media: MediaProbe, crf: int, ffmpeg_preset: str, max_short_side: int, opus_bitrate: str, threads: int
) -> list[str]:
    x265_params = f"pools={threads}:log-level=error" if threads > 0 else "log-level=error"
    args = ["-map", "0:v:0"]
    if media.has_audio:
        args.extend(["-map", "0:a:0?"])
    if threads > 0:
        args.extend(["-threads", str(threads)])
    if scale_filter := compute_scale_filter(media.width, media.height, max_short_side):
        args.extend(["-vf", scale_filter])
    args.extend([
        "-c:v", "libx265", "-preset", ffmpeg_preset, "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-tag:v", "hvc1", "-x265-params", x265_params,
    ])
    if media.has_audio:
        args.extend(["-c:a", "libopus", "-b:a", opus_bitrate, "-ac", "2"])
    args.extend(["-movflags", "+faststart"])
    return args


def build_ffmpeg_transcode_command(
    input_path: Path, output_path: Path, preset: PresetName, media: MediaProbe, threads: int = 0
) -> list[str]:
    spec = PRESETS[preset]
    stream_args = _hevc_stream_args(
        media, spec.crf, spec.ffmpeg_preset, spec.max_short_side, spec.opus_bitrate, threads
    )
    return [*_FFMPEG_BASE, "-i", str(input_path), *stream_args, "-f", "mp4", str(output_path)]


async def run_ffmpeg_to_file(
    cmd: list[str], temp_out: Path, final_path: Path, total_duration: float | None = None, *,
    emit_interval: float = 0.35, compute_eta: bool = False, error_label: str = "ffmpeg",
    on_progress: ProgressCallback | None = None, on_process_started: ProcessStartedCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    temp_out.unlink(missing_ok=True)
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True
    )
    if on_process_started:
        on_process_started(proc)

    stderr_chunks: list[bytes] = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(4096):
            if len(stderr_chunks) < 64:
                stderr_chunks.append(chunk)

    stderr_task = asyncio.create_task(_drain_stderr())
    try:
        assert proc.stdout is not None
        out_time_us: int | None = None
        speed_str: str | None = None
        last_emit = 0.0
        while raw_line := await proc.stdout.readline():
            line = raw_line.decode("utf-8", errors="replace").strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key == "out_time_us":
                with suppress(ValueError):
                    out_time_us = int(val)
            elif key == "speed":
                val = val.strip()
                if val and val != "N/A":
                    speed_str = val
            elif key == "progress":
                now = time.monotonic()
                if val != "end" and now - last_emit < emit_interval:
                    continue
                last_emit = now
                pct = eta = None
                if total_duration and out_time_us is not None and out_time_us >= 0:
                    elapsed = out_time_us / 1_000_000.0
                    pct = min(100.0 if val == "end" else 99.9, round(elapsed * 100.0 / total_duration, 1))
                    if compute_eta and speed_str and speed_str.endswith("x") and (
                        spd := parse_positive_float(speed_str[:-1], allow_str=True)
                    ):
                        eta = max(0.0, (total_duration - elapsed) / spd)
                if on_progress:
                    await on_progress(pct, speed_str, eta)

        rc = await proc.wait()
        await stderr_task
        if cancel_check and cancel_check():
            raise asyncio.CancelledError()
        if rc != 0:
            err_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(err_text or f"{error_label} failed with exit code {rc}")
        if not temp_out.is_file() or temp_out.stat().st_size == 0:
            raise RuntimeError(f"{error_label} finished without producing a valid media file.")
        os.replace(temp_out, final_path)
    except BaseException:
        if proc.returncode is None:
            await terminate_process_group(proc, signal.SIGTERM, grace_seconds=3.0)
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        temp_out.unlink(missing_ok=True)
        raise


async def run_hevc_transcode(
    input_path: Path, preset: PresetName, threads: int = 0, keep_source: bool = True,
    on_progress: ProgressCallback | None = None, on_process_started: ProcessStartedCallback | None = None,
) -> Path:
    spec = PRESETS[preset]
    media = await ffprobe_media(input_path)
    temp_out = input_path.parent / f".transcoding-{preset}.mp4"
    stem = input_path.stem
    for p in PRESETS.values():
        stem = stem.removesuffix(f" [{p.suffix}]")
    final_path = input_path.parent / f"{stem} [{spec.suffix}].mp4"

    cmd = build_ffmpeg_transcode_command(input_path, temp_out, preset, media, threads=threads)
    logger.info("Starting HEVC transcode (%s) on %s", preset, input_path.name)
    await run_ffmpeg_to_file(
        cmd, temp_out, final_path, media.duration, emit_interval=0.35, compute_eta=True,
        error_label="ffmpeg transcode", on_progress=on_progress, on_process_started=on_process_started,
    )
    if not keep_source and final_path != input_path:
        input_path.unlink(missing_ok=True)
    return final_path


def _fmt_clip_tag(sec: float) -> str:
    return f"{int(sec // 60):02d}m{int(sec % 60):02d}s"


async def run_local_clip(
    source_path: Path, dest_dir: Path, clip_start: float | None, clip_end: float | None,
    exact_cut: bool = False, mode: Literal["video", "audio"] = "video",
    audio_format: Literal["mp3", "m4a", "opus"] = "opus", threads: int = 0,
    on_progress: ProgressCallback | None = None, on_process_started: ProcessStartedCallback | None = None,
    label_start: float | None = None, label_end: float | None = None,
) -> tuple[Path, float | None]:
    media = await ffprobe_media(source_path)
    start_sec = max(0.0, clip_start or 0.0)
    if media.duration is not None and start_sec >= media.duration:
        raise ValueError(f"Clip start ({start_sec:.1f}s) exceeds media duration ({media.duration:.1f}s).")
    end_sec = min(clip_end, media.duration) if (clip_end is not None and media.duration is not None) else clip_end
    if end_sec is not None and end_sec <= start_sec:
        raise ValueError("Clip end time must be greater than start time.")

    clip_duration = (
        end_sec - start_sec if end_sec is not None
        else (max(0.1, media.duration - start_sec) if media.duration is not None else None)
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    tag_start = start_sec if label_start is None else max(0.0, label_start)
    tag_end = end_sec if label_start is None else label_end
    start_tag, end_tag = _fmt_clip_tag(tag_start), _fmt_clip_tag(tag_end) if tag_end is not None else "end"

    default_ext = f".{audio_format}" if mode == "audio" else ".mp4"
    ext = default_ext if exact_cut else (source_path.suffix.lower() or default_ext)
    final_path = dest_dir / f"{strip_clip_tag(source_path.stem)} [Clip {start_tag}-{end_tag}]{ext}"
    temp_out = dest_dir / f".clipping{ext}"

    cmd = [*_FFMPEG_BASE]
    pre_seek = max(0.0, start_sec - 5.0) if exact_cut else start_sec
    if pre_seek > 0:
        cmd.extend(["-ss", f"{pre_seek:.3f}"])
    cmd.extend(["-i", str(source_path)])
    if exact_cut and (fine_seek := start_sec - pre_seek) > 0:
        cmd.extend(["-ss", f"{fine_seek:.3f}"])
    if clip_duration is not None and end_sec is not None:
        cmd.extend(["-t", f"{clip_duration:.3f}"])

    if exact_cut:
        if mode == "audio":
            if threads > 0:
                cmd.extend(["-threads", str(threads)])
            cmd.extend(["-vn", *AUDIO_CODEC_ARGS[audio_format]])
        else:
            cmd.extend(_hevc_stream_args(media, 22, "fast", 8640, "128k", threads))
    elif mode == "audio":
        cmd.extend(["-vn", "-c:a", "copy"])
    else:
        cmd.extend(["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero"])
        if ext == ".mp4":
            cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(temp_out))

    logger.info("Clipping %s (%s-%s, exact=%s)", source_path.name, start_tag, end_tag, exact_cut)
    await run_ffmpeg_to_file(
        cmd, temp_out, final_path, clip_duration, emit_interval=0.3, compute_eta=False,
        error_label="ffmpeg clip", on_progress=on_progress, on_process_started=on_process_started,
    )
    out_probe = await ffprobe_media(final_path)
    return final_path, out_probe.duration or clip_duration
