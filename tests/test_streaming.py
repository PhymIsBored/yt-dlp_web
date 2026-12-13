from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from starlette.requests import Request

from app.streaming import build_content_disposition, parse_byte_range, stream_file_response, stream_zip_stored


def test_parse_byte_range():
    for header, expected in (
        ("bytes=0-99", (0, 99)), ("bytes=500-", (500, 999)), ("bytes=-100", (900, 999)),
        ("bytes=1000-1200", None), ("bytes=200-100", None), ("items=0-5", None),
    ):
        assert parse_byte_range(header, 1000) == expected


def test_content_disposition_unicode():
    hdr = build_content_disposition("Ärger mit Ümläuten 🎵.mp4")
    assert "filename*=" in hdr and "UTF-8''" in hdr

    sanitized = build_content_disposition('bad\r\n"\\name\x00.mp4')
    assert "\r" not in sanitized and "\n" not in sanitized and "\x00" not in sanitized
    assert "\\" not in sanitized.split(";")[1]


@pytest.mark.asyncio
async def test_stream_zip_stored_valid_archive(tmp_path: Path):
    specs = [
        ("track1.mp4", "Ümlaut Video.mp4", "Ümlaut Video.mp4", b"A" * 200_000 + b"END1"),
        ("track2.opus", "Audio Track 🎵.opus", "Audio Track 🎵.opus", bytes(range(256)) * 500),
        ("dup.mp4", "Ümlaut Video.mp4", "Ümlaut Video (1).mp4", b"duplicate-name-content"),
    ]
    for disk_name, _, _, data in specs:
        (tmp_path / disk_name).write_bytes(data)

    items = [(tmp_path / disk_name, zip_name) for disk_name, zip_name, _, _ in specs]
    raw_zip = b"".join([chunk async for chunk in stream_zip_stored(items)])
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        assert zf.testzip() is None
        assert zf.namelist() == [expected for _, _, expected, _ in specs]
        for _, _, expected, data in specs:
            assert zf.read(expected) == data


@pytest.mark.asyncio
async def test_stream_file_response_no_counter_leak_if_uniterated(tmp_path: Path):
    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"hello world")
    active = 0

    def _start() -> None:
        nonlocal active
        active += 1

    async def _finish(_done: bool) -> None:
        nonlocal active
        active -= 1

    req = Request({"type": "http", "method": "GET", "headers": []})
    resp = await stream_file_response(req, sample, "sample.bin", _start, _finish)
    assert active == 0
    assert b"".join([chunk async for chunk in resp.body_iterator]) == b"hello world"
    assert active == 0
