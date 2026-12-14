from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import signal
import socket
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import suppress
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Collection, Literal
from urllib.parse import quote, urlparse

logger = logging.getLogger(__name__)
Channel = Literal["stable", "nightly"]

_ALIAS_GROUPS = {
    "youtube.com": "youtu.be m.youtube.com music.youtube.com youtube-nocookie.com",
    "twitter.com": "x.com mobile.twitter.com", "twitch.tv": "m.twitch.tv", "soundcloud.com": "m.soundcloud.com",
    "vimeo.com": "m.vimeo.com player.vimeo.com", "tiktok.com": "vm.tiktok.com m.tiktok.com",
    "reddit.com": "redd.it v.redd.it i.redd.it redditmedia.com old.reddit.com sh.reddit.com new.reddit.com",
}
SITE_ALIASES: dict[str, str] = {alias: target for target, names in _ALIAS_GROUPS.items() for alias in names.split()}

# Common 2-label ccTLD & multi-tenant hosting suffixes that must never be collapsed
# into a shared site key or accepted as a standalone cookie domain.
MULTI_LABEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    """
    co.uk org.uk ac.uk gov.uk me.uk net.uk
    com.au net.au org.au edu.au gov.au
    co.jp ne.jp or.jp ac.jp go.jp
    co.nz org.nz net.nz
    co.kr or.kr go.kr
    com.br net.br org.br gov.br
    com.cn net.cn org.cn
    com.mx com.tw com.hk com.sg
    co.in org.in net.in
    co.za org.za
    gouv.fr gv.at co.at or.at
    github.io gitlab.io vercel.app netlify.app pages.dev workers.dev
    cloudfront.net amazonaws.com herokuapp.com appspot.com azurewebsites.net
    blogspot.com wordpress.com tumblr.com firebaseapp.com web.app
    fly.dev onrender.com railway.app ngrok.io ngrok-free.app trycloudflare.com
    """.split()
)

TIMESTAMP_RE = re.compile(r"^(?:(?P<h>\d+):)?(?P<m>\d{1,2}):(?P<s>\d{1,2}(?:\.\d+)?)$|^(?P<sec>\d+(?:\.\d+)?)$")
MAX_TIMESTAMP_SECONDS = 7 * 86400.0  # 7 days

_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.IPv6Network("64:ff9b:1::/48")

# Dedicated bounded executor for blocking DNS validation so slow authoritative DNS
# cannot exhaust asyncio's global default ThreadPoolExecutor.
_DNS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="dns-validate")
DNS_LOOKUP_TIMEOUT_SECONDS = 8.0

_INTERNAL_PROXY_RE = re.compile(r"https?://ytdlp:[^@\s]+@127\.0\.0\.1:\d+")
_INTERNAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._~:/-])(?:/(?:data|downloads|opt/yt-dlp|cookies|app|tmp))/[^\s'\":,;)\]]+"
)

_BOOL_VALUES = {**dict.fromkeys(("1", "true", "yes", "on"), True), **dict.fromkeys(("0", "false", "no", "off"), False)}
_INT_SETTINGS: dict[str, tuple[int, int]] = {
    "port": (5000, 1), "max_concurrent_downloads": (4, 1), "max_concurrent_per_site": (2, 1),
    "max_concurrent_transcodes": (1, 1), "transcode_threads": (0, 0), "transcode_recommend_mb": (250, 1),
    "max_live_duration_seconds": (14400, 60), "ready_ttl_seconds": (1800, 60),
    "cancelled_ttl_seconds": (3600, 60), "active_ttl_seconds": (21600, 300),
    "cleanup_interval_seconds": (300, 10), "session_cookie_ttl_days": (30, 1),
    "max_download_filesize_mb": (16384, 0), "min_free_disk_mb": (256, 0), "transcode_timeout_seconds": (7200, 60),
}


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    if raw := os.environ.get(name, "").strip():
        try:
            return max(int(raw), minimum)
        except ValueError:
            logger.warning("Invalid integer for %s=%r, using default %d", name, raw, default)
    return default


def _env_bool(name: str, default: bool) -> bool:
    if raw := os.environ.get(name, "").strip().lower():
        if raw in _BOOL_VALUES:
            return _BOOL_VALUES[raw]
        logger.warning("Invalid boolean for %s=%r, using default %s", name, raw, default)
    return default


def _env_csv(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return ()
    return tuple(dict.fromkeys(item.strip().lower() for item in raw.split(",") if item.strip()))


def atomic_write(path: Path, data: bytes | str, *, mode: int | None = None) -> None:
    """Atomically write data to path; when mode is set, create directly with restricted permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}-{uuid.uuid4().hex}.tmp"
    raw = data.encode("utf-8") if isinstance(data, str) else data
    try:
        if mode is None:
            tmp.write_bytes(raw)
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            try:
                view, written = memoryview(raw), 0
                while written < len(view):
                    written += os.write(fd, view[written:])
            finally:
                os.close(fd)
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def write_private_file(path: Path, data: bytes | str, mode: int = 0o600) -> None:
    """Atomically write a file created directly with restricted permissions (no 0o644 TOCTOU window)."""
    atomic_write(path, data, mode=mode)


def sanitize_error_text(text: str, *, extra_redactions: Collection[str] = ()) -> str:
    """Strip internal proxy credentials and container filesystem paths from client-facing errors."""
    if not text:
        return ""
    cleaned = _INTERNAL_PROXY_RE.sub("<internal-proxy>", text)
    for secret in extra_redactions:
        if secret:
            cleaned = cleaned.replace(secret, "<redacted>")
    return _INTERNAL_PATH_RE.sub("<internal-path>", cleaned)


def parse_positive_float(val: object, *, allow_str: bool = False) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float, str) if allow_str else (int, float)):
        return None
    with suppress(ValueError):
        if math.isfinite(num := float(val)) and num > 0:
            return num
    return None


def _subpath(rel: str):
    return property(lambda self: self.data_dir / rel)


@dataclass(frozen=True)
class AppConfig:
    port: int
    data_dir: Path
    downloads_dir: Path
    cookies_dir: Path
    ytdlp_seed_path: Path
    default_channel: Channel
    update_cron: str
    max_concurrent_downloads: int
    max_concurrent_per_site: int
    max_concurrent_transcodes: int
    transcode_threads: int
    transcode_recommend_mb: int
    max_live_duration_seconds: int
    ready_ttl_seconds: int
    cancelled_ttl_seconds: int
    active_ttl_seconds: int
    cleanup_interval_seconds: int
    session_cookie_ttl_days: int
    log_level: str
    allow_private_urls: bool = False
    allow_settings_update: bool = True
    max_download_filesize_mb: int = 16384
    min_free_disk_mb: int = 256
    transcode_timeout_seconds: int = 7200
    allowed_hosts: tuple[str, ...] = ()
    forwarded_allow_ips: str = "127.0.0.1"

    config_dir = _subpath("config")
    ytdlp_dir = _subpath("yt-dlp")
    ytdlp_bin = _subpath("yt-dlp/yt-dlp")
    session_cookies_dir = _subpath("session_cookies")
    tmp_dir = _subpath("tmp")
    settings_file = _subpath("config/settings.json")
    session_secret_file = _subpath("config/.session_secret")

    def ensure_directories(self) -> None:
        for path in (self.config_dir, self.downloads_dir, self.ytdlp_dir, self.session_cookies_dir, self.tmp_dir):
            path.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(self.session_cookies_dir, 0o700)


def load_config() -> AppConfig:
    env = os.environ.get
    data_dir, raw_dl = Path(env("DATA_DIR", "./data")).resolve(), env("DOWNLOADS_DIR", "").strip()
    cfg = AppConfig(
        data_dir=data_dir, downloads_dir=Path(raw_dl).resolve() if raw_dl else data_dir / "downloads",
        cookies_dir=Path(env("COOKIES_DIR", "./cookies")).resolve(),
        ytdlp_seed_path=Path(env("YTDLP_SEED_PATH", "/opt/yt-dlp/yt-dlp")),
        default_channel="nightly" if env("YTDLP_CHANNEL", "stable").strip().lower() == "nightly" else "stable",
        update_cron=env("YTDLP_UPDATE_CRON", "0 4 * * *").strip() or "0 4 * * *",
        **{k: _env_int(k.upper(), d, m) for k, (d, m) in _INT_SETTINGS.items()},
        log_level=env("LOG_LEVEL", "INFO").strip().upper(),
        allow_private_urls=_env_bool("ALLOW_PRIVATE_URLS", False),
        allow_settings_update=_env_bool("ALLOW_SETTINGS_UPDATE", True),
        allowed_hosts=_env_csv("ALLOWED_HOSTS"),
        forwarded_allow_ips=env("FORWARDED_ALLOW_IPS", "127.0.0.1").strip() or "127.0.0.1",
    )
    cfg.ensure_directories()
    return cfg


@dataclass
class ServerSettings:
    ytdlp_channel: Channel = "stable"
    ytdlp_version: str | None = None
    last_update_at: float | None = None
    last_update_status: str = "idle"
    last_update_message: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class SettingsStore:
    def __init__(self, settings_file: Path, default_channel: Channel) -> None:
        self._path, self._default_channel = settings_file, default_channel
        self._settings = self._load()

    def _load(self) -> ServerSettings:
        if self._path.is_file():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                data = {f.name: raw[f.name] for f in fields(ServerSettings) if f.name in raw}
                ch = raw.get("ytdlp_channel", self._default_channel)
                data["ytdlp_channel"] = "nightly" if ch == "nightly" else "stable"
                return ServerSettings(**data)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Failed reading settings file %s: %s", self._path, exc)
        settings = ServerSettings(ytdlp_channel=self._default_channel)
        self._save(settings)
        return settings

    def _save(self, settings: ServerSettings) -> None:
        write_private_file(self._path, json.dumps(settings.to_dict(), indent=2), mode=0o600)

    def get(self) -> ServerSettings:
        return self._settings

    def update(self, **kwargs) -> ServerSettings:
        for key, value in kwargs.items():
            if hasattr(self._settings, key):
                setattr(self._settings, key, value)
        self._save(self._settings)
        return self._settings


def is_valid_http_url(url: object) -> bool:
    if not isinstance(url, str) or not (s := url.strip()) or len(s) > 4096 or any(ch in s for ch in "\r\n\x00\t"):
        return False
    try:
        parsed = urlparse(s)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return port is None or (1 <= port <= 65535)


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id is not None:
            return False
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        if ip in _NAT64_LOCAL_USE:
            return False
        if ip in _NAT64_WELL_KNOWN:
            return is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.sixtofour is not None and not is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None:
            teredo_server, teredo_client = ip.teredo
            if not is_public_ip(teredo_server) or not is_public_ip(teredo_client):
                return False
    blocked = (ip.is_private, ip.is_loopback, ip.is_link_local, ip.is_multicast, ip.is_reserved, ip.is_unspecified)
    return ip.is_global and not any(blocked)


def validate_url_target(
    url: str,
    *,
    allow_private: bool = False,
    allowed_ports: Collection[int] | None = None,
) -> list[str]:
    """Validate an HTTP(S) URL and, unless allow_private=True, verify all resolved IPs are public."""
    if not is_valid_http_url(url):
        raise ValueError("Please enter a valid HTTP or HTTPS URL.")
    parsed = urlparse(url.strip())
    host = parsed.hostname
    if not host:
        raise ValueError("Please enter a valid HTTP or HTTPS URL.")
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    if not (1 <= port <= 65535):
        raise ValueError("Invalid URL port.")
    if allowed_ports is not None and port not in allowed_ports:
        raise ValueError("Disallowed URL port.")
    if allow_private:
        return []

    # Fast-path IP literals without invoking DNS resolution
    literal_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    with suppress(ValueError):
        literal_ip = ipaddress.ip_address(host)
    if literal_ip is not None:
        if not is_public_ip(literal_ip):
            raise ValueError("Private, loopback, or non-public URLs are blocked by server policy.")
        return [str(literal_ip)]

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Could not resolve URL hostname.") from exc
    if not (resolved := list(dict.fromkeys(info[4][0] for info in infos))):
        raise ValueError("Could not resolve URL hostname.")
    for ip_str in resolved:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError("Disallowed URL address.") from exc
        if not is_public_ip(ip):
            raise ValueError("Private, loopback, or non-public URLs are blocked by server policy.")
    return resolved


async def validate_url_target_async(
    url: str,
    *,
    allow_private: bool = False,
    allowed_ports: Collection[int] | None = None,
    timeout: float = DNS_LOOKUP_TIMEOUT_SECONDS,
) -> list[str]:
    """Run validate_url_target in a dedicated bounded DNS executor with a timeout."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(
                _DNS_EXECUTOR,
                lambda: validate_url_target(url, allow_private=allow_private, allowed_ports=allowed_ports),
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        raise ValueError("Timed out resolving URL hostname.") from exc


async def terminate_process_group(
    proc: asyncio.subprocess.Process,
    initial_sig: int = signal.SIGTERM,
    grace_seconds: float = 3.0,
) -> None:
    """Gracefully terminate a process group, escalating SIGINT -> SIGTERM -> SIGKILL and always reaping."""
    if proc.returncode is not None:
        return

    def _signal_group(sig: int) -> bool:
        try:
            os.killpg(proc.pid, sig)
            return True
        except OSError:
            try:
                proc.send_signal(sig)
                return True
            except OSError:
                return False

    if not _signal_group(initial_sig):
        # Child may have already exited before wait() updated returncode; always reap.
        with suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        return

    steps = [(None, grace_seconds)]
    if initial_sig != signal.SIGTERM:
        steps.append((signal.SIGTERM, 3.0))
    if initial_sig != signal.SIGKILL:
        steps.append((signal.SIGKILL, 2.0))
    for sig, timeout in steps:
        if sig is not None and not _signal_group(sig) and sig == signal.SIGKILL:
            with suppress(OSError):
                proc.kill()
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=timeout)
            return
    with suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


async def run_subprocess(
    cmd: list[str],
    timeout: float,
    *,
    max_stdout: int | None = None,
    max_stderr: int | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True, env=env,
    )

    async def _read(stream: asyncio.StreamReader, limit: int | None, strict: bool) -> bytes:
        buf = bytearray()
        while chunk := await stream.read(65536):
            if limit is not None and len(buf) + len(chunk) > limit:
                if strict:
                    raise RuntimeError("Probe output exceeded maximum size limit.")
                chunk = chunk[: max(0, limit - len(buf))]
            buf.extend(chunk)
        return bytes(buf)

    async def _collect() -> tuple[bytes, bytes]:
        assert proc.stdout is not None and proc.stderr is not None
        out_b, err_b = await asyncio.gather(_read(proc.stdout, max_stdout, True), _read(proc.stderr, max_stderr, False))
        await proc.wait()
        return out_b, err_b

    try:
        out_b, err_b = await asyncio.wait_for(_collect(), timeout=timeout)
    except BaseException:
        await terminate_process_group(proc, signal.SIGKILL, grace_seconds=1.0)
        raise
    return proc.returncode or 0, out_b.decode("utf-8", "replace"), err_b.decode("utf-8", "replace")


def is_public_suffix(domain: str) -> bool:
    """Return True if domain is a bare TLD or known multi-label public suffix."""
    d = domain.lower().strip().strip(".")
    parts = d.split(".") if d else []
    if len(parts) < 2 or d in MULTI_LABEL_PUBLIC_SUFFIXES:
        return True
    return len(parts) == 2 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"}


def normalize_site_key(url: str) -> str:
    """Normalize a URL into a fair-scheduling domain key (e.g. youtu.be -> youtube.com)."""
    with suppress(ValueError):
        if host := (urlparse(url).hostname or "").lower().rstrip("."):
            with suppress(ValueError):
                ipaddress.ip_address(host)
                return host
            host = host.removeprefix("www.")
            parts = host.split(".")
            if host in SITE_ALIASES or len(parts) < 3:
                return SITE_ALIASES.get(host, host)
            two = ".".join(parts[-2:])
            if two in SITE_ALIASES:
                return SITE_ALIASES[two]
            is_multi = two in MULTI_LABEL_PUBLIC_SUFFIXES or (
                len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"}
            )
            return ".".join(parts[-3:]) if is_multi else two
    return "unknown"


def parse_timestamp_seconds(value: str | float | int | None) -> float | None:
    """Parse HH:MM:SS, MM:SS, or raw seconds into float seconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Invalid timestamp value.")
    if isinstance(value, (int, float)):
        f = float(value)
        if not math.isfinite(f) or f < 0 or f > MAX_TIMESTAMP_SECONDS:
            raise ValueError("Timestamp out of allowed range.")
        return f
    if not (text := value.strip()):
        return None
    if not (match := TIMESTAMP_RE.match(text)):
        raise ValueError(f"Invalid timestamp format: {value!r} (use HH:MM:SS, MM:SS, or seconds)")
    if (sec := match.group("sec")) is not None:
        val = float(sec)
        if not math.isfinite(val) or val > MAX_TIMESTAMP_SECONDS:
            raise ValueError("Timestamp out of allowed range.")
        return val
    h, m, s = int(match.group("h") or 0), int(match.group("m")), float(match.group("s"))
    if m >= 60 or s >= 60:
        raise ValueError(f"Invalid timestamp value: {value!r}")
    total = h * 3600 + m * 60 + s
    if not math.isfinite(total) or total > MAX_TIMESTAMP_SECONDS:
        raise ValueError("Timestamp out of allowed range.")
    return total


def format_timestamp(seconds: float) -> str:
    total_s, rem_ms = divmod(max(0, int(round(float(seconds) * 1000))), 1000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    frac = f".{rem_ms:03d}".rstrip("0") if rem_ms else ""
    return f"{h:02d}:{m:02d}:{s:02d}{frac}" if h else f"{m:02d}:{s:02d}{frac}"


class ThumbnailSigner:
    """Signs and verifies session-bound HMAC tokens for server-observed thumbnail URLs."""

    MAX_OBSERVED = 4096
    DEFAULT_TTL_SECONDS = 86400

    def __init__(self, secret: bytes, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self._secret, self._ttl = secret, ttl_seconds
        self._lock = threading.Lock()
        self._observed: OrderedDict[tuple[str, str], float] = OrderedDict()

    def _compute_sig(self, session_id: str, url: str, exp: int) -> str:
        msg = f"{session_id}\n{exp}\n{url}".encode("utf-8")
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:32]

    def sign_url(self, session_id: str, url: str, *, ttl_seconds: int | None = None) -> str:
        clean = url.strip()
        exp = int(time.time()) + (ttl_seconds if ttl_seconds is not None else self._ttl)
        sig = self._compute_sig(session_id, clean, exp)
        return f"/api/thumbnail?url={quote(clean, safe='')}&exp={exp}&sig={sig}"

    def register_and_sign(self, session_id: str, url: str | None) -> str | None:
        if not url or not is_valid_http_url(url):
            return None
        clean, now = url.strip(), time.monotonic()
        with self._lock:
            key = (session_id, clean)
            self._observed[key] = now + self._ttl
            self._observed.move_to_end(key)
            while len(self._observed) > self.MAX_OBSERVED:
                self._observed.popitem(last=False)
        return self.sign_url(session_id, clean)

    def sign_if_observed(self, session_id: str, url: str | None) -> str | None:
        if not url or not is_valid_http_url(url):
            return None
        clean, now = url.strip(), time.monotonic()
        with self._lock:
            key = (session_id, clean)
            if (expires := self._observed.get(key)) is None:
                return None
            if now > expires:
                self._observed.pop(key, None)
                return None
            self._observed.move_to_end(key)
        return self.sign_url(session_id, clean)

    def verify(self, session_id: str, url: str, exp: int, sig: str) -> bool:
        if not session_id or not url or not sig or len(sig) != 32 or exp < int(time.time()):
            return False
        return hmac.compare_digest(sig, self._compute_sig(session_id, url.strip(), exp))
