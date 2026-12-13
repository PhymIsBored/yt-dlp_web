from __future__ import annotations

import asyncio
import mimetypes
import re
import struct
import time
import zlib
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

CHUNK_SIZE = 65536
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
ZIP64_LIMIT = 0xFFFFFFFF

StartCallback = Callable[[], None]
FinishCallback = Callable[[bool], Awaitable[None]]


def build_content_disposition(filename: str) -> str:
    clean_name = re.sub(r"[\x00-\x1f\x7f]+", "", filename)
    ascii_fallback = (
        clean_name.encode("ascii", "ignore").decode("ascii").replace('"', "'").replace("\\", "_").strip()
        or "download"
    )
    encoded = quote(clean_name or "download", safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    match = RANGE_RE.match(range_header.strip())
    if not match or file_size <= 0:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None
    if start_s:
        start, end = int(start_s), int(end_s) if end_s else file_size - 1
    else:
        suffix_len = int(end_s)
        if suffix_len <= 0:
            return None
        start, end = max(0, file_size - suffix_len), file_size - 1
    end = min(end, file_size - 1)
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
    file_size = filepath.stat().st_size
    media_type = mimetypes.guess_type(download_name)[0] or "application/octet-stream"
    headers = {
        "Content-Disposition": build_content_disposition(download_name),
        "Accept-Ranges": "bytes", "Cache-Control": "no-store",
    }
    if request.method == "HEAD":
        return Response(status_code=200, media_type=media_type, headers={**headers, "Content-Length": str(file_size)})

    start, end, status_code = 0, file_size - 1, 200
    if range_header := request.headers.get("range"):
        parsed = parse_byte_range(range_header, file_size)
        if parsed is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
        start, end = parsed
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    content_length = max(0, end - start + 1) if file_size > 0 else 0
    headers["Content-Length"] = str(content_length)
    should_delete_on_eof = status_code == 200 or (file_size > 0 and end == file_size - 1)
    remaining = content_length

    async def _read_range() -> AsyncIterator[bytes]:
        nonlocal remaining
        with filepath.open("rb") as fh:
            if start > 0:
                fh.seek(start)
            while remaining > 0 and (chunk := await asyncio.to_thread(fh.read, min(CHUNK_SIZE, remaining))):
                remaining -= len(chunk)
                yield chunk

    stream = _tracked_stream(
        _read_range(), on_start, on_finish, complete_check=lambda: remaining == 0 and should_delete_on_eof
    )
    return StreamingResponse(stream, status_code=status_code, media_type=media_type, headers=headers)


def _dos_datetime(timestamp: float) -> tuple[int, int]:
    tm = time.localtime(timestamp)
    dos_date = ((max(1980, tm.tm_year) - 1980) << 9) | (tm.tm_mon << 5) | tm.tm_mday
    dos_time = (tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec // 2)
    return dos_time, dos_date


def _dedupe_arcnames(items: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    seen: dict[str, int] = {}
    result: list[tuple[Path, str]] = []
    for path, name in items:
        clean = name.replace("/", "_").replace("\\", "_").strip() or path.name
        key = clean.lower()
        count = seen.get(key, 0)
        seen[key] = count + 1
        if count:
            p = Path(clean)
            clean = f"{p.stem} ({count}){p.suffix}"
        result.append((path, clean))
    return result


async def stream_zip_stored(files: list[tuple[Path, str]]) -> AsyncIterator[bytes]:
    """Stream a standard ZIP_STORED archive (with ZIP64 support) using zero temp disk and zero CPU compression."""
    central_directory: list[bytes] = []
    offset = 0
    flags = 0x0800 | 0x0008  # UTF-8 filename + streaming Data Descriptor

    for filepath, arcname in _dedupe_arcnames(files):
        stat = filepath.stat()
        file_size = stat.st_size
        dos_time, dos_date = _dos_datetime(stat.st_mtime)
        name_bytes = arcname.encode("utf-8")
        use_zip64_sizes = file_size >= ZIP64_LIMIT
        version_needed = 45 if (use_zip64_sizes or offset >= ZIP64_LIMIT) else 20
        local_header_offset = offset

        lfh_extra = struct.pack("<HHQQ", 0x0001, 16, file_size, file_size) if use_zip64_sizes else b""
        lfh_size = ZIP64_LIMIT if use_zip64_sizes else 0
        lfh = struct.pack(
            "<IHHHHHIIIHH", 0x04034B50, version_needed, flags, 0, dos_time, dos_date,
            0, lfh_size, lfh_size, len(name_bytes), len(lfh_extra),
        )
        chunk_header = lfh + name_bytes + lfh_extra
        offset += len(chunk_header)
        yield chunk_header

        crc = written = 0
        with filepath.open("rb") as fh:
            while data := await asyncio.to_thread(fh.read, CHUNK_SIZE):
                crc = zlib.crc32(data, crc) & 0xFFFFFFFF
                written += len(data)
                offset += len(data)
                yield data

        dd = struct.pack("<IIQQ" if use_zip64_sizes else "<IIII", 0x08074B50, crc, written, written)
        offset += len(dd)
        yield dd

        extra = b""
        cd_comp = cd_uncomp = written
        cd_offset = local_header_offset
        if written >= ZIP64_LIMIT or local_header_offset >= ZIP64_LIMIT:
            z64_fields: list[int] = []
            if written >= ZIP64_LIMIT:
                z64_fields.extend((written, written))
                cd_comp = cd_uncomp = ZIP64_LIMIT
            if local_header_offset >= ZIP64_LIMIT:
                z64_fields.append(local_header_offset)
                cd_offset = ZIP64_LIMIT
            extra = struct.pack(f"<HH{len(z64_fields)}Q", 0x0001, len(z64_fields) * 8, *z64_fields)
            version_needed = 45

        cd_header = struct.pack(
            "<IHHHHHHIIIHHHHHII", 0x02014B50, version_needed, version_needed, flags, 0, dos_time, dos_date,
            crc, cd_comp, cd_uncomp, len(name_bytes), len(extra), 0, 0, 0, 0, cd_offset,
        )
        central_directory.append(cd_header + name_bytes + extra)

    cd_start_offset = offset
    cd_blob = b"".join(central_directory)
    cd_size, entry_count = len(cd_blob), len(central_directory)
    yield cd_blob

    if entry_count >= 0xFFFF or cd_size >= ZIP64_LIMIT or cd_start_offset >= ZIP64_LIMIT:
        z64_eocd = struct.pack(
            "<IQHHIIQQQQ", 0x06064B50, 44, 45, 45, 0, 0, entry_count, entry_count, cd_size, cd_start_offset
        )
        yield z64_eocd + struct.pack("<IIQI", 0x07064B50, 0, cd_start_offset + cd_size, 1)

    yield struct.pack(
        "<IHHHHIIH", 0x06054B50, 0, 0, min(entry_count, 0xFFFF), min(entry_count, 0xFFFF),
        min(cd_size, ZIP64_LIMIT), min(cd_start_offset, ZIP64_LIMIT), 0,
    )


async def stream_playlist_zip_response(
    zip_filename: str, files: list[tuple[Path, str]], on_start: StartCallback, on_finish: FinishCallback
) -> StreamingResponse:
    headers = {"Content-Disposition": build_content_disposition(zip_filename), "Cache-Control": "no-store"}
    stream = _tracked_stream(stream_zip_stored(files), on_start, on_finish)
    return StreamingResponse(stream, status_code=200, media_type="application/zip", headers=headers)
