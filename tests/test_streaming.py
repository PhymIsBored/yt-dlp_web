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

    sanitized = build_content_disposition('bad\r\n"\\name\x00.mp4')
    assert "\r" not in sanitized and "\n" not in sanitized and "\x00" not in sanitized
    assert "\\" not in sanitized.split(";")[1]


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


@pytest.mark.asyncio
async def test_stream_file_response_no_counter_leak_if_uniterated(tmp_path: Path):
    from starlette.requests import Request
    from app.streaming import stream_file_response

    f = tmp_path / "sample.bin"
    f.write_bytes(b"hello world")
    active = 0

    def _start() -> None:
        nonlocal active
        active += 1

    async def _finish(_done: bool) -> None:
        nonlocal active
        active -= 1

    req = Request({"type": "http", "method": "GET", "headers": []})
    resp = await stream_file_response(req, f, "sample.bin", _start, _finish)
    # Before iterating the response body, active_transfers must remain 0 (no leak if client drops early)
    assert active == 0
    chunks = [chunk async for chunk in resp.body_iterator]
    assert b"".join(chunks) == b"hello world"
    assert active == 0


def test_dedupe_arcnames_collision_and_dots(tmp_path: Path):
    from app.streaming import _dedupe_arcnames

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
    import asyncio
    from starlette.requests import Request
    from app.streaming import safe_download_media_type, stream_file_response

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
    import threading
    import time
    import app.streaming as streaming_mod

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
