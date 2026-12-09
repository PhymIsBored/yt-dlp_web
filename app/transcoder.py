from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Literal

from app.config import terminate_process_group

logger = logging.getLogger(__name__)

PresetName = Literal["balanced", "compact"]

MAX_FFPROBE_STDOUT_BYTES = 4 * 1024 * 1024  # 4 MB
MAX_FFPROBE_STDERR_BYTES = 128 * 1024  # 128 KB
DEFAULT_TRANSCODE_TIMEOUT_SECONDS = 7200.0
DEFAULT_CLIP_TIMEOUT_SECONDS = 1800.0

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
    duration: float | None
    width: int | None
    height: int | None
    has_audio: bool


async def _read_bounded(stream: asyncio.StreamReader, max_bytes: int, *, raise_on_limit: bool = False) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if total + len(chunk) > max_bytes:
            if raise_on_limit:
                raise RuntimeError("Subprocess output exceeded memory limit.")
            if total < max_bytes:
                chunks.append(chunk[: max_bytes - total])
                total = max_bytes
            continue
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


async def ffprobe_media(filepath: Path) -> MediaProbe:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(filepath),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        return MediaProbe(duration=None, width=None, height=None, has_audio=True)

    assert proc.stdout is not None and proc.stderr is not None
    stdout_task = asyncio.create_task(_read_bounded(proc.stdout, MAX_FFPROBE_STDOUT_BYTES, raise_on_limit=True))
    stderr_task = asyncio.create_task(_read_bounded(proc.stderr, MAX_FFPROBE_STDERR_BYTES, raise_on_limit=False))
    try:
        stdout_b, _ = await asyncio.wait_for(asyncio.gather(stdout_task, stderr_task), timeout=30)
        await proc.wait()
    except (asyncio.TimeoutError, RuntimeError):
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        await terminate_process_group(proc, signal.SIGKILL, grace_seconds=1.0)
        return MediaProbe(duration=None, width=None, height=None, has_audio=True)
    except BaseException:
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        await terminate_process_group(proc, signal.SIGKILL, grace_seconds=1.0)
        raise

    if proc.returncode != 0:
        return MediaProbe(duration=None, width=None, height=None, has_audio=True)

    try:
        data = json.loads(stdout_b.decode("utf-8", errors="replace"))
    except ValueError:
        return MediaProbe(duration=None, width=None, height=None, has_audio=True)

    duration: float | None = None
    fmt_dur = (data.get("format") or {}).get("duration")
    if fmt_dur is not None:
        try:
            val = float(fmt_dur)
            if val > 0:
                duration = val
        except (TypeError, ValueError):
            pass

    width: int | None = None
    height: int | None = None
    has_audio = False

    for stream in data.get("streams") or []:
        codec_type = stream.get("codec_type")
        disposition = stream.get("disposition") or {}
        if codec_type == "video" and not disposition.get("attached_pic") and width is None:
            w = stream.get("width")
            h = stream.get("height")
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                rotation = _extract_stream_rotation(stream)
                if rotation is not None and abs(rotation) % 180 == 90:
                    w, h = h, w
                width = w
                height = h
            if duration is None and stream.get("duration"):
                try:
                    val = float(stream["duration"])
                    if val > 0:
                        duration = val
                except (TypeError, ValueError):
                    pass
        elif codec_type == "audio":
            has_audio = True

    return MediaProbe(duration=duration, width=width, height=height, has_audio=has_audio)


def _extract_stream_rotation(stream: dict) -> int | None:
    """Return display rotation angle in degrees from side_data_list or tags.rotate, if present."""
    for side in stream.get("side_data_list") or []:
        if isinstance(side, dict) and side.get("rotation") is not None:
            try:
                return int(round(float(side["rotation"])))
            except (TypeError, ValueError):
                pass
    rot_tag = (stream.get("tags") or {}).get("rotate")
    if rot_tag is not None:
        try:
            return int(round(float(rot_tag)))
        except (TypeError, ValueError):
            pass
    return None


def compute_scale_filter(width: int | None, height: int | None, max_short_side: int) -> str | None:
    """Compute an even-dimension ffmpeg scale filter capping the short side without upscaling."""
    if not width or not height:
        # Unknown dimensions: cap height conservatively and enforce even width & height for yuv420p
        return f"scale=trunc(oh*a/2)*2:trunc(min({max_short_side}\\,ih)/2)*2"

    short_side = min(width, height)
    if short_side <= max_short_side:
        # Ensure even dimensions for yuv420p if source happens to be odd
        if width % 2 == 0 and height % 2 == 0:
            return None
        even_w = width - (width % 2)
        even_h = height - (height % 2)
        return f"scale={max(2, even_w)}:{max(2, even_h)}"

    scale_ratio = max_short_side / float(short_side)
    new_w = max(2, int(round(width * scale_ratio)) // 2 * 2)
    new_h = max(2, int(round(height * scale_ratio)) // 2 * 2)
    return f"scale={new_w}:{new_h}:flags=lanczos"


def _hevc_encoder_args(crf: int, ffmpeg_preset: str, threads: int) -> list[str]:
    x265_params = f"pools={threads}:log-level=error" if threads > 0 else "log-level=error"
    return [
        "-c:v",
        "libx265",
        "-preset",
        ffmpeg_preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-tag:v",
        "hvc1",
        "-x265-params",
        x265_params,
    ]


def build_ffmpeg_transcode_command(
    input_path: Path,
    output_path: Path,
    preset: PresetName,
    media: MediaProbe,
    threads: int = 0,
) -> list[str]:
    spec = PRESETS[preset]
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-i",
        str(input_path),
        "-map",
        "0:V:0",
    ]
    if media.has_audio:
        cmd.extend(["-map", "0:a:0?"])

    if threads > 0:
        cmd.extend(["-threads", str(threads)])

    scale_filter = compute_scale_filter(media.width, media.height, spec.max_short_side)
    if scale_filter:
        cmd.extend(["-vf", scale_filter])

    cmd.extend(_hevc_encoder_args(spec.crf, spec.ffmpeg_preset, threads))

    if media.has_audio:
        cmd.extend(["-c:a", "libopus", "-b:a", spec.opus_bitrate, "-ac", "2"])

    cmd.extend(["-movflags", "+faststart", "-f", "mp4", str(output_path)])
    return cmd


async def _run_ffmpeg_with_progress(
    cmd: list[str],
    temp_out: Path,
    total_duration: float | None,
    *,
    emit_interval: float = 0.35,
    compute_eta: bool = False,
    error_label: str = "ffmpeg",
    timeout_seconds: float | None = DEFAULT_TRANSCODE_TIMEOUT_SECONDS,
    on_progress: Callable[[float | None, str | None, float | None], Awaitable[None]] | None = None,
    on_process_started: Callable[[asyncio.subprocess.Process], None] | None = None,
) -> None:
    """Spawn ffmpeg with `-progress pipe:1`, report progress, enforce timeout, validate output, and clean up safely."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    if on_process_started:
        on_process_started(proc)

    stderr_chunks: list[bytes] = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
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
                    parts = re.split(rb"[\r\n]+", buf)
                    buf = parts.pop()
                    lines_bytes = parts
                elif len(buf) > 16384:
                    lines_bytes = [buf]
                    buf = b""
                else:
                    lines_bytes = []

            for raw_line in lines_bytes:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key == "out_time_us":
                    try:
                        out_time_us = int(val)
                    except ValueError:
                        pass
                elif key == "speed":
                    val = val.strip()
                    if val and val != "N/A":
                        speed_str = val
                elif key == "progress":
                    now = time.monotonic()
                    if val == "end" or now - last_emit >= emit_interval:
                        last_emit = now
                        pct: float | None = None
                        eta: float | None = None
                        if total_duration and out_time_us is not None and out_time_us >= 0:
                            elapsed_media = out_time_us / 1_000_000.0
                            pct = min(
                                99.9 if val != "end" else 100.0,
                                round(elapsed_media * 100.0 / total_duration, 1),
                            )
                            if compute_eta and speed_str and speed_str.endswith("x"):
                                try:
                                    spd = float(speed_str[:-1])
                                    if spd > 0:
                                        eta = max(0.0, (total_duration - elapsed_media) / spd)
                                except ValueError:
                                    pass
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
    on_progress: Callable[[float | None, str | None, float | None], Awaitable[None]] | None = None,
    on_process_started: Callable[[asyncio.subprocess.Process], None] | None = None,
) -> Path:
    """Transcode input_path into an HEVC + Opus MP4 file, preserving the original by default."""
    spec = PRESETS[preset]
    media = await ffprobe_media(input_path)

    directory = input_path.parent
    temp_out = directory / f".transcoding-{preset}.mp4"
    await asyncio.to_thread(temp_out.unlink, True)

    # Strip any prior [HEVC-...] tag if user re-transcodes
    stem = input_path.stem
    for p in PRESETS.values():
        tag = f" [{p.suffix}]"
        if stem.endswith(tag):
            stem = stem[: -len(tag)]
    final_path = directory / f"{stem} [{spec.suffix}].mp4"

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
    on_progress: Callable[[float | None, str | None, float | None], Awaitable[None]] | None = None,
    on_process_started: Callable[[asyncio.subprocess.Process], None] | None = None,
    label_start: float | None = None,
    label_end: float | None = None,
) -> tuple[Path, float | None]:
    """Clip an already-downloaded local media file into dest_dir using ffmpeg."""
    media = await ffprobe_media(source_path)
    start_sec = max(0.0, clip_start or 0.0)
    if media.duration is not None and start_sec >= media.duration:
        raise ValueError(f"Clip start ({start_sec:.1f}s) exceeds media duration ({media.duration:.1f}s).")

    end_sec = clip_end
    if end_sec is not None and media.duration is not None:
        end_sec = min(end_sec, media.duration)
    if end_sec is not None and end_sec <= start_sec:
        raise ValueError("Clip end time must be greater than start time.")

    clip_duration: float | None = None
    if end_sec is not None:
        clip_duration = end_sec - start_sec
    elif media.duration is not None:
        clip_duration = max(0.1, media.duration - start_sec)

    await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
    tag_start = start_sec if label_start is None else max(0.0, label_start)
    tag_end = end_sec if label_start is None else label_end
    start_tag = f"{int(tag_start // 60):02d}m{int(tag_start % 60):02d}s"
    end_tag = f"{int(tag_end // 60):02d}m{int(tag_end % 60):02d}s" if tag_end is not None else "end"

    if exact_cut:
        ext = f".{audio_format}" if mode == "audio" else ".mp4"
    else:
        ext = source_path.suffix.lower() or (f".{audio_format}" if mode == "audio" else ".mp4")

    base_stem = re.sub(r"\s*\[Clip [^\]]+\]$", "", source_path.stem).strip() or source_path.stem
    final_path = dest_dir / f"{base_stem} [Clip {start_tag}-{end_tag}]{ext}"
    temp_out = dest_dir / f".clipping{ext}"
    await asyncio.to_thread(temp_out.unlink, True)

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]

    if exact_cut:
        # Fast coarse seek before -i, then frame-accurate seek after -i
        coarse_seek = max(0.0, start_sec - 5.0)
        fine_seek = start_sec - coarse_seek
        if coarse_seek > 0:
            cmd.extend(["-ss", f"{coarse_seek:.3f}"])
        cmd.extend(["-i", str(source_path)])
        if fine_seek > 0:
            cmd.extend(["-ss", f"{fine_seek:.3f}"])
        if clip_duration is not None and end_sec is not None:
            cmd.extend(["-t", f"{clip_duration:.3f}"])
        if threads > 0:
            cmd.extend(["-threads", str(threads)])

        if mode == "audio":
            cmd.extend(["-vn", *AUDIO_CODEC_ARGS[audio_format]])
        else:
            cmd.extend(["-map", "0:V:0"])
            if media.has_audio:
                cmd.extend(["-map", "0:a:0?"])
            scale_filter = compute_scale_filter(media.width, media.height, 8640)
            if scale_filter:
                cmd.extend(["-vf", scale_filter])
            cmd.extend(_hevc_encoder_args(22, "fast", threads))
            if media.has_audio:
                cmd.extend(["-c:a", "libopus", "-b:a", "128k", "-ac", "2"])
            cmd.extend(["-movflags", "+faststart"])
    else:
        # Fast stream-copy clip (near-instant, no re-encoding)
        if start_sec > 0:
            cmd.extend(["-ss", f"{start_sec:.3f}"])
        cmd.extend(["-i", str(source_path)])
        if clip_duration is not None and end_sec is not None:
            cmd.extend(["-t", f"{clip_duration:.3f}"])
        if mode == "audio":
            cmd.extend(["-vn", "-c:a", "copy"])
        else:
            cmd.extend(["-map", "0:V:0?", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero"])
            if ext == ".mp4":
                cmd.extend(["-movflags", "+faststart"])

    cmd.append(str(temp_out))
    logger.info("Clipping %s (%s-%s, exact=%s)", source_path.name, start_tag, end_tag, exact_cut)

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
