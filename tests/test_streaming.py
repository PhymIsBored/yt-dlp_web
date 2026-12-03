from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from app.streaming import build_content_disposition, parse_byte_range, stream_zip_stored


def test_parse_byte_range():
    assert parse_byte_range("bytes=0-99", 1000) == (0, 99)
    assert parse_byte_range("bytes=500-", 1000) == (500, 999)
    assert parse_byte_range("bytes=-100", 1000) == (900, 999)
    assert parse_byte_range("bytes=1000-1200", 1000) is None
    assert parse_byte_range("bytes=200-100", 1000) is None
    assert parse_byte_range("items=0-5", 1000) is None


def test_content_disposition_unicode():
    hdr = build_content_disposition("Ärger mit Ümläuten 🎵.mp4")
    assert 'filename*=' in hdr
    assert "UTF-8''" in hdr


@pytest.mark.asyncio
async def test_stream_zip_stored_valid_archive(tmp_path: Path):
    f1 = tmp_path / "track1.mp4"
    f2 = tmp_path / "track2.opus"
    f3 = tmp_path / "dup.mp4"
    payload1 = b"A" * 200_000 + b"END1"
    payload2 = bytes(range(256)) * 500
    payload3 = b"duplicate-name-content"
    f1.write_bytes(payload1)
    f2.write_bytes(payload2)
    f3.write_bytes(payload3)

    chunks = []
    async for chunk in stream_zip_stored(
        [
            (f1, "Ümlaut Video.mp4"),
            (f2, "Audio Track 🎵.opus"),
            (f3, "Ümlaut Video.mp4"),  # duplicate name should auto-deduplicate
        ]
    ):
        chunks.append(chunk)

    raw_zip = b"".join(chunks)
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert names == ["Ümlaut Video.mp4", "Audio Track 🎵.opus", "Ümlaut Video (1).mp4"]
        assert zf.read("Ümlaut Video.mp4") == payload1
        assert zf.read("Audio Track 🎵.opus") == payload2
        assert zf.read("Ümlaut Video (1).mp4") == payload3
