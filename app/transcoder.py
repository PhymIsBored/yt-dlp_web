from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
from asyncio import to_thread
from asyncio.subprocess import PIPE
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple

from app.config import (
    cancel_tasks,
    check,
    iter_lines,
    parse_positive_float,
    read_stream_capped,
    run_subprocess,
    terminate_process_group,
)

PresetName = Literal["balanced", "compact"]
FFMPEG_QUIET = ("ffmpeg", "-y", "-hide_banner", "-loglevel", "error")
_FFMPEG_BASE = (*FFMPEG_QUIET, "-progress", "pipe:1", "-nostats")
_CLIP_TAG_RE = re.compile(r"\s*\[Clip [^\]]+\]$")
AUDIO_CODEC_ARGS = {
    "mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
    "m4a": ["-c:a", "aac", "-b:a", "192k"],
    "opus": ["-c:a", "libopus", "-b:a", "128k"],
}
PresetSpec = NamedTuple("PresetSpec", [("crf", int), ("max_short_side", int), ("opus_bitrate", str), ("suffix", str)])
PRESETS: dict[PresetName, PresetSpec] = {
    "balanced": PresetSpec(24, 1080, "128k", "HEVC-Balanced"),
    "compact": PresetSpec(29, 720, "64k", "HEVC-Compact"),
}


@dataclass
class MediaProbe:
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    has_audio: bool = True


def strip_clip_tag(text: str) -> str:
    return _CLIP_TAG_RE.sub("", text).strip() or text


def _rotation(st: dict) -> int | None:
    cands = [
        s["rotation"] for s in (st.get("side_data_list") or ()) if isinstance(s, dict) and s.get("rotation") is not None
    ]
    if (tag := (st.get("tags") or {}).get("rotate")) is not None:
        cands.append(tag)
    for raw in cands:
        with suppress(TypeError, ValueError):
            return int(round(float(raw)))
    return None


async def ffprobe_media(filepath: Path) -> MediaProbe:
    try:
        rc, out, _ = await run_subprocess(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(filepath)],
            30,
            max_stdout=4 * 1024 * 1024,
            max_stderr=128 * 1024,
            strict_stdout=True,
        )
        data = json.loads(out) if rc == 0 else None
    except (OSError, TimeoutError, RuntimeError, ValueError):
        return MediaProbe()
    if not isinstance(data, dict):
        return MediaProbe()
    dur = parse_positive_float((data.get("format") or {}).get("duration"), allow_str=True)
    w_out = None
    h_out = None
    has_audio = False
    for st in data.get("streams") or ():
        if st.get("codec_type") == "video" and not (st.get("disposition") or {}).get("attached_pic") and w_out is None:
            w, h = st.get("width"), st.get("height")
            if all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in (w, h)):
                rot = _rotation(st)
                w_out, h_out = (h, w) if rot is not None and abs(rot) % 180 == 90 else (w, h)
            dur = dur if dur is not None else parse_positive_float(st.get("duration"), allow_str=True)
        elif st.get("codec_type") == "audio":
            has_audio = True
    return MediaProbe(dur, w_out, h_out, has_audio)


def compute_scale_filter(width: int | None, height: int | None, max_short_side: int) -> str | None:
    if not width or not height:
        return f"scale=trunc(oh*a/2)*2:trunc(min({max_short_side}\\,ih)/2)*2"
    if (short := min(width, height)) <= max_short_side:
        return None if width % 2 == 0 and height % 2 == 0 else f"scale={max(2, width & ~1)}:{max(2, height & ~1)}"
    r = max_short_side / float(short)
    return f"scale={max(2, int(round(width * r)) & ~1)}:{max(2, int(round(height * r)) & ~1)}:flags=lanczos"


def _hevc_args(media: MediaProbe, crf: int, cap: int, opus_br: str, threads: int) -> list[str]:
    sc = compute_scale_filter(media.width, media.height, cap)
    return [
        "-map",
        "0:V:0",
        *(("-map", "0:a:0?") if media.has_audio else ()),
        *(("-threads", str(threads)) if threads > 0 else ()),
        *(("-vf", sc) if sc else ()),
        "-c:v",
        "libx265",
        "-preset",
        "fast",
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-tag:v",
        "hvc1",
        "-x265-params",
        f"pools={threads}:log-level=error" if threads > 0 else "log-level=error",
        *(("-c:a", "libopus", "-b:a", opus_br, "-ac", "2") if media.has_audio else ()),
        "-movflags",
        "+faststart",
    ]


def build_ffmpeg_transcode_command(
    input_path: Path, output_path: Path, preset: PresetName, media: MediaProbe, threads: int = 0
) -> list[str]:
    s = PRESETS[preset]
    return [
        *_FFMPEG_BASE,
        "-i",
        str(input_path),
        *_hevc_args(media, s.crf, s.max_short_side, s.opus_bitrate, threads),
        "-f",
        "mp4",
        str(output_path),
    ]


async def _run_ffmpeg_with_progress(
    cmd: list[str],
    temp_out: Path,
    total_duration: float | None,
    *,
    emit_interval: float = 0.35,
    compute_eta: bool = False,
    error_label: str = "ffmpeg",
    timeout_seconds: float | None = 7200.0,
    on_progress=None,
    on_process_started=None,
) -> None:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=PIPE, stderr=PIPE, start_new_session=True)
    if on_process_started:
        on_process_started(proc)
    stderr_task = asyncio.create_task(read_stream_capped(proc.stderr, 256 * 1024))  # type: ignore[arg-type]
    try:
        async with asyncio.timeout(timeout_seconds if timeout_seconds and timeout_seconds > 0 else None):
            out_us = None
            speed = None
            last_emit = 0.0
            async for line in iter_lines(proc.stdout):  # type: ignore[arg-type]
                key, sep, val = line.partition("=")
                if not sep:
                    continue
                if key == "out_time_us":
                    with suppress(ValueError):
                        out_us = int(val)
                elif key == "speed" and (cleaned := val.strip()) and cleaned != "N/A":
                    speed = cleaned
                elif key == "progress" and (val == "end" or time.monotonic() - last_emit >= emit_interval):
                    last_emit = time.monotonic()
                    pct = None
                    eta = None
                    if total_duration and out_us is not None and out_us >= 0:
                        elapsed = out_us / 1_000_000.0
                        pct = min(100.0 if val == "end" else 99.9, round(elapsed * 100.0 / total_duration, 1))
                        if (
                            compute_eta
                            and speed
                            and speed.endswith("x")
                            and (spd := parse_positive_float(speed[:-1], allow_str=True))
                        ):
                            eta = max(0.0, (total_duration - elapsed) / spd)
                    if on_progress:
                        await on_progress(pct, speed, eta)
            rc, err_b = await proc.wait(), await stderr_task
        check(
            rc == 0,
            err_b.decode("utf-8", "replace").strip() or f"{error_label} failed with exit code {rc}",
            RuntimeError,
        )
        check(
            await to_thread(lambda: temp_out.is_file() and temp_out.stat().st_size > 0),
            f"{error_label} finished without producing a valid media file.",
            RuntimeError,
        )
    except BaseException as exc:
        if proc.returncode is None:
            await terminate_process_group(proc, signal.SIGTERM, 3.0)
        await cancel_tasks(stderr_task)
        await to_thread(temp_out.unlink, True)
        if isinstance(exc, TimeoutError):
            raise RuntimeError(f"{error_label} timed out after {int(timeout_seconds or 0)}s.") from exc
        raise


async def run_hevc_transcode(
    input_path: Path,
    preset: PresetName,
    threads: int = 0,
    timeout_seconds: float | None = 7200.0,
    on_progress=None,
    on_process_started=None,
) -> Path:
    spec = PRESETS[preset]
    media = await ffprobe_media(input_path)
    stem = input_path.stem
    for p in PRESETS.values():
        stem = stem.removesuffix(f" [{p.suffix}]")
    final_p, tmp = input_path.parent / f"{stem} [{spec.suffix}].mp4", input_path.parent / f".transcoding-{preset}.mp4"
    await to_thread(tmp.unlink, True)
    await _run_ffmpeg_with_progress(
        build_ffmpeg_transcode_command(input_path, tmp, preset, media, threads),
        tmp,
        media.duration,
        compute_eta=True,
        error_label="ffmpeg transcode",
        timeout_seconds=timeout_seconds,
        on_progress=on_progress,
        on_process_started=on_process_started,
    )
    await to_thread(os.replace, tmp, final_p)
    return final_p


async def run_local_clip(
    src: Path,
    dest_dir: Path,
    cs: float | None,
    ce: float | None,
    exact: bool = False,
    mode: Literal["video", "audio"] = "video",
    afmt: Literal["mp3", "m4a", "opus"] = "opus",
    threads: int = 0,
    timeout_seconds: float | None = 1800.0,
    on_progress=None,
    on_process_started=None,
    lbl_s: float | None = None,
    lbl_e: float | None = None,
) -> tuple[Path, float | None]:
    media, s0 = await ffprobe_media(src), max(0.0, cs or 0.0)
    check(
        media.duration is None or s0 < media.duration,
        f"Clip start ({s0:.1f}s) exceeds media duration ({media.duration or 0:.1f}s).",
    )
    e0 = min(ce, media.duration) if ce is not None and media.duration is not None else ce
    check(e0 is None or e0 > s0, "Clip end time must be greater than start time.")
    cdur = (e0 - s0) if e0 is not None else (max(0.1, media.duration - s0) if media.duration is not None else None)
    await to_thread(dest_dir.mkdir, parents=True, exist_ok=True)

    def ft(sec: float | None) -> str:
        return "end" if sec is None else f"{int(sec // 60):02d}m{int(sec % 60):02d}s"

    ts, te = (s0, e0) if lbl_s is None else (max(0.0, lbl_s), lbl_e)
    dext = f".{afmt}" if mode == "audio" else ".mp4"
    ext = dext if exact else (src.suffix.lower() or dext)
    final_p, tmp = dest_dir / f"{strip_clip_tag(src.stem)} [Clip {ft(ts)}-{ft(te)}]{ext}", dest_dir / f".clipping{ext}"
    await to_thread(tmp.unlink, True)
    pre, fine = (max(0.0, s0 - 5.0), s0 - max(0.0, s0 - 5.0)) if exact else (s0, 0.0)
    if mode == "audio":
        enc = [
            *(("-threads", str(threads)) if exact and threads > 0 else ()),
            "-vn",
            *(AUDIO_CODEC_ARGS[afmt] if exact else ("-c:a", "copy")),
        ]
    elif exact:
        enc = _hevc_args(media, 22, 8640, "128k", threads)
    else:
        enc = [
            "-map",
            "0:V:0?",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            *(("-movflags", "+faststart") if ext == ".mp4" else ()),
        ]
    cmd = [
        *_FFMPEG_BASE,
        *(("-ss", f"{pre:.3f}") if pre > 0 else ()),
        "-i",
        str(src),
        *(("-ss", f"{fine:.3f}") if fine > 0 else ()),
        *(("-t", f"{cdur:.3f}") if cdur is not None and e0 is not None else ()),
        *enc,
        str(tmp),
    ]
    await _run_ffmpeg_with_progress(
        cmd,
        tmp,
        cdur,
        emit_interval=0.3,
        error_label="ffmpeg clip",
        timeout_seconds=timeout_seconds,
        on_progress=on_progress,
        on_process_started=on_process_started,
    )
    await to_thread(os.replace, tmp, final_p)
    return final_p, (await ffprobe_media(final_p)).duration or cdur
