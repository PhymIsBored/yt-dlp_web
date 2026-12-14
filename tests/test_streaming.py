import io
import zipfile

import pytest
from starlette.requests import Request

from app.streaming import build_content_disposition, parse_byte_range, stream_file_response, stream_zip_stored

@pytest.mark.parametrize("header,expected", [
    ("bytes=0-99", (0, 99)), ("bytes=500-", (500, 999)), ("bytes=-100", (900, 999)),
    ("bytes=1000-1200", None), ("bytes=200-100", None), ("items=0-5", None),
])
def test_parse_byte_range(header, expected):
    assert parse_byte_range(header, 1000) == expected

def test_content_disposition_unicode():
    hdr = build_content_disposition("Ärger mit Ümläuten 🎵.mp4")
    assert "filename*=" in hdr and "UTF-8''" in hdr
    clean = build_content_disposition('bad\r\n"\\name\x00.mp4')
    assert not any(c in clean for c in "\r\n\x00") and "\\" not in clean.split(";")[1]

@pytest.mark.asyncio
async def test_stream_zip_stored_valid_archive(tmp_path):
    specs = [
        ("track1.mp4", "Ümlaut Video.mp4", "Ümlaut Video.mp4", b"A" * 200_000 + b"END1"),
        ("track2.opus", "Audio Track 🎵.opus", "Audio Track 🎵.opus", bytes(range(256)) * 500),
        ("dup.mp4", "Ümlaut Video.mp4", "Ümlaut Video (1).mp4", b"duplicate-name-content"),
    ]
    for disk, _, _, data in specs:
        (tmp_path / disk).write_bytes(data)
    raw_zip = b"".join([c async for c in stream_zip_stored([(tmp_path / d, z) for d, z, _, _ in specs])])
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        assert zf.testzip() is None and zf.namelist() == [exp for _, _, exp, _ in specs]
        assert all(zf.read(exp) == data for _, _, exp, data in specs)

@pytest.mark.asyncio
async def test_stream_file_response_no_counter_leak_if_uniterated(tmp_path):
    (sample := tmp_path / "sample.bin").write_bytes(b"hello world")
    active = []
    async def _finish(_done):
        active.pop()
    req = Request({"type": "http", "method": "GET", "headers": []})
    resp = await stream_file_response(req, sample, "sample.bin", lambda: active.append(1), _finish)
    assert not active
    assert b"".join([c async for c in resp.body_iterator]) == b"hello world" and not active
