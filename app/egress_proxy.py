from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import os
import secrets
import time
from contextlib import suppress
from urllib.parse import urlparse

from app.config import (
    cancel_tasks,
    check,
    format_host_port,
    is_public_ip,
    parse_http_url,
    validate_url_target_async,
)

MAX_HEADER_BYTES = 64 * 1024
MAX_HTTP_REQUEST_BODY_BYTES = 16 * 1024 * 1024
MAX_IPS_PER_CONNECT = 3
CONNECT_TIMEOUT_SECONDS = 10.0
IDLE_TIMEOUT_SECONDS = 120.0
MAX_CONCURRENT_TUNNELS = 64
_HOP_BY_HOP = frozenset(
    "proxy-authorization proxy-connection connection keep-alive transfer-encoding upgrade te trailer host".split()
)


def has_external_proxy_env() -> bool:
    return any(
        os.environ.get(k, "").strip()
        for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    )


def _parse_connect(target: str) -> tuple[str, int] | None:
    t = target.strip()
    if not t or any(c in t for c in " \t\r\n/@?#") or (not t.startswith("[") and t.count(":") != 1):
        return None
    with suppress(ValueError):
        p = urlparse(f"http://{t}")
        if p.hostname and p.port and 1 <= p.port <= 65535 and not (p.path or p.query or p.fragment):
            return p.hostname, p.port
    return None


async def _write(writer: asyncio.StreamWriter, data: bytes, timeout: float = 5.0) -> None:
    writer.write(data)
    await asyncio.wait_for(writer.drain(), timeout)


async def _send(writer: asyncio.StreamWriter, status: str, *extra: str) -> None:
    with suppress(Exception):
        await _write(
            writer,
            ("\r\n".join((f"HTTP/1.1 {status}", "Content-Length: 0", "Connection: close", *extra)) + "\r\n\r\n").encode(
                "ascii"
            ),
        )


async def _relay(src: asyncio.StreamReader, dst: asyncio.StreamWriter, last: list[float], idle: float) -> str:
    poll, drain_t = min(15.0, max(0.05, idle / 4.0)), min(30.0, max(1.0, idle))
    try:
        while True:
            try:
                data = await asyncio.wait_for(src.read(65536), poll)
            except TimeoutError:
                if time.monotonic() - last[0] >= idle:
                    return "timeout"
                continue
            if not data:
                with suppress(Exception):
                    if dst.can_write_eof():
                        dst.write_eof()
                return "eof"
            last[0] = time.monotonic()
            try:
                await _write(dst, data, drain_t)
            except TimeoutError:
                return "timeout"
            last[0] = time.monotonic()
    except OSError:
        return "error"


class ValidatingEgressProxy:
    def __init__(self, idle_timeout: float | None = None) -> None:
        self.token = secrets.token_hex(24)
        self._idle = idle_timeout
        self._server = None
        self.port = None
        self._sem = asyncio.Semaphore(MAX_CONCURRENT_TUNNELS)
        self._tasks = set()
        self._auth = "Basic " + base64.b64encode(f"ytdlp:{self.token}".encode("ascii")).decode("ascii")

    @property
    def proxy_url(self) -> str | None:
        return None if self.port is None else f"http://ytdlp:{self.token}@127.0.0.1:{self.port}"

    def subprocess_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ if base_env is None else base_env)
        if url := self.proxy_url:
            return {
                **{k: v for k, v in env.items() if k.lower() != "all_proxy"},
                "http_proxy": url,
                "https_proxy": url,
                "HTTP_PROXY": url,
                "HTTPS_PROXY": url,
                "no_proxy": "",
                "NO_PROXY": "",
            }
        return env

    async def start(self) -> str:
        if self._server is None:
            self._server = await asyncio.start_server(self._on_client, "127.0.0.1", 0, limit=MAX_HEADER_BYTES)
            self.port = int(self._server.sockets[0].getsockname()[1])
        return self.proxy_url or ""

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            with suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
            self._server = None
        self.port = None
        await cancel_tasks(*self._tasks)

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        t = asyncio.create_task(self._handle(reader, writer))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _connect_pinned(self, ips: list[str], port: int):
        last_err: Exception | None = None
        for ip_str in ips[:MAX_IPS_PER_CONNECT]:
            check(is_public_ip(ipaddress.ip_address(ip_str)), "Resolved non-public IP.")
            try:
                return await asyncio.wait_for(asyncio.open_connection(ip_str, port), CONNECT_TIMEOUT_SECONDS)
            except (OSError, TimeoutError) as exc:
                last_err = exc
        raise OSError(f"Failed connecting to upstream target: {last_err}")

    async def _open_upstream(self, url: str, port: int, writer: asyncio.StreamWriter):
        try:
            return await self._connect_pinned(await validate_url_target_async(url, allow_private=False), port)
        except ValueError:
            return await _send(writer, "403 Forbidden")
        except OSError:
            return await _send(writer, "502 Bad Gateway")

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with self._sem:
            up_w: asyncio.StreamWriter | None = None
            try:
                lines = (
                    (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10.0))[:-4].decode("latin-1").split("\r\n")
                )
                if len(req := lines[0].split(" ")) != 3:
                    return await _send(writer, "400 Bad Request")
                method = req[0].upper()
                target = req[1]
                version = req[2]
                if version not in {"HTTP/1.0", "HTTP/1.1"}:
                    return await _send(writer, "505 HTTP Version Not Supported")
                if any(":" not in ln for ln in lines[1:]):
                    return await _send(writer, "400 Bad Request")
                raw_hdrs = [tuple(p.strip() for p in ln.split(":", 1)) for ln in lines[1:]]
                hdrs = {k.lower(): v for k, v in raw_hdrs}
                if not hmac.compare_digest(hdrs.get("proxy-authorization", ""), self._auth):
                    return await _send(
                        writer, "407 Proxy Authentication Required", 'Proxy-Authenticate: Basic realm="ytdlp"'
                    )
                idle = IDLE_TIMEOUT_SECONDS if self._idle is None else self._idle
                if method == "CONNECT":
                    if not (auth := _parse_connect(target)):
                        return await _send(writer, "400 Bad Request")
                    if not (up := await self._open_upstream(f"https://{format_host_port(*auth)}/", auth[1], writer)):
                        return
                    up_r, up_w = up
                    await _write(writer, b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    last = [time.monotonic()]
                    t1 = asyncio.create_task(_relay(reader, up_w, last, idle))
                    t2 = asyncio.create_task(_relay(up_r, writer, last, idle))
                    try:
                        done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                        first = next(iter(done))
                        if pending and not first.cancelled() and not first.exception() and first.result() == "eof":
                            await next(iter(pending))
                    finally:
                        await cancel_tasks(t1, t2)
                    return
                if method not in {"GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"}:
                    return await _send(writer, "405 Method Not Allowed")
                if not (info := parse_http_url(target)) or info[0] != "http":
                    return await _send(writer, "403 Forbidden")
                _, host, port, parsed = info
                cl = 0
                if "content-length" in hdrs:
                    try:
                        cl = int(hdrs["content-length"])
                    except ValueError:
                        return await _send(writer, "400 Bad Request")
                    if not 0 <= cl <= MAX_HTTP_REQUEST_BODY_BYTES:
                        return await _send(writer, "413 Payload Too Large")
                elif "transfer-encoding" in hdrs:
                    return await _send(writer, "501 Not Implemented")
                if not (up := await self._open_upstream(target, port, writer)):
                    return
                up_r, up_w = up
                fwd = [
                    f"{method} {(parsed.path or '/') + (f'?{parsed.query}' if parsed.query else '')} HTTP/1.1",
                    f"Host: {format_host_port(host, port, 80)}",
                    *(f"{k}: {v}" for k, v in raw_hdrs if k.lower() not in _HOP_BY_HOP),
                    "Connection: close",
                ]
                await _write(up_w, ("\r\n".join(fwd) + "\r\n\r\n").encode("latin-1"), 15.0)
                sent = 0
                while sent < cl and (chunk := await asyncio.wait_for(reader.read(min(65536, cl - sent)), 30.0)):
                    await _write(up_w, chunk, 15.0)
                    sent += len(chunk)
                await _relay(up_r, writer, [time.monotonic()], idle)
            except (
                TimeoutError,
                asyncio.CancelledError,
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
                ValueError,
                OSError,
            ):
                pass
            finally:
                for w in (up_w, writer):
                    with suppress(Exception):
                        if w:
                            w.close()
