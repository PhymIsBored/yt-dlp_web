from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from asyncio.subprocess import PIPE, Process
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Literal

from app.config import parse_positive_float, run_subprocess, terminate_process_group

logger = logging.getLogger(__name__)

PresetName = Literal["balanced", "compact"]
ProgressCallback = Callable[[float | None, str | None, float | None], Awaitable[None]]
ProcessStartedCallback = Callable[[Process], None]

MAX_FFPROBE_STDOUT_BYTES = 4 * 1024 * 1024  # 4 MB
MAX_FFPROBE_STDERR_BYTES = 128 * 1024  # 128 KB
DEFAULT_TRANSCODE_TIMEOUT_SECONDS = 7200.0
DEFAULT_CLIP_TIMEOUT_SECONDS = 1800.0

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
    "balanced": TranscodePresetSpec(
        name="balanced",
        label="HEVC Balanced",
        crf=24,
        ffmpeg_preset="fast",
        max_short_side=1080,
        opus_bitrate="128k",
        suffix="HEVC-Balanced",
    ),
    "compact": TranscodePresetSpec(
        name="compact",
        label="HEVC Compact",
        crf=29,
        ffmpeg_preset="fast",
        max_short_side=720,
        opus_bitrate="64k",
        suffix="HEVC-Compact",
    ),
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
    """Return display rotation angle in degrees from side_data_list or tags.rotate, if present."""
    candidates = [
        side.get("rotation")
        for side in (stream.get("side_data_list") or [])
        if isinstance(side, dict) and side.get("rotation") is not None
    ]
    if (rot_tag := (stream.get("tags") or {}).get("rotate")) is not None:
        candidates.append(rot_tag)
    for raw in candidates:
        with suppress(TypeError, ValueError):
            return int(round(float(raw)))
    return None


async def ffprobe_media(filepath: Path) -> MediaProbe:
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(filepath)]
    try:
        rc, stdout, _ = await run_subprocess(
            cmd,
            timeout=30,
            max_stdout=MAX_FFPROBE_STDOUT_BYTES,
            max_stderr=MAX_FFPROBE_STDERR_BYTES,
        )
    except (OSError, asyncio.TimeoutError, RuntimeError):
        return MediaProbe()
    if rc != 0:
        return MediaProbe()
    try:
        data = json.loads(stdout)
    except ValueError:
        return MediaProbe()
    if not isinstance(data, dict):
        return MediaProbe()

    duration = parse_positive_float((data.get("format") or {}).get("duration"), allow_str=True)
    width: int | None = None
    height: int | None = None
    has_audio = False

    for stream in data.get("streams") or []:
        codec_type = stream.get("codec_type")
        disposition = stream.get("disposition") or {}
        if codec_type == "video" and not disposition.get("attached_pic") and width is None:
            w, h = stream.get("width"), stream.get("height")
            if isinstance(w, int) and not isinstance(w, bool) and isinstance(h, int) and not isinstance(h, bool) and w > 0 and h > 0:
                rot = _extract_stream_rotation(stream)
                width, height = (h, w) if (rot is not None and abs(rot) % 180 == 90) else (w, h)
            if duration is None:
                duration = parse_positive_float(stream.get("duration"), allow_str=True)
        elif codec_type == "audio":
            has_audio = True

    return MediaProbe(duration=duration, width=width, height=height, has_audio=has_audio)


def compute_scale_filter(width: int | None, height: int | None, max_short_side: int) -> str | None:
    """Compute an even-dimension ffmpeg scale filter capping the short side without upscaling."""
    if not width or not height:
        # Unknown dimensions: cap height conservatively and enforce even width & height for yuv420p
        return f"scale=trunc(oh*a/2)*2:trunc(min({max_short_side}\\,ih)/2)*2"
    if (short_side := min(width, height)) <= max_short_side:
        if width % 2 == 0 and height % 2 == 0:
            return None
        return f"scale={max(2, width & ~1)}:{max(2, height & ~1)}"
    ratio = max_short_side / float(short_side)
    new_w = max(2, int(round(width * ratio)) & ~1)
    new_h = max(2, int(round(height * ratio)) & ~1)
    return f"scale={new_w}:{new_h}:flags=lanczos"


def _hevc_encoder_args(crf: int, ffmpeg_preset: str, threads: int) -> list[str]:
    x265_params = f"pools={threads}:log-level=error" if threads > 0 else "log-level=error"
    return [
        "-c:v", "libx265", "-preset", ffmpeg_preset, "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-tag:v", "hvc1", "-x265-params", x265_params,
    ]


def _hevc_stream_args(
    media: MediaProbe, crf: int, max_short_side: int, opus_bitrate: str, threads: int, ffmpeg_preset: str = "fast",
) -> list[str]:
    scale = compute_scale_filter(media.width, media.height, max_short_side)
    return [
        "-map", "0:V:0",
        *(("-map", "0:a:0?") if media.has_audio else ()),
        *(("-threads", str(threads)) if threads > 0 else ()),
        *(("-vf", scale) if scale else ()),
        *_hevc_encoder_args(crf, ffmpeg_preset, threads),
        *(("-c:a", "libopus", "-b:a", opus_bitrate, "-ac", "2") if media.has_audio else ()),
        "-movflags", "+faststart",
    ]


def build_ffmpeg_transcode_command(
    input_path: Path,
    output_path: Path,
    preset: PresetName,
    media: MediaProbe,
    threads: int = 0,
) -> list[str]:
    spec = PRESETS[preset]
    args = _hevc_stream_args(media, spec.crf, spec.max_short_side, spec.opus_bitrate, threads, spec.ffmpeg_preset)
    return [*_FFMPEG_BASE, "-i", str(input_path), *args, "-f", "mp4", str(output_path)]


async def _run_ffmpeg_with_progress(
    cmd: list[str],
    temp_out: Path,
    total_duration: float | None,
    *,
    emit_interval: float = 0.35,
    compute_eta: bool = False,
    error_label: str = "ffmpeg",
    timeout_seconds: float | None = DEFAULT_TRANSCODE_TIMEOUT_SECONDS,
    on_progress: ProgressCallback | None = None,
    on_process_started: ProcessStartedCallback | None = None,
) -> None:
    """Spawn ffmpeg with `-progress pipe:1`, report progress, enforce timeout, validate output, and clean up safely."""
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=PIPE, stderr=PIPE, start_new_session=True)
    if on_process_started:
        on_process_started(proc)

    stderr_chunks: list[bytes] = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(4096):
            if len(stderr_chunks) < 64:
                stderr_chunks.append(chunk)

    stderr_task = asyncio.create_task(_drain_stderr())
    deadline = (time.monotonic() + timeout_seconds) if (timeout_seconds and timeout_seconds > 0) else None

    async def _read_with_deadline(coro):
        if deadline is None:
            return await coro
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        return await asyncio.wait_for(coro, timeout=remaining)

    try:
        assert proc.stdout is not None
        out_time_us: int | None = None
        speed_str: str | None = None
        last_emit = 0.0
        buf = b""

        while True:
            chunk = await _read_with_deadline(proc.stdout.read(4096))
            if not chunk:
                lines_bytes = [buf] if buf else []
                buf = b""
            else:
                buf += chunk
                if b"\n" in buf or b"\r" in buf:
                    *lines_bytes, buf = re.split(rb"[\r\n]+", buf)
                elif len(buf) > 16384:
                    lines_bytes, buf = [buf], b""
                else:
                    lines_bytes = []

            for raw_line in lines_bytes:
                key, sep, val = raw_line.decode("utf-8", errors="replace").strip().partition("=")
                if not sep:
                    continue
                if key == "out_time_us":
                    with suppress(ValueError):
                        out_time_us = int(val)
                elif key == "speed":
                    cleaned = val.strip()
                    if cleaned and cleaned != "N/A":
                        speed_str = cleaned
                elif key == "progress":
                    now = time.monotonic()
                    if val == "end" or now - last_emit >= emit_interval:
                        last_emit = now
                        pct: float | None = None
                        eta: float | None = None
                        if total_duration and out_time_us is not None and out_time_us >= 0:
                            elapsed_media = out_time_us / 1_000_000.0
                            pct = min(
                                100.0 if val == "end" else 99.9,
                                round(elapsed_media * 100.0 / total_duration, 1),
                            )
                            if compute_eta and speed_str and speed_str.endswith("x"):
                                spd = parse_positive_float(speed_str[:-1], allow_str=True)
                                if spd:
                                    eta = max(0.0, (total_duration - elapsed_media) / spd)
                        if on_progress:
                            await on_progress(pct, speed_str, eta)

            if not chunk:
                break

        rc = await _read_with_deadline(proc.wait())
        await _read_with_deadline(stderr_task)

        if rc != 0:
            err_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(err_text or f"{error_label} failed with exit code {rc}")
        stat_ok = await asyncio.to_thread(lambda: temp_out.is_file() and temp_out.stat().st_size > 0)
        if not stat_ok:
            raise RuntimeError(f"{error_label} finished without producing a valid media file.")
    except asyncio.TimeoutError as exc:
        if proc.returncode is None:
            await terminate_process_group(proc, signal.SIGTERM, grace_seconds=3.0)
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        await asyncio.to_thread(temp_out.unlink, True)
        raise RuntimeError(f"{error_label} timed out after {int(timeout_seconds or 0)}s.") from exc
    except BaseException:
        if proc.returncode is None:
            await terminate_process_group(proc, signal.SIGTERM, grace_seconds=3.0)
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        await asyncio.to_thread(temp_out.unlink, True)
        raise


async def run_hevc_transcode(
    input_path: Path,
    preset: PresetName,
    threads: int = 0,
    keep_source: bool = True,
    timeout_seconds: float | None = DEFAULT_TRANSCODE_TIMEOUT_SECONDS,
    on_progress: ProgressCallback | None = None,
    on_process_started: ProcessStartedCallback | None = None,
) -> Path:
    spec = PRESETS[preset]
    media = await ffprobe_media(input_path)
    parent, stem = input_path.parent, input_path.stem
    for p in PRESETS.values():
        stem = stem.removesuffix(f" [{p.suffix}]")

    final_path = parent / f"{stem} [{spec.suffix}].mp4"
    temp_out = parent / f".transcoding-{preset}.mp4"
    await asyncio.to_thread(temp_out.unlink, True)

    cmd = build_ffmpeg_transcode_command(input_path, temp_out, preset, media, threads=threads)
    logger.info("Starting HEVC transcode (%s) on %s", preset, input_path.name)

    await _run_ffmpeg_with_progress(
        cmd,
        temp_out,
        media.duration,
        emit_interval=0.35,
        compute_eta=True,
        error_label="ffmpeg transcode",
        timeout_seconds=timeout_seconds,
        on_progress=on_progress,
        on_process_started=on_process_started,
    )
    await asyncio.to_thread(os.replace, temp_out, final_path)
    if not keep_source and final_path != input_path:
        await asyncio.to_thread(input_path.unlink, True)
    return final_path


def _fmt_clip_tag(sec: float | None) -> str:
    return "end" if sec is None else f"{int(sec // 60):02d}m{int(sec % 60):02d}s"


async def run_local_clip(
    source_path: Path,
    dest_dir: Path,
    clip_start: float | None,
    clip_end: float | None,
    exact_cut: bool = False,
    mode: Literal["video", "audio"] = "video",
    audio_format: Literal["mp3", "m4a", "opus"] = "opus",
    threads: int = 0,
    timeout_seconds: float | None = DEFAULT_CLIP_TIMEOUT_SECONDS,
    on_progress: ProgressCallback | None = None,
    on_process_started: ProcessStartedCallback | None = None,
    label_start: float | None = None,
    label_end: float | None = None,
) -> tuple[Path, float | None]:
    """Clip an already-downloaded local media file into dest_dir using ffmpeg."""
    media = await ffprobe_media(source_path)
    start_sec = max(0.0, clip_start or 0.0)
    if media.duration is not None and start_sec >= media.duration:
        raise ValueError(f"Clip start ({start_sec:.1f}s) exceeds media duration ({media.duration:.1f}s).")

    end_sec = min(clip_end, media.duration) if (clip_end is not None and media.duration is not None) else clip_end
    if end_sec is not None and end_sec <= start_sec:
        raise ValueError("Clip end time must be greater than start time.")

    clip_duration: float | None = None
    if end_sec is not None:
        clip_duration = end_sec - start_sec
    elif media.duration is not None:
        clip_duration = max(0.1, media.duration - start_sec)

    await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
    tag_s, tag_e = (start_sec, end_sec) if label_start is None else (max(0.0, label_start), label_end)
    clip_tag = f"{_fmt_clip_tag(tag_s)}-{_fmt_clip_tag(tag_e)}"
    default_ext = f".{audio_format}" if mode == "audio" else ".mp4"
    ext = default_ext if exact_cut else (source_path.suffix.lower() or default_ext)
    final_path = dest_dir / f"{strip_clip_tag(source_path.stem)} [Clip {clip_tag}]{ext}"
    temp_out = dest_dir / f".clipping{ext}"
    await asyncio.to_thread(temp_out.unlink, True)

    pre_seek = max(0.0, start_sec - 5.0) if exact_cut else start_sec
    fine_seek = start_sec - pre_seek
    if mode == "audio":
        encode = [
            *(("-threads", str(threads)) if exact_cut and threads > 0 else ()),
            "-vn",
            *(AUDIO_CODEC_ARGS[audio_format] if exact_cut else ("-c:a", "copy")),
        ]
    elif exact_cut:
        encode = _hevc_stream_args(media, 22, 8640, "128k", threads)
    else:
        encode = [
            "-map", "0:V:0?", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
            *(("-movflags", "+faststart") if ext == ".mp4" else ()),
        ]

    cmd = [
        *_FFMPEG_BASE,
        *(("-ss", f"{pre_seek:.3f}") if pre_seek > 0 else ()),
        "-i", str(source_path),
        *(("-ss", f"{fine_seek:.3f}") if fine_seek > 0 else ()),
        *(("-t", f"{clip_duration:.3f}") if (clip_duration is not None and end_sec is not None) else ()),
        *encode,
        str(temp_out),
    ]
    logger.info("Clipping %s (%s, exact=%s)", source_path.name, clip_tag, exact_cut)

    await _run_ffmpeg_with_progress(
        cmd,
        temp_out,
        clip_duration,
        emit_interval=0.3,
        compute_eta=False,
        error_label="ffmpeg clip",
        timeout_seconds=timeout_seconds,
        on_progress=on_progress,
        on_process_started=on_process_started,
    )
    await asyncio.to_thread(os.replace, temp_out, final_path)
    out_probe = await ffprobe_media(final_path)
    return final_path, out_probe.duration or clip_duration
