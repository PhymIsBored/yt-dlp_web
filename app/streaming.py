from __future__ import annotations

import asyncio
import io
import logging
import mimetypes
import re
import threading
import zipfile
from asyncio import to_thread
from contextlib import aclosing
from pathlib import Path
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

logger = logging.getLogger(__name__)
CHUNK_SIZE = 65536
ZIP64_LIMIT = 0xFFFFFFFF
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_SEC = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"}


def safe_download_media_type(filename: str) -> str:
    g = (mimetypes.guess_type(filename)[0] or "").lower()
    return g if g.startswith(("video/", "audio/")) or g == "application/zip" else "application/octet-stream"


def build_content_disposition(filename: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", "", filename)
    fb = clean.encode("ascii", "ignore").decode().replace('"', "'").replace("\\", "_").strip() or "download"
    return f"attachment; filename=\"{fb}\"; filename*=UTF-8''{quote(clean or 'download', safe='')}"


def _base_hdrs(name: str, **extra: str) -> dict[str, str]:
    return {"Content-Disposition": build_content_disposition(name), "Cache-Control": "no-store", **_SEC, **extra}


def parse_byte_range(range_header: str, size: int) -> tuple[int, int] | None:
    if size <= 0 or not (m := RANGE_RE.match(range_header.strip())):
        return None
    s, e = m.groups()
    if s:
        start, end = int(s), min(int(e) if e else size - 1, size - 1)
    elif e and (suf := int(e)) > 0:
        start, end = max(0, size - suf), size - 1
    else:
        return None
    return (start, end) if 0 <= start <= end < size else None


class _ThreadSafeAsyncFile:
    def __init__(self, filepath: Path, start: int = 0) -> None:
        self._path, self._start, self._lock, self._fh, self._closed = filepath, start, threading.Lock(), None, False

    def _open_sync(self) -> None:
        with self._lock:
            if self._closed:
                return
            fh = self._path.open("rb")
            try:
                if self._start > 0:
                    fh.seek(self._start)
            except BaseException:
                fh.close()
                raise
            self._fh = fh

    def _read_sync(self, size: int) -> bytes:
        with self._lock:
            return b"" if self._closed or self._fh is None else self._fh.read(size)

    def _close_sync(self) -> None:
        with self._lock:
            self._closed = True
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None

    def close_soon(self) -> None:
        try:
            asyncio.get_running_loop().run_in_executor(None, self._close_sync)
        except RuntimeError:
            self._close_sync()


async def _iter_file(filepath: Path, start: int = 0, limit: int | None = None):
    reader, rem = _ThreadSafeAsyncFile(filepath, start), limit
    try:
        await to_thread(reader._open_sync)
        while rem is None or rem > 0:
            if not (chunk := await to_thread(reader._read_sync, CHUNK_SIZE if rem is None else min(CHUNK_SIZE, rem))):
                break
            if rem is not None:
                rem -= len(chunk)
            yield chunk
    except (asyncio.CancelledError, GeneratorExit):
        reader.close_soon()
        raise
    finally:
        try:
            await asyncio.shield(to_thread(reader._close_sync))
        except asyncio.CancelledError:
            reader.close_soon()


def _guarded(
    gen_fn, status: int, media_type: str, headers: dict[str, str], name: str, on_start, on_finish, full
) -> StreamingResponse:
    async def _wrap():
        started = False
        sent = 0
        finished = False
        try:
            on_start()
            started = True
            async with aclosing(gen_fn()) as it:
                async for chunk in it:
                    sent += len(chunk)
                    yield chunk
            finished = True
        except FileNotFoundError:
            logger.warning("File vanished while streaming: %s", name)
        finally:
            if started:
                await asyncio.shield(on_finish(finished and full(sent)))

    return StreamingResponse(_wrap(), status_code=status, media_type=media_type, headers=headers)


async def stream_file_response(request: Request, filepath: Path, download_name: str, on_start, on_finish) -> Response:
    size = (await to_thread(filepath.stat)).st_size
    media_type = safe_download_media_type(download_name)
    extra = {"Accept-Ranges": "bytes"}
    if request.method == "HEAD":
        return Response(
            status_code=200,
            media_type=media_type,
            headers=_base_hdrs(download_name, **extra, **{"Content-Length": str(size)}),
        )
    start = 0
    end = size - 1
    status = 200
    if rh := request.headers.get("range"):
        if not (parsed := parse_byte_range(rh, size)):
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}", **_SEC})
        start, end, status, extra["Content-Range"] = *parsed, 206, f"bytes {parsed[0]}-{parsed[1]}/{size}"
    length = max(0, end - start + 1) if size > 0 else 0
    is_full = status == 200 or (size > 0 and start == 0 and end == size - 1)
    return _guarded(
        lambda: _iter_file(filepath, start, length),
        status,
        media_type,
        _base_hdrs(download_name, **extra, **{"Content-Length": str(length)}),
        download_name,
        on_start,
        on_finish,
        lambda sent: is_full and sent == length,
    )


def _dedupe_arcnames(items: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    seen, out = set(), []
    for path, name in items:
        clean = next(
            (
                c
                for raw in (name, path.name, "file")
                if (c := re.sub(r"[\x00-\x1f\x7f]+", "", raw).replace("/", "_").replace("\\", "_").strip())
                and not all(ch == "." for ch in c)
            ),
            "file",
        )
        p = Path(clean)
        cand = clean
        n = 1
        while cand.lower() in seen:
            cand, n = f"{p.stem or 'file'} ({n}){p.suffix}", n + 1
        seen.add(cand.lower())
        out.append((path, cand))
    return out


class _MemStream(io.RawIOBase):
    def __init__(self) -> None:
        self._buf, self._pos = bytearray(), 0

    def writable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def write(self, b) -> int:
        self._buf.extend(b)
        self._pos += len(b)
        return len(b)

    def take(self) -> bytes:
        data = bytes(self._buf)
        self._buf.clear()
        return data


async def stream_zip_stored(files: list[tuple[Path, str]]):
    buf = _MemStream()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED, allowZip64=True, strict_timestamps=False) as zf:
        for filepath, arcname in _dedupe_arcnames(files):
            zi = await to_thread(zipfile.ZipInfo.from_file, filepath, arcname, strict_timestamps=False)
            with zf.open(zi, "w", force_zip64=zi.file_size >= ZIP64_LIMIT) as dst:
                async with aclosing(_iter_file(filepath)) as it:
                    async for chunk in it:
                        dst.write(chunk)
                        if out := buf.take():
                            yield out
            if out := buf.take():
                yield out
    if out := buf.take():
        yield out


async def stream_playlist_zip_response(
    zip_filename: str, files: list[tuple[Path, str]], on_start, on_finish
) -> StreamingResponse:
    return _guarded(
        lambda: stream_zip_stored(files),
        200,
        "application/zip",
        _base_hdrs(zip_filename),
        zip_filename,
        on_start,
        on_finish,
        lambda _: True,
    )
