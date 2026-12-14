from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import threading
import time
import zlib
from pathlib import Path
from struct import pack
from typing import AsyncIterator, Awaitable, BinaryIO, Callable
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

logger = logging.getLogger(__name__)

CHUNK_SIZE = 65536
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
ZIP64_LIMIT = 0xFFFFFFFF
StartCallback = Callable[[], None]
FinishCallback = Callable[[bool], Awaitable[None]]

_DOWNLOAD_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


def safe_download_media_type(filename: str) -> str:
    """Return a safe passive media type (video/*, audio/*, application/zip) or application/octet-stream."""
    guessed = (mimetypes.guess_type(filename)[0] or "").lower()
    if guessed.startswith(("video/", "audio/")) or guessed == "application/zip":
        return guessed
    return "application/octet-stream"


def build_content_disposition(filename: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", "", filename)
    fallback = clean.encode("ascii", "ignore").decode("ascii").replace('"', "'").replace("\\", "_").strip() or "download"
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(clean or "download", safe="")}'


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    if file_size <= 0 or not (match := RANGE_RE.match(range_header.strip())):
        return None
    start_s, end_s = match.groups()
    if start_s:
        start, end = int(start_s), min(int(end_s) if end_s else file_size - 1, file_size - 1)
    elif end_s and (suffix := int(end_s)) > 0:
        start, end = max(0, file_size - suffix), file_size - 1
    else:
        return None
    return (start, end) if 0 <= start <= end < file_size else None


class _ThreadSafeAsyncFile:
    """Offloads open/seek/read/close to worker threads with a lock so cancellation never closes during read()."""

    def __init__(self, filepath: Path, start: int = 0) -> None:
        self._filepath = filepath
        self._start = start
        self._lock = threading.Lock()
        self._fh: BinaryIO | None = None
        self._closed = False

    def _open_sync(self) -> None:
        with self._lock:
            if self._closed:
                return
            fh = self._filepath.open("rb")
            try:
                if self._start > 0:
                    fh.seek(self._start)
            except BaseException:
                fh.close()
                raise
            self._fh = fh

    def _read_sync(self, size: int) -> bytes:
        with self._lock:
            if self._closed or self._fh is None:
                return b""
            return self._fh.read(size)

    def _close_sync(self) -> None:
        with self._lock:
            self._closed = True
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None

    async def open(self) -> None:
        await asyncio.to_thread(self._open_sync)

    async def read(self, size: int) -> bytes:
        return await asyncio.to_thread(self._read_sync, size)

    async def close(self) -> None:
        try:
            await asyncio.shield(asyncio.to_thread(self._close_sync))
        except asyncio.CancelledError:
            # Ensure handle still closes in a background thread after any in-flight read finishes
            asyncio.get_running_loop().run_in_executor(None, self._close_sync)
            raise

    def close_soon(self) -> None:
        try:
            asyncio.get_running_loop().run_in_executor(None, self._close_sync)
        except RuntimeError:
            self._close_sync()


async def stream_file_response(
    request: Request,
    filepath: Path,
    download_name: str,
    on_start: StartCallback,
    on_finish: FinishCallback,
) -> Response:
    """Stream a file safely with Range + HEAD support; calls on_finish(completed_full) after transfer ends."""
    file_size = (await asyncio.to_thread(filepath.stat)).st_size
    media_type = safe_download_media_type(download_name)
    base_headers = {
        "Content-Disposition": build_content_disposition(download_name),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        **_DOWNLOAD_SECURITY_HEADERS,
    }

    if request.method == "HEAD":
        return Response(
            status_code=200,
            media_type=media_type,
            headers={**base_headers, "Content-Length": str(file_size)},
        )

    start, end, status_code, headers = 0, file_size - 1, 200, dict(base_headers)
    if range_header := request.headers.get("range"):
        parsed = parse_byte_range(range_header, file_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}", **_DOWNLOAD_SECURITY_HEADERS},
            )
        start, end = parsed
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    content_length = max(0, end - start + 1) if file_size > 0 else 0
    headers["Content-Length"] = str(content_length)
    is_full_download = (status_code == 200) or (file_size > 0 and start == 0 and end == file_size - 1)

    async def _file_iterator() -> AsyncIterator[bytes]:
        completed_all_bytes = False
        started = False
        reader = _ThreadSafeAsyncFile(filepath, start=start)
        try:
            on_start()
            started = True
            await reader.open()
            remaining = content_length
            while remaining > 0:
                chunk = await reader.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
            if remaining == 0:
                completed_all_bytes = True
        except FileNotFoundError:
            logger.warning("Download file vanished during stream start: %s", filepath.name)
            return
        except (asyncio.CancelledError, GeneratorExit):
            reader.close_soon()
            raise
        finally:
            try:
                await reader.close()
            except asyncio.CancelledError:
                pass
            if started:
                await asyncio.shield(on_finish(completed_all_bytes and is_full_download))

    return StreamingResponse(
        _file_iterator(),
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


def _dos_datetime(timestamp: float) -> tuple[int, int]:
    tm = time.localtime(timestamp)
    dos_date = ((max(1980, tm.tm_year) - 1980) << 9) | (tm.tm_mon << 5) | tm.tm_mday
    dos_time = (tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec // 2)
    return dos_time, dos_date


def _sanitize_arcname(raw_name: str, fallback: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", "", raw_name).replace("/", "_").replace("\\", "_").strip()
    if not clean or clean in {".", ".."} or all(ch == "." for ch in clean):
        clean = fallback.replace("/", "_").replace("\\", "_").strip()
    if not clean or clean in {".", ".."} or all(ch == "." for ch in clean):
        clean = "file"
    return clean


def _dedupe_arcnames(items: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    seen: set[str] = set()
    result: list[tuple[Path, str]] = []
    for path, name in items:
        clean = _sanitize_arcname(name, path.name)
        if clean.lower() not in seen:
            seen.add(clean.lower())
            result.append((path, clean))
            continue
        p = Path(clean)
        stem, suffix, counter = p.stem or "file", p.suffix, 1
        while (candidate := f"{stem} ({counter}){suffix}").lower() in seen:
            counter += 1
        seen.add(candidate.lower())
        result.append((path, candidate))
    return result


async def stream_zip_stored(files: list[tuple[Path, str]]) -> AsyncIterator[bytes]:
    """Stream a standard ZIP_STORED archive (with ZIP64 support) using zero temp disk and zero CPU compression."""
    central_directory: list[bytes] = []
    offset = 0

    for filepath, arcname in _dedupe_arcnames(files):
        stat = await asyncio.to_thread(filepath.stat)
        name_bytes = arcname.encode("utf-8")
        dos_time, dos_date = _dos_datetime(stat.st_mtime)
        use_z64, lh_off = stat.st_size >= ZIP64_LIMIT, offset
        version = 45 if (use_z64 or lh_off >= ZIP64_LIMIT) else 20
        lfh_extra, lfh_sz = (pack("<HHQQ", 0x0001, 16, stat.st_size, stat.st_size), ZIP64_LIMIT) if use_z64 else (b"", 0)
        header = (
            pack("<IHHHHHIIIHH", 0x04034B50, version, 0x0808, 0, dos_time, dos_date, 0, lfh_sz, lfh_sz, len(name_bytes), len(lfh_extra))
            + name_bytes
            + lfh_extra
        )
        offset += len(header)
        yield header

        crc = written = 0
        reader = _ThreadSafeAsyncFile(filepath, start=0)
        try:
            await reader.open()
            while data := await reader.read(CHUNK_SIZE):
                crc = zlib.crc32(data, crc) & 0xFFFFFFFF
                written += len(data)
                offset += len(data)
                yield data
        except (asyncio.CancelledError, GeneratorExit):
            reader.close_soon()
            raise
        finally:
            try:
                await reader.close()
            except asyncio.CancelledError:
                pass

        dd = pack("<IIQQ" if use_z64 else "<IIII", 0x08074B50, crc, written, written)
        offset += len(dd)
        yield dd

        z64 = ([written, written] if written >= ZIP64_LIMIT else []) + ([lh_off] if lh_off >= ZIP64_LIMIT else [])
        cd_extra = pack(f"<HH{len(z64)}Q", 0x0001, len(z64) * 8, *z64) if z64 else b""
        cd_ver = 45 if z64 else version
        cd_sz, cd_off = min(written, ZIP64_LIMIT), min(lh_off, ZIP64_LIMIT)
        central_directory.append(
            pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50, cd_ver, cd_ver, 0x0808, 0, dos_time, dos_date,
                crc, cd_sz, cd_sz, len(name_bytes), len(cd_extra), 0, 0, 0, 0, cd_off,
            )
            + name_bytes
            + cd_extra
        )

    cd_blob, cd_start, count = b"".join(central_directory), offset, len(central_directory)
    yield cd_blob
    if count >= 0xFFFF or len(cd_blob) >= ZIP64_LIMIT or cd_start >= ZIP64_LIMIT:
        yield pack(
            "<IQHHIIQQQQIIQI",
            0x06064B50, 44, 45, 45, 0, 0, count, count, len(cd_blob), cd_start,
            0x07064B50, 0, cd_start + len(cd_blob), 1,
        )
    yield pack(
        "<IHHHHIIH",
        0x06054B50, 0, 0, min(count, 0xFFFF), min(count, 0xFFFF),
        min(len(cd_blob), ZIP64_LIMIT), min(cd_start, ZIP64_LIMIT), 0,
    )


async def stream_playlist_zip_response(
    zip_filename: str,
    files: list[tuple[Path, str]],
    on_start: StartCallback,
    on_finish: FinishCallback,
) -> StreamingResponse:
    async def _wrapper() -> AsyncIterator[bytes]:
        completed = False
        started = False
        try:
            on_start()
            started = True
            async for chunk in stream_zip_stored(files):
                yield chunk
            completed = True
        except FileNotFoundError:
            logger.warning("Playlist file vanished while streaming ZIP %s", zip_filename)
            return
        except (asyncio.CancelledError, GeneratorExit):
            raise
        finally:
            if started:
                await asyncio.shield(on_finish(completed))

    return StreamingResponse(
        _wrapper(),
        status_code=200,
        media_type="application/zip",
        headers={
            "Content-Disposition": build_content_disposition(zip_filename),
            "Cache-Control": "no-store",
            **_DOWNLOAD_SECURITY_HEADERS,
        },
    )
