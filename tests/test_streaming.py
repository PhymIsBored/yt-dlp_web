import asyncio
import io
import threading
import time
import zipfile
from pathlib import Path

import pytest
from starlette.requests import Request

import app.streaming as streaming_mod
from app.streaming import (
    _dedupe_arcnames,
    build_content_disposition,
    parse_byte_range,
    safe_download_media_type,
    stream_file_response,
    stream_zip_stored,
)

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

def test_dedupe_arcnames_collision_and_dots(tmp_path: Path):
    p = tmp_path / "dummy.mp4"
    items = [
        (p, "foo.mp4"),
        (p, "foo.mp4"),
        (p, "foo (1).mp4"),
        (p, ".."),
        (p, "."),
    ]
    out_names = [name for _, name in _dedupe_arcnames(items)]
    assert len(set(n.lower() for n in out_names)) == len(out_names), out_names
    assert ".." not in out_names and "." not in out_names

@pytest.mark.asyncio
async def test_safe_download_media_type_and_stream_cancel_thread_safety(tmp_path: Path):
    assert safe_download_media_type("evil.html") == "application/octet-stream"
    assert safe_download_media_type("evil.svg") == "application/octet-stream"
    assert safe_download_media_type("evil.xml") == "application/octet-stream"
    assert safe_download_media_type("clip.mp4") == "video/mp4"
    assert safe_download_media_type("song.mp3") == "audio/mpeg"

    # Large file cancelled mid-stream must close cleanly without reentrant close errors or transfer leaks
    f = tmp_path / "large.mp4"
    f.write_bytes(b"Z" * (512 * 1024))
    active = 0
    finished_flags: list[bool] = []

    def _start() -> None:
        nonlocal active
        active += 1

    async def _finish(done: bool) -> None:
        nonlocal active
        active -= 1
        finished_flags.append(done)

    req = Request({"type": "http", "method": "GET", "headers": []})
    resp = await stream_file_response(req, f, "large.mp4", _start, _finish)
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in resp.headers["content-security-policy"]

    # 1. Client disconnect mid-stream (Starlette closes iterator via aclose())
    it = resp.body_iterator
    try:
        async for _chunk in it:
            break
    finally:
        await it.aclose()

    assert active == 0
    assert finished_flags == [False]

    # 2. Task cancelled while worker thread is blocked inside fh.read() (verifies no reentrant close error)
    read_entered = threading.Event()
    orig_read_sync = streaming_mod._ThreadSafeAsyncFile._read_sync

    def _slow_read_sync(self, size: int) -> bytes:
        read_entered.set()
        time.sleep(0.15)
        return orig_read_sync(self, size)

    streaming_mod._ThreadSafeAsyncFile._read_sync = _slow_read_sync  # type: ignore[method-assign]
    try:
        resp2 = await stream_file_response(req, f, "large.mp4", _start, _finish)

        async def _stream_task() -> None:
            async for _chunk in resp2.body_iterator:
                pass

        task = asyncio.create_task(_stream_task())
        while not read_entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Allow background thread close to complete cleanly without errors
        await asyncio.sleep(0.25)
    finally:
        streaming_mod._ThreadSafeAsyncFile._read_sync = orig_read_sync  # type: ignore[method-assign]

    assert active == 0
    assert finished_flags == [False, False]
