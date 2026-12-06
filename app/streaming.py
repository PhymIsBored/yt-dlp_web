from __future__ import annotations

import asyncio
import logging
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

logger = logging.getLogger(__name__)

CHUNK_SIZE = 65536
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
ZIP64_LIMIT = 0xFFFFFFFF


def build_content_disposition(filename: str) -> str:
    clean_name = re.sub(r"[\x00-\x1f\x7f]+", "", filename)
    ascii_fallback = (
        clean_name.encode("ascii", "ignore")
        .decode("ascii")
        .replace('"', "'")
        .replace("\\", "_")
        .strip()
    )
    if not ascii_fallback:
        ascii_fallback = "download"
    encoded = quote(clean_name or "download", safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    match = RANGE_RE.match(range_header.strip())
    if not match or file_size <= 0:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None
    if start_s and end_s:
        start, end = int(start_s), int(end_s)
    elif start_s:
        start, end = int(start_s), file_size - 1
    else:
        suffix_len = int(end_s)
        if suffix_len <= 0:
            return None
        start = max(0, file_size - suffix_len)
        end = file_size - 1

    if start < 0 or start >= file_size:
        return None
    end = min(end, file_size - 1)
    if end < start:
        return None
    return start, end


async def stream_file_response(
    request: Request,
    filepath: Path,
    download_name: str,
    on_start: Callable[[], None],
    on_finish: Callable[[bool], Awaitable[None]],
) -> Response:
    """Stream a file safely with Range + HEAD support; calls on_finish(completed_full) after transfer ends."""
    file_size = filepath.stat().st_size
    media_type = mimetypes.guess_type(download_name)[0] or "application/octet-stream"
    base_headers = {
        "Content-Disposition": build_content_disposition(download_name),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }

    if request.method == "HEAD":
        return Response(
            status_code=200,
            media_type=media_type,
            headers={**base_headers, "Content-Length": str(file_size)},
        )

    range_header = request.headers.get("range")
    start = 0
    end = file_size - 1
    status_code = 200
    headers = dict(base_headers)

    if range_header:
        parsed = parse_byte_range(range_header, file_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        start, end = parsed
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    content_length = max(0, end - start + 1) if file_size > 0 else 0
    headers["Content-Length"] = str(content_length)
    should_delete_on_eof = (status_code == 200) or (file_size > 0 and end == file_size - 1)

    async def _file_iterator() -> AsyncIterator[bytes]:
        completed_all_bytes = False
        started = False
        try:
            on_start()
            started = True
            with filepath.open("rb") as fh:
                if start > 0:
                    fh.seek(start)
                remaining = content_length
                while remaining > 0:
                    to_read = min(CHUNK_SIZE, remaining)
                    chunk = await asyncio.to_thread(fh.read, to_read)
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
                if remaining == 0:
                    completed_all_bytes = True
        except (asyncio.CancelledError, GeneratorExit):
            raise
        finally:
            if started:
                await on_finish(completed_all_bytes and should_delete_on_eof)

    return StreamingResponse(
        _file_iterator(),
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


def _dos_datetime(timestamp: float) -> tuple[int, int]:
    tm = time.localtime(timestamp)
    year = max(1980, tm.tm_year)
    dos_date = ((year - 1980) << 9) | (tm.tm_mon << 5) | tm.tm_mday
    dos_time = (tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec // 2)
    return dos_time, dos_date


def _dedupe_arcnames(items: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    seen: dict[str, int] = {}
    result: list[tuple[Path, str]] = []
    for path, name in items:
        clean = name.replace("/", "_").replace("\\", "_").strip() or path.name
        key = clean.lower()
        count = seen.get(key, 0)
        if count == 0:
            seen[key] = 1
            result.append((path, clean))
        else:
            seen[key] = count + 1
            p = Path(clean)
            result.append((path, f"{p.stem} ({count}){p.suffix}"))
    return result


async def stream_zip_stored(files: list[tuple[Path, str]]) -> AsyncIterator[bytes]:
    """Stream a standard ZIP_STORED archive (with ZIP64 support) using zero temp disk and zero CPU compression."""
    entries = _dedupe_arcnames(files)
    central_directory: list[bytes] = []
    offset = 0

    for filepath, arcname in entries:
        stat = filepath.stat()
        file_size = stat.st_size
        dos_time, dos_date = _dos_datetime(stat.st_mtime)
        name_bytes = arcname.encode("utf-8")
        flags = 0x0800 | 0x0008  # UTF-8 filename + streaming Data Descriptor
        use_zip64_sizes = file_size >= ZIP64_LIMIT
        version_needed = 45 if (use_zip64_sizes or offset >= ZIP64_LIMIT) else 20

        local_header_offset = offset
        lfh_extra = struct.pack("<HHQQ", 0x0001, 16, file_size, file_size) if use_zip64_sizes else b""

        # Local File Header (CRC & sizes = 0 because Data Descriptor bit 0x08 is set)
        lfh = struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            version_needed,
            flags,
            0,  # ZIP_STORED
            dos_time,
            dos_date,
            0,  # crc32 in descriptor
            ZIP64_LIMIT if use_zip64_sizes else 0,
            ZIP64_LIMIT if use_zip64_sizes else 0,
            len(name_bytes),
            len(lfh_extra),
        )
        chunk_header = lfh + name_bytes + lfh_extra
        offset += len(chunk_header)
        yield chunk_header

        crc = 0
        written = 0
        with filepath.open("rb") as fh:
            while True:
                data = await asyncio.to_thread(fh.read, CHUNK_SIZE)
                if not data:
                    break
                crc = zlib.crc32(data, crc) & 0xFFFFFFFF
                written += len(data)
                offset += len(data)
                yield data

        if use_zip64_sizes:
            dd = struct.pack("<IIQQ", 0x08074B50, crc, written, written)
        else:
            dd = struct.pack("<IIII", 0x08074B50, crc, written, written)
        offset += len(dd)
        yield dd

        # Build Central Directory record
        extra = b""
        cd_comp = written
        cd_uncomp = written
        cd_offset = local_header_offset
        if written >= ZIP64_LIMIT or local_header_offset >= ZIP64_LIMIT:
            z64_fields = []
            if written >= ZIP64_LIMIT:
                z64_fields.append(written)
                z64_fields.append(written)
                cd_uncomp = ZIP64_LIMIT
                cd_comp = ZIP64_LIMIT
            if local_header_offset >= ZIP64_LIMIT:
                z64_fields.append(local_header_offset)
                cd_offset = ZIP64_LIMIT
            extra_data = b"".join(struct.pack("<Q", v) for v in z64_fields)
            extra = struct.pack("<HH", 0x0001, len(extra_data)) + extra_data
            version_needed = 45

        cd_header = (
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50,
                version_needed,
                version_needed,
                flags,
                0,  # ZIP_STORED
                dos_time,
                dos_date,
                crc,
                cd_comp,
                cd_uncomp,
                len(name_bytes),
                len(extra),
                0,  # comment len
                0,  # disk start
                0,  # internal attrs
                0,  # external attrs
                cd_offset,
            )
            + name_bytes
            + extra
        )
        central_directory.append(cd_header)

    cd_start_offset = offset
    cd_blob = b"".join(central_directory)
    cd_size = len(cd_blob)
    entry_count = len(central_directory)
    yield cd_blob

    if entry_count >= 0xFFFF or cd_size >= ZIP64_LIMIT or cd_start_offset >= ZIP64_LIMIT:
        z64_eocd_offset = cd_start_offset + cd_size
        z64_eocd = struct.pack(
            "<IQHHIIQQQQ",
            0x06064B50,
            44,
            45,
            45,
            0,
            0,
            entry_count,
            entry_count,
            cd_size,
            cd_start_offset,
        )
        z64_locator = struct.pack(
            "<IIQI",
            0x07064B50,
            0,
            z64_eocd_offset,
            1,
        )
        yield z64_eocd + z64_locator

    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        min(entry_count, 0xFFFF),
        min(entry_count, 0xFFFF),
        min(cd_size, ZIP64_LIMIT),
        min(cd_start_offset, ZIP64_LIMIT),
        0,
    )
    yield eocd


async def stream_playlist_zip_response(
    zip_filename: str,
    files: list[tuple[Path, str]],
    on_start: Callable[[], None],
    on_finish: Callable[[bool], Awaitable[None]],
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
        except (asyncio.CancelledError, GeneratorExit):
            raise
        finally:
            if started:
                await on_finish(completed)

    return StreamingResponse(
        _wrapper(),
        status_code=200,
        media_type="application/zip",
        headers={
            "Content-Disposition": build_content_disposition(zip_filename),
            "Cache-Control": "no-store",
        },
    )
