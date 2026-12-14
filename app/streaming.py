from __future__ import annotations

import asyncio
import mimetypes
import re
import time
import zlib
from pathlib import Path
from struct import pack
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

CHUNK_SIZE, ZIP64_LIMIT = 65536, 0xFFFFFFFF
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
StartCallback = Callable[[], None]
FinishCallback = Callable[[bool], Awaitable[None]]

def build_content_disposition(filename: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", "", filename)
    fallback = clean.encode("ascii", "ignore").decode().replace('"', "'").replace("\\", "_").strip() or "download"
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

async def _tracked_stream(
    chunks: AsyncIterator[bytes], on_start: StartCallback, on_finish: FinishCallback,
    *, complete_check: Callable[[], bool] = lambda: True,
) -> AsyncIterator[bytes]:
    completed = started = False
    try:
        on_start()
        started = True
        async for chunk in chunks:
            yield chunk
        completed = complete_check()
    finally:
        try:
            await chunks.aclose()  # type: ignore[attr-defined]
        finally:
            if started:
                await on_finish(completed)

async def stream_file_response(
    request: Request, filepath: Path, download_name: str, on_start: StartCallback, on_finish: FinishCallback
) -> Response:
    size, media_type = filepath.stat().st_size, mimetypes.guess_type(download_name)[0] or "application/octet-stream"
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store",
               "Content-Disposition": build_content_disposition(download_name)}
    if request.method == "HEAD":
        return Response(status_code=200, media_type=media_type, headers={**headers, "Content-Length": str(size)})
    start, end, status_code = 0, size - 1, 200
    if range_header := request.headers.get("range"):
        if (parsed := parse_byte_range(range_header, size)) is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        start, end, status_code = *parsed, 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    rem = max(0, end - start + 1)
    headers["Content-Length"] = str(rem)
    async def _read_range() -> AsyncIterator[bytes]:
        nonlocal rem
        with filepath.open("rb") as fh:
            fh.seek(start)
            while rem > 0 and (chunk := await asyncio.to_thread(fh.read, min(CHUNK_SIZE, rem))):
                rem -= len(chunk)
                yield chunk
    stream = _tracked_stream(_read_range(), on_start, on_finish, complete_check=lambda: rem == 0 and end == size - 1)
    return StreamingResponse(stream, status_code=status_code, media_type=media_type, headers=headers)

async def stream_zip_stored(files: list[tuple[Path, str]]) -> AsyncIterator[bytes]:
    central_dir, seen, offset = [], {}, 0
    for filepath, raw_name in files:
        clean = raw_name.replace("/", "_").replace("\\", "_").strip() or filepath.name
        if count := seen.get(key := clean.lower(), 0):
            clean = f"{Path(clean).stem} ({count}){Path(clean).suffix}"
        seen[key] = count + 1
        stat, name_bytes = filepath.stat(), clean.encode("utf-8")
        tm = time.localtime(stat.st_mtime)
        dos_time = (tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec // 2)
        dos_date = ((max(1980, tm.tm_year) - 1980) << 9) | (tm.tm_mon << 5) | tm.tm_mday
        use_z64, lh_off = stat.st_size >= ZIP64_LIMIT, offset
        version = 45 if use_z64 or lh_off >= ZIP64_LIMIT else 20
        lfh_extra, lfh_sz = (pack("<HHQQ", 1, 16, stat.st_size, stat.st_size), ZIP64_LIMIT) if use_z64 else (b"", 0)
        header = pack("<IHHHHHIIIHH", 0x04034B50, version, 0x0808, 0, dos_time, dos_date,
                      0, lfh_sz, lfh_sz, len(name_bytes), len(lfh_extra)) + name_bytes + lfh_extra
        offset += len(header)
        yield header
        crc = written = 0
        with filepath.open("rb") as fh:
            while data := await asyncio.to_thread(fh.read, CHUNK_SIZE):
                crc = zlib.crc32(data, crc) & 0xFFFFFFFF
                written += len(data)
                yield data
        dd = pack("<IIQQ" if use_z64 else "<IIII", 0x08074B50, crc, written, written)
        offset += written + len(dd)
        yield dd
        z64 = ([written, written] if written >= ZIP64_LIMIT else []) + ([lh_off] if lh_off >= ZIP64_LIMIT else [])
        cd_extra = pack(f"<HH{len(z64)}Q", 1, len(z64) * 8, *z64) if z64 else b""
        cd_ver, cd_sz, cd_off = 45 if z64 else version, min(written, ZIP64_LIMIT), min(lh_off, ZIP64_LIMIT)
        central_dir.append(pack("<IHHHHHHIIIHHHHHII", 0x02014B50, cd_ver, cd_ver, 0x0808, 0, dos_time, dos_date,
            crc, cd_sz, cd_sz, len(name_bytes), len(cd_extra), 0, 0, 0, 0, cd_off) + name_bytes + cd_extra)
    cd_blob, cd_start, count = b"".join(central_dir), offset, len(central_dir)
    yield cd_blob
    if count >= 0xFFFF or len(cd_blob) >= ZIP64_LIMIT or cd_start >= ZIP64_LIMIT:
        yield pack("<IQHHIIQQQQIIQI", 0x06064B50, 44, 45, 45, 0, 0, count, count, len(cd_blob), cd_start,
                   0x07064B50, 0, cd_start + len(cd_blob), 1)
    yield pack("<IHHHHIIH", 0x06054B50, 0, 0, min(count, 0xFFFF), min(count, 0xFFFF),
               min(len(cd_blob), ZIP64_LIMIT), min(cd_start, ZIP64_LIMIT), 0)

async def stream_playlist_zip_response(
    zip_filename: str, files: list[tuple[Path, str]], on_start: StartCallback, on_finish: FinishCallback
) -> StreamingResponse:
    headers = {"Content-Disposition": build_content_disposition(zip_filename), "Cache-Control": "no-store"}
    stream = _tracked_stream(stream_zip_stored(files), on_start, on_finish)
    return StreamingResponse(stream, status_code=200, media_type="application/zip", headers=headers)
