from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from app.transcoder import (
    MediaProbe,
    build_ffmpeg_transcode_command,
    compute_scale_filter,
    run_hevc_transcode,
)


def test_compute_scale_filter_landscape_and_vertical():
    # 4K landscape -> 1080p Balanced
    assert compute_scale_filter(3840, 2160, 1080) == "scale=1920:1080:flags=lanczos"
    # 4K landscape -> 720p Compact
    assert compute_scale_filter(3840, 2160, 720) == "scale=1280:720:flags=lanczos"
    # Vertical 1080x1920 Shorts: short side is 1080 -> no downscale for Balanced!
    assert compute_scale_filter(1080, 1920, 1080) is None
    # Vertical 1080x1920 Shorts -> 720x1280 for Compact!
    assert compute_scale_filter(1080, 1920, 720) == "scale=720:1280:flags=lanczos"
    # Already smaller -> no upscaling
    assert compute_scale_filter(640, 360, 720) is None
    # Odd dimensions -> forced even
    assert compute_scale_filter(641, 361, 720) == "scale=640:360"
    # Unknown dimensions -> enforces even height as well as width
    assert compute_scale_filter(None, None, 1080) == "scale=trunc(oh*a/2)*2:trunc(min(1080\\,ih)/2)*2"


def test_build_ffmpeg_command_hevc_opus(tmp_path: Path):
    media = MediaProbe(duration=120.0, width=1920, height=1080, has_audio=True)
    cmd_bal = build_ffmpeg_transcode_command(tmp_path / "in.mp4", tmp_path / "out.mp4", "balanced", media, threads=2)
    assert "libx265" in cmd_bal
    assert "hvc1" in cmd_bal
    assert "libopus" in cmd_bal
    assert "128k" in cmd_bal
    assert "24" in cmd_bal
    assert "pools=2:log-level=error" in cmd_bal
    assert "-map" in cmd_bal and "0:V:0" in cmd_bal  # excludes attached cover art streams
    assert "-vf" not in cmd_bal  # already 1080p

    cmd_cmp = build_ffmpeg_transcode_command(tmp_path / "in.mp4", tmp_path / "out.mp4", "compact", media, threads=0)
    assert "libx265" in cmd_cmp
    assert "libopus" in cmd_cmp
    assert "64k" in cmd_cmp
    assert "29" in cmd_cmp
    assert "-vf" in cmd_cmp and "scale=1280:720:flags=lanczos" in cmd_cmp


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not installed")
async def test_real_hevc_opus_transcode_end_to_end(tmp_path: Path):
    src = tmp_path / "sample_video.mp4"
    # Generate a 2-second 1280x720 H.264 + AAC test video
    gen = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=2:size=1280x720:rate=24",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:v",
        "mpeg4",
        "-q:v",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(src),
    )
    assert await gen.wait() == 0
    assert src.is_file()

    progress_updates: list[float | None] = []

    async def _on_prog(pct, spd, eta):
        progress_updates.append(pct)

    out_path = await run_hevc_transcode(src, preset="compact", threads=2, on_progress=_on_prog)
    assert out_path.is_file()
    assert out_path.name == "sample_video [HEVC-Compact].mp4"
    assert src.is_file()  # original preserved until dismissed/reloaded for re-download or re-transcode

    # Verify codecs with ffprobe
    probe = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        str(out_path),
        stdout=asyncio.subprocess.PIPE,
    )
    stdout_b, _ = await probe.communicate()
    assert probe.returncode == 0
    streams = json.loads(stdout_b.decode("utf-8"))["streams"]
    v_stream = next(s for s in streams if s["codec_type"] == "video")
    a_stream = next(s for s in streams if s["codec_type"] == "audio")
    assert v_stream["codec_name"] == "hevc"
    assert v_stream.get("codec_tag_string") == "hvc1"
    assert a_stream["codec_name"] == "opus"
    assert len(progress_updates) >= 1


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not installed")
async def test_rotated_vertical_video_dimensions_swapped(tmp_path: Path):
    from app.transcoder import ffprobe_media

    raw = tmp_path / "raw.mp4"
    src = tmp_path / "rotated.mp4"
    gen = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=duration=1:size=640x360:rate=15",
        "-c:v", "mpeg4",
        str(raw),
    )
    assert await gen.wait() == 0
    rot = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-display_rotation", "90", "-i", str(raw), "-c", "copy",
        str(src),
    )
    assert await rot.wait() == 0
    probe = await ffprobe_media(src)
    assert probe.width == 360 and probe.height == 640


@pytest.mark.asyncio
async def test_ffprobe_media_missing_binary_returns_empty_probe(tmp_path: Path, monkeypatch):
    from app.transcoder import ffprobe_media

    async def _raise_not_found(*_args, **_kwargs):
        raise FileNotFoundError("ffprobe not found")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _raise_not_found)
    probe = await ffprobe_media(tmp_path / "missing.mp4")
    assert probe == MediaProbe(duration=None, width=None, height=None, has_audio=True)


@pytest.mark.asyncio
async def test_ffmpeg_runner_enforces_timeout_and_cleans_temp(tmp_path: Path):
    import sys
    from app.transcoder import _run_ffmpeg_with_progress

    temp_out = tmp_path / ".transcoding-test.mp4"
    temp_out.write_bytes(b"partial")
    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    with pytest.raises(RuntimeError, match="timed out"):
        await _run_ffmpeg_with_progress(
            cmd,
            temp_out,
            total_duration=10.0,
            error_label="ffmpeg transcode",
            timeout_seconds=0.3,
        )
    assert not temp_out.exists()
