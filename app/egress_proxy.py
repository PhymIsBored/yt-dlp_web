from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import logging
import os
import secrets
import time
from urllib.parse import urlparse

from app.config import is_public_ip, validate_url_target_async

logger = logging.getLogger(__name__)

MAX_HEADER_BYTES = 64 * 1024
MAX_HTTP_REQUEST_BODY_BYTES = 16 * 1024 * 1024
MAX_IPS_PER_CONNECT = 3
CONNECT_TIMEOUT_SECONDS = 10.0
IDLE_TIMEOUT_SECONDS = 120.0
MAX_CONCURRENT_TUNNELS = 64

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "proxy-authorization",
        "proxy-connection",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "upgrade",
        "te",
        "trailer",
    }
)


def has_external_proxy_env() -> bool:
    """Return True if the container operator configured an external outbound HTTP(S) proxy."""
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        if os.environ.get(key, "").strip():
            return True
    return False


def _parse_connect_authority(target: str) -> tuple[str, int] | None:
    """Parse 'host:port' or '[ipv6]:port' from an HTTP CONNECT request-target."""
    target = target.strip()
    if not target or any(ch in target for ch in " \t\r\n/@"):
        return None
    if target.startswith("["):
        end_bracket = target.find("]")
        if end_bracket <= 1:
            return None
        host = target[1:end_bracket]
        rest = target[end_bracket + 1 :]
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
    else:
        if target.count(":") != 1:
            return None
        host, port_str = target.rsplit(":", 1)
    if not host or not port_str.isdigit():
        return None
    port = int(port_str)
    if not (1 <= port <= 65535):
        return None
    return host, port


async def _send_simple_response(
    writer: asyncio.StreamWriter,
    status_line: str,
    extra_headers: list[str] | None = None,
) -> None:
    lines = [f"HTTP/1.1 {status_line}", "Content-Length: 0", "Connection: close"]
    if extra_headers:
        lines.extend(extra_headers)
    payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
    writer.write(payload)
    try:
        await asyncio.wait_for(writer.drain(), timeout=5.0)
    except Exception:
        pass


async def _relay_stream(
    src: asyncio.StreamReader,
    dst: asyncio.StreamWriter,
    last_activity: list[float],
    idle_timeout: float,
) -> str:
    """Relay bytes from src to dst using a shared bidirectional idle activity timestamp.

    Returns 'eof' on clean EOF, 'timeout' on true bidirectional idle timeout, or 'error' on I/O error.
    """
    poll_interval = min(15.0, max(0.05, idle_timeout / 4.0))
    drain_timeout = min(30.0, max(1.0, idle_timeout))
    try:
        while True:
            try:
                data = await asyncio.wait_for(src.read(65536), timeout=poll_interval)
            except asyncio.TimeoutError:
                if time.monotonic() - last_activity[0] >= idle_timeout:
                    return "timeout"
                continue
            if not data:
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except Exception:
                    pass
                return "eof"
            last_activity[0] = time.monotonic()
            dst.write(data)
            try:
                await asyncio.wait_for(dst.drain(), timeout=drain_timeout)
            except asyncio.TimeoutError:
                return "timeout"
            last_activity[0] = time.monotonic()
    except asyncio.CancelledError:
        raise
    except OSError:
        return "error"


class ValidatingEgressProxy:
    """Loopback HTTP/CONNECT egress proxy pinning validated public IPs to prevent redirect/manifest/DNS-rebinding SSRF."""

    def __init__(self, idle_timeout: float | None = None) -> None:
        self._token = secrets.token_hex(24)
        self._expected_auth = "Basic " + base64.b64encode(f"ytdlp:{self._token}".encode("ascii")).decode("ascii")
        self._idle_timeout = idle_timeout
        self._server: asyncio.AbstractServer | None = None
        self._port: int | None = None
        self._sem = asyncio.Semaphore(MAX_CONCURRENT_TUNNELS)
        self._active_tasks: set[asyncio.Task] = set()

    def _effective_idle_timeout(self) -> float:
        return self._idle_timeout if self._idle_timeout is not None else IDLE_TIMEOUT_SECONDS

    @property
    def token(self) -> str:
        return self._token

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def proxy_url(self) -> str | None:
        if self._port is None:
            return None
        return f"http://ytdlp:{self._token}@127.0.0.1:{self._port}"

    def subprocess_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ if base_env is None else base_env)
        url = self.proxy_url
        if url:
            env["http_proxy"] = url
            env["https_proxy"] = url
            env["HTTP_PROXY"] = url
            env["HTTPS_PROXY"] = url
            env["no_proxy"] = ""
            env["NO_PROXY"] = ""
            env.pop("all_proxy", None)
            env.pop("ALL_PROXY", None)
        return env

    async def start(self) -> str:
        if self._server is not None and self._port is not None:
            assert self.proxy_url is not None
            return self.proxy_url
        self._server = await asyncio.start_server(self._on_client, host="127.0.0.1", port=0)
        sock = self._server.sockets[0]
        self._port = int(sock.getsockname()[1])
        logger.info("SSRF-validating egress proxy listening on 127.0.0.1:%d", self._port)
        assert self.proxy_url is not None
        return self.proxy_url

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except Exception:
                pass
            self._server = None
        self._port = None
        tasks = list(self._active_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    def _check_auth(self, headers: dict[str, str]) -> bool:
        auth = headers.get("proxy-authorization", "").strip()
        if not auth:
            return False
        return hmac.compare_digest(auth, self._expected_auth)

    async def _connect_pinned(self, ips: list[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last_err: Exception | None = None
        for ip_str in ips[:MAX_IPS_PER_CONNECT]:
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError as exc:
                last_err = exc
                continue
            if not is_public_ip(ip):
                raise ValueError("Resolved non-public IP.")
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(host=ip_str, port=port),
                    timeout=CONNECT_TIMEOUT_SECONDS,
                )
            except (OSError, asyncio.TimeoutError) as exc:
                last_err = exc
        raise OSError(f"Failed connecting to upstream target: {last_err}")

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes | None:
        buf = bytearray()
        while True:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=10.0)
            if not chunk:
                return None
            buf.extend(chunk)
            idx = buf.find(b"\r\n\r\n")
            if idx != -1:
                return bytes(buf)
            if len(buf) > MAX_HEADER_BYTES:
                raise ValueError("Proxy request header too large.")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with self._sem:
            up_writer: asyncio.StreamWriter | None = None
            try:
                raw = await self._read_head(reader)
                if not raw:
                    return
                head_end = raw.index(b"\r\n\r\n")
                head_bytes = raw[:head_end]
                remainder = raw[head_end + 4 :]

                lines = head_bytes.decode("latin-1").split("\r\n")
                if not lines:
                    await _send_simple_response(writer, "400 Bad Request")
                    return
                req_parts = lines[0].split(" ")
                if len(req_parts) != 3:
                    await _send_simple_response(writer, "400 Bad Request")
                    return
                method, target, version = req_parts
                if version not in {"HTTP/1.0", "HTTP/1.1"}:
                    await _send_simple_response(writer, "505 HTTP Version Not Supported")
                    return

                raw_headers: list[tuple[str, str]] = []
                header_map: dict[str, str] = {}
                for line in lines[1:]:
                    if ":" not in line:
                        await _send_simple_response(writer, "400 Bad Request")
                        return
                    k, v = line.split(":", 1)
                    k_clean = k.strip()
                    v_clean = v.strip()
                    raw_headers.append((k_clean, v_clean))
                    header_map[k_clean.lower()] = v_clean

                if not self._check_auth(header_map):
                    await _send_simple_response(
                        writer,
                        "407 Proxy Authentication Required",
                        extra_headers=['Proxy-Authenticate: Basic realm="ytdlp"'],
                    )
                    return

                idle_timeout = self._effective_idle_timeout()

                if method.upper() == "CONNECT":
                    parsed_auth = _parse_connect_authority(target)
                    if parsed_auth is None:
                        await _send_simple_response(writer, "400 Bad Request")
                        return
                    host, port = parsed_auth
                    synthetic_url = f"https://[{host}]:{port}/" if ":" in host else f"https://{host}:{port}/"
                    try:
                        ips = await validate_url_target_async(synthetic_url, allow_private=False)
                    except ValueError:
                        await _send_simple_response(writer, "403 Forbidden")
                        return
                    try:
                        up_reader, up_writer = await self._connect_pinned(ips, port)
                    except ValueError:
                        await _send_simple_response(writer, "403 Forbidden")
                        return
                    except OSError:
                        await _send_simple_response(writer, "502 Bad Gateway")
                        return

                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await asyncio.wait_for(writer.drain(), timeout=5.0)
                    if remainder:
                        up_writer.write(remainder)
                        await asyncio.wait_for(up_writer.drain(), timeout=5.0)

                    last_activity = [time.monotonic()]
                    t_c2u = asyncio.create_task(_relay_stream(reader, up_writer, last_activity, idle_timeout))
                    t_u2c = asyncio.create_task(_relay_stream(up_reader, writer, last_activity, idle_timeout))
                    try:
                        done, pending = await asyncio.wait(
                            {t_c2u, t_u2c},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        first = next(iter(done))
                        first_result = first.result() if not first.cancelled() and first.exception() is None else "error"
                        if first_result == "eof" and pending:
                            # Clean half-close in one direction: allow the other direction to finish draining
                            other = next(iter(pending))
                            await other
                        else:
                            for p in pending:
                                p.cancel()
                            if pending:
                                await asyncio.gather(*pending, return_exceptions=True)
                    finally:
                        for t in (t_c2u, t_u2c):
                            if not t.done():
                                t.cancel()
                        await asyncio.gather(t_c2u, t_u2c, return_exceptions=True)
                    return

                # Plain HTTP proxy request (GET/HEAD/POST/etc.)
                if method.upper() not in {"GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"}:
                    await _send_simple_response(writer, "405 Method Not Allowed")
                    return

                try:
                    ips = await validate_url_target_async(target, allow_private=False)
                except ValueError:
                    await _send_simple_response(writer, "403 Forbidden")
                    return

                parsed = urlparse(target)
                if parsed.scheme != "http" or not parsed.hostname:
                    await _send_simple_response(writer, "403 Forbidden")
                    return
                host = parsed.hostname
                port = parsed.port if parsed.port is not None else 80

                try:
                    up_reader, up_writer = await self._connect_pinned(ips, port)
                except ValueError:
                    await _send_simple_response(writer, "403 Forbidden")
                    return
                except OSError:
                    await _send_simple_response(writer, "502 Bad Gateway")
                    return

                origin_target = parsed.path or "/"
                if parsed.query:
                    origin_target = f"{origin_target}?{parsed.query}"

                host_hdr = f"[{host}]" if ":" in host else host
                if port != 80:
                    host_hdr = f"{host_hdr}:{port}"

                fwd_lines = [f"{method.upper()} {origin_target} HTTP/1.1"]
                has_host = False
                for k, v in raw_headers:
                    kl = k.lower()
                    if kl in _HOP_BY_HOP_HEADERS:
                        continue
                    if kl == "host":
                        has_host = True
                        fwd_lines.append(f"Host: {host_hdr}")
                    else:
                        fwd_lines.append(f"{k}: {v}")
                if not has_host:
                    fwd_lines.append(f"Host: {host_hdr}")
                fwd_lines.append("Connection: close")

                # Enforce Content-Length bound if request carries a body
                content_length = 0
                if "content-length" in header_map:
                    try:
                        content_length = int(header_map["content-length"])
                    except ValueError:
                        await _send_simple_response(writer, "400 Bad Request")
                        return
                    if content_length < 0 or content_length > MAX_HTTP_REQUEST_BODY_BYTES:
                        await _send_simple_response(writer, "413 Payload Too Large")
                        return
                elif "transfer-encoding" in header_map:
                    await _send_simple_response(writer, "501 Not Implemented")
                    return

                up_writer.write(("\r\n".join(fwd_lines) + "\r\n\r\n").encode("latin-1"))
                await asyncio.wait_for(up_writer.drain(), timeout=15.0)
                if content_length > 0:
                    sent = 0
                    if remainder:
                        take = remainder[:content_length]
                        up_writer.write(take)
                        await asyncio.wait_for(up_writer.drain(), timeout=15.0)
                        sent += len(take)
                    while sent < content_length:
                        chunk = await asyncio.wait_for(
                            reader.read(min(65536, content_length - sent)),
                            timeout=30.0,
                        )
                        if not chunk:
                            break
                        up_writer.write(chunk)
                        await asyncio.wait_for(up_writer.drain(), timeout=15.0)
                        sent += len(chunk)

                last_activity = [time.monotonic()]
                await _relay_stream(up_reader, writer, last_activity, idle_timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError, ValueError, OSError):
                pass
            finally:
                for w in (up_writer, writer):
                    if w is not None:
                        try:
                            w.close()
                        except Exception:
                            pass
