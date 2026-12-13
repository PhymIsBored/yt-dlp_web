from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.transcoder import (
    MediaProbe, build_ffmpeg_transcode_command, compute_scale_filter, ffprobe_media, run_hevc_transcode,
)


def test_compute_scale_filter_landscape_and_vertical():
    assert compute_scale_filter(3840, 2160, 1080) == "scale=1920:1080:flags=lanczos"
    assert compute_scale_filter(3840, 2160, 720) == "scale=1280:720:flags=lanczos"
    assert compute_scale_filter(1080, 1920, 1080) is None
    assert compute_scale_filter(1080, 1920, 720) == "scale=720:1280:flags=lanczos"
    assert compute_scale_filter(640, 360, 720) is None
    assert compute_scale_filter(641, 361, 720) == "scale=640:360"


def test_build_ffmpeg_command_hevc_opus(tmp_path: Path):
    media = MediaProbe(duration=120.0, width=1920, height=1080, has_audio=True)
    cmd_bal = build_ffmpeg_transcode_command(tmp_path / "in.mp4", tmp_path / "out.mp4", "balanced", media, threads=2)
    assert {"libx265", "hvc1", "libopus", "128k", "24", "pools=2:log-level=error"} <= set(cmd_bal)
    assert "-vf" not in cmd_bal

    cmd_cmp = build_ffmpeg_transcode_command(tmp_path / "in.mp4", tmp_path / "out.mp4", "compact", media, threads=0)
    assert {"libx265", "libopus", "64k", "29", "-vf", "scale=1280:720:flags=lanczos"} <= set(cmd_cmp)


@pytest.mark.asyncio
async def test_real_hevc_opus_transcode_end_to_end(tmp_path: Path, make_video, ffprobe_json):
    src = make_video(tmp_path / "sample_video.mp4", duration=2, size="1280x720", extra=("-q:v", "2"))
    assert src.is_file()

    progress_updates: list[float | None] = []

    async def _on_prog(pct, _spd, _eta):
        progress_updates.append(pct)

    out_path = await run_hevc_transcode(src, preset="compact", threads=2, on_progress=_on_prog)
    assert out_path.is_file() and out_path.name == "sample_video [HEVC-Compact].mp4"
    assert src.is_file()

    streams = ffprobe_json(out_path)["streams"]
    v_stream = next(s for s in streams if s["codec_type"] == "video")
    a_stream = next(s for s in streams if s["codec_type"] == "audio")
    assert v_stream["codec_name"] == "hevc" and v_stream.get("codec_tag_string") == "hvc1"
    assert a_stream["codec_name"] == "opus"
    assert len(progress_updates) >= 1


@pytest.mark.asyncio
async def test_rotated_vertical_video_dimensions_swapped(tmp_path: Path, make_video, ffprobe_json):
    raw = make_video(tmp_path / "raw.mp4", duration=1, size="640x360", rate=15, audio=False)
    src = tmp_path / "rotated.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-display_rotation", "90",
         "-i", str(raw), "-c", "copy", str(src)],
        check=True,
    )
    probe = await ffprobe_media(src)
    assert probe.width == 360 and probe.height == 640


@pytest.mark.asyncio
async def test_ffprobe_media_missing_binary_returns_empty_probe(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("ffprobe")))
    probe = await ffprobe_media(tmp_path / "missing.mp4")
    assert probe == MediaProbe(duration=None, width=None, height=None, has_audio=True)
