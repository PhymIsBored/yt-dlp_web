import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.transcoder import (
    MediaProbe,
    _run_ffmpeg_with_progress,
    build_ffmpeg_transcode_command,
    compute_scale_filter,
    ffprobe_media,
    run_hevc_transcode,
)

@pytest.mark.parametrize("w,h,cap,expected", [
    (3840, 2160, 1080, "scale=1920:1080:flags=lanczos"), (3840, 2160, 720, "scale=1280:720:flags=lanczos"),
    (1080, 1920, 1080, None), (1080, 1920, 720, "scale=720:1280:flags=lanczos"),
    (640, 360, 720, None), (641, 361, 720, "scale=640:360"),
    (None, None, 1080, "scale=trunc(oh*a/2)*2:trunc(min(1080\\,ih)/2)*2"),
])
def test_compute_scale_filter_landscape_and_vertical(w, h, cap, expected):
    assert compute_scale_filter(w, h, cap) == expected

@pytest.mark.parametrize("preset,threads,present,absent", [
    ("balanced", 2, {"libx265", "hvc1", "libopus", "128k", "24", "pools=2:log-level=error", "-map", "0:V:0"}, {"-vf"}),
    ("compact", 0, {"libx265", "libopus", "64k", "29", "-vf", "scale=1280:720:flags=lanczos"}, set()),
])
def test_build_ffmpeg_command_hevc_opus(tmp_path, preset, threads, present, absent):
    media = MediaProbe(duration=120.0, width=1920, height=1080, has_audio=True)
    cmd = set(build_ffmpeg_transcode_command(tmp_path / "in.mp4", tmp_path / "out.mp4", preset, media, threads=threads))
    assert present <= cmd and not (absent & cmd)

@pytest.mark.asyncio
async def test_real_hevc_opus_transcode_end_to_end(tmp_path, make_video, ffprobe_json):
    src = make_video(tmp_path / "sample_video.mp4", duration=2, size="1280x720", extra=("-q:v", "2"))
    progress = []
    async def _on_prog(pct, _s, _e):
        progress.append(pct)
    out = await run_hevc_transcode(src, preset="compact", threads=2, on_progress=_on_prog)
    assert out.is_file() and out.name == "sample_video [HEVC-Compact].mp4" and src.is_file() and progress
    by_type = {s["codec_type"]: s for s in ffprobe_json(out)["streams"]}
    assert by_type["video"]["codec_name"] == "hevc" and by_type["video"].get("codec_tag_string") == "hvc1"
    assert by_type["audio"]["codec_name"] == "opus"

@pytest.mark.asyncio
async def test_rotated_vertical_video_dimensions_swapped(tmp_path, make_video, ffprobe_json):
    src = make_video(tmp_path / "rotated.mp4", duration=1, size="640x360", rate=15, audio=False, rotate=90)
    probe = await ffprobe_media(src)
    assert (probe.width, probe.height) == (360, 640)

@pytest.mark.asyncio
async def test_ffprobe_media_missing_binary_returns_empty_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("ffprobe")))
    assert await ffprobe_media(tmp_path / "missing.mp4") == MediaProbe(None, None, None, True)

@pytest.mark.asyncio
async def test_ffmpeg_runner_enforces_timeout_and_cleans_temp(tmp_path: Path):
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
