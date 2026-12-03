from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Literal

logger = logging.getLogger(__name__)

PresetName = Literal["balanced", "compact"]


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
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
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
        if codec_type == "video" and width is None:
            w = stream.get("width")
            h = stream.get("height")
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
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


def compute_scale_filter(width: int | None, height: int | None, max_short_side: int) -> str | None:
    """Compute an even-dimension ffmpeg scale filter capping the short side without upscaling."""
    if not width or not height:
        # Unknown dimensions: cap height conservatively and enforce even dimensions
        return f"scale=trunc(oh*a/2)*2:min({max_short_side}\\,ih)"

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
        "0:v:0",
    ]
    if media.has_audio:
        cmd.extend(["-map", "0:a:0?"])

    if threads > 0:
        cmd.extend(["-threads", str(threads)])

    scale_filter = compute_scale_filter(media.width, media.height, spec.max_short_side)
    if scale_filter:
        cmd.extend(["-vf", scale_filter])

    x265_params = "log-level=error"
    if threads > 0:
        x265_params = f"pools={threads}:log-level=error"

    cmd.extend(
        [
            "-c:v",
            "libx265",
            "-preset",
            spec.ffmpeg_preset,
            "-crf",
            str(spec.crf),
            "-pix_fmt",
            "yuv420p",
            "-tag:v",
            "hvc1",
            "-x265-params",
            x265_params,
        ]
    )

    if media.has_audio:
        cmd.extend(
            [
                "-c:a",
                "libopus",
                "-b:a",
                spec.opus_bitrate,
                "-ac",
                "2",
            ]
        )

    cmd.extend(
        [
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(output_path),
        ]
    )
    return cmd


async def run_hevc_transcode(
    input_path: Path,
    preset: PresetName,
    threads: int = 0,
    on_progress: Callable[[float | None, str | None, float | None], Awaitable[None]] | None = None,
    on_process_started: Callable[[asyncio.subprocess.Process], None] | None = None,
) -> Path:
    """Transcode input_path into an HEVC + Opus MP4 temp file, then atomically replace original on success."""
    spec = PRESETS[preset]
    media = await ffprobe_media(input_path)

    directory = input_path.parent
    temp_out = directory / f".transcoding-{preset}.mp4"
    temp_out.unlink(missing_ok=True)

    # Strip any prior [HEVC-...] tag if user re-transcodes from Balanced -> Compact
    stem = input_path.stem
    for p in PRESETS.values():
        tag = f" [{p.suffix}]"
        if stem.endswith(tag):
            stem = stem[: -len(tag)]
    final_name = f"{stem} [{spec.suffix}].mp4"
    final_path = directory / final_name

    cmd = build_ffmpeg_transcode_command(input_path, temp_out, preset, media, threads=threads)
    logger.info("Starting HEVC transcode (%s) on %s", preset, input_path.name)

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

    try:
        assert proc.stdout is not None
        out_time_us: int | None = None
        speed_str: str | None = None
        last_emit = 0.0

        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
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
                if val == "end" or now - last_emit >= 0.35:
                    last_emit = now
                    pct: float | None = None
                    eta: float | None = None
                    if media.duration and out_time_us is not None and out_time_us >= 0:
                        elapsed_media = out_time_us / 1_000_000.0
                        pct = min(99.9 if val != "end" else 100.0, round(elapsed_media * 100.0 / media.duration, 1))
                        if speed_str and speed_str.endswith("x"):
                            try:
                                spd = float(speed_str[:-1])
                                if spd > 0:
                                    eta = max(0.0, (media.duration - elapsed_media) / spd)
                            except ValueError:
                                pass
                    if on_progress:
                        await on_progress(pct, speed_str, eta)

        rc = await proc.wait()
        await stderr_task

        if rc != 0:
            err_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(err_text or f"ffmpeg transcode failed with exit code {rc}")

        if not temp_out.is_file() or temp_out.stat().st_size == 0:
            raise RuntimeError("Transcode finished without producing a valid video file.")

        os.replace(temp_out, final_path)
        if final_path != input_path:
            input_path.unlink(missing_ok=True)
        return final_path

    except BaseException:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        stderr_task.cancel()
        temp_out.unlink(missing_ok=True)
        raise
