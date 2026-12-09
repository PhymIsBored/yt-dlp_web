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
from dataclasses import dataclass
from pathlib import Path
from typing import Collection, Literal
from urllib.parse import quote, urlparse

logger = logging.getLogger(__name__)

Channel = Literal["stable", "nightly"]

SITE_ALIASES: dict[str, str] = {
    "youtu.be": "youtube.com",
    "m.youtube.com": "youtube.com",
    "music.youtube.com": "youtube.com",
    "youtube-nocookie.com": "youtube.com",
    "x.com": "twitter.com",
    "mobile.twitter.com": "twitter.com",
    "m.twitch.tv": "twitch.tv",
    "m.vimeo.com": "vimeo.com",
    "player.vimeo.com": "vimeo.com",
    "vm.tiktok.com": "tiktok.com",
    "m.tiktok.com": "tiktok.com",
    "m.soundcloud.com": "soundcloud.com",
    "redd.it": "reddit.com",
    "v.redd.it": "reddit.com",
    "i.redd.it": "reddit.com",
    "redditmedia.com": "reddit.com",
    "old.reddit.com": "reddit.com",
    "sh.reddit.com": "reddit.com",
    "new.reddit.com": "reddit.com",
}

# Common 2-label ccTLD & multi-tenant hosting suffixes that must never be collapsed
# into a shared site key or accepted as a standalone cookie domain.
MULTI_LABEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "me.uk",
        "net.uk",
        "com.au",
        "net.au",
        "org.au",
        "edu.au",
        "gov.au",
        "co.jp",
        "ne.jp",
        "or.jp",
        "ac.jp",
        "go.jp",
        "co.nz",
        "org.nz",
        "net.nz",
        "co.kr",
        "or.kr",
        "go.kr",
        "com.br",
        "net.br",
        "org.br",
        "gov.br",
        "com.cn",
        "net.cn",
        "org.cn",
        "com.mx",
        "com.tw",
        "com.hk",
        "com.sg",
        "co.in",
        "org.in",
        "net.in",
        "co.za",
        "org.za",
        "gouv.fr",
        "gv.at",
        "co.at",
        "or.at",
        "github.io",
        "gitlab.io",
        "vercel.app",
        "netlify.app",
        "pages.dev",
        "workers.dev",
        "cloudfront.net",
        "amazonaws.com",
        "herokuapp.com",
        "appspot.com",
        "azurewebsites.net",
        "blogspot.com",
        "wordpress.com",
        "tumblr.com",
        "firebaseapp.com",
        "web.app",
        "fly.dev",
        "onrender.com",
        "railway.app",
        "ngrok.io",
        "ngrok-free.app",
        "trycloudflare.com",
    }
)

TIMESTAMP_RE = re.compile(
    r"^(?:(?P<h>\d+):)?(?P<m>\d{1,2}):(?P<s>\d{1,2}(?:\.\d+)?)$|^(?P<sec>\d+(?:\.\d+)?)$"
)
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


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
        return max(value, minimum)
    except ValueError:
        logger.warning("Invalid integer for %s=%r, using default %d", name, raw, default)
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    logger.warning("Invalid boolean for %s=%r, using default %s", name, raw, default)
    return default


def _env_csv(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return ()
    items = [item.strip().lower() for item in raw.split(",") if item.strip()]
    return tuple(dict.fromkeys(items))


def write_private_file(path: Path, data: bytes | str, mode: int = 0o600) -> None:
    """Atomically write a file created directly with restricted permissions (no 0o644 TOCTOU window)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    tmp = path.parent / f".{path.name}-{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        try:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def sanitize_error_text(text: str, *, extra_redactions: Collection[str] = ()) -> str:
    """Strip internal proxy credentials and container filesystem paths from client-facing errors."""
    if not text:
        return ""
    cleaned = _INTERNAL_PROXY_RE.sub("<internal-proxy>", text)
    for secret in extra_redactions:
        if secret:
            cleaned = cleaned.replace(secret, "<redacted>")
    cleaned = _INTERNAL_PATH_RE.sub("<internal-path>", cleaned)
    return cleaned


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

    @property
    def config_dir(self) -> Path:
        return self.data_dir / "config"

    @property
    def ytdlp_dir(self) -> Path:
        return self.data_dir / "yt-dlp"

    @property
    def ytdlp_bin(self) -> Path:
        return self.ytdlp_dir / "yt-dlp"

    @property
    def session_cookies_dir(self) -> Path:
        return self.data_dir / "session_cookies"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def settings_file(self) -> Path:
        return self.config_dir / "settings.json"

    @property
    def session_secret_file(self) -> Path:
        return self.config_dir / ".session_secret"

    def ensure_directories(self) -> None:
        for path in (
            self.config_dir,
            self.downloads_dir,
            self.ytdlp_dir,
            self.session_cookies_dir,
            self.tmp_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.session_cookies_dir, 0o700)
        except OSError:
            pass


def load_config() -> AppConfig:
    raw_channel = os.environ.get("YTDLP_CHANNEL", "stable").strip().lower()
    default_channel: Channel = "nightly" if raw_channel == "nightly" else "stable"

    data_dir = Path(os.environ.get("DATA_DIR", "./data")).resolve()
    raw_downloads = os.environ.get("DOWNLOADS_DIR", "").strip()
    downloads_dir = Path(raw_downloads).resolve() if raw_downloads else (data_dir / "downloads")

    cfg = AppConfig(
        port=_env_int("PORT", 5000, minimum=1),
        data_dir=data_dir,
        downloads_dir=downloads_dir,
        cookies_dir=Path(os.environ.get("COOKIES_DIR", "./cookies")).resolve(),
        ytdlp_seed_path=Path(os.environ.get("YTDLP_SEED_PATH", "/opt/yt-dlp/yt-dlp")),
        default_channel=default_channel,
        update_cron=os.environ.get("YTDLP_UPDATE_CRON", "0 4 * * *").strip() or "0 4 * * *",
        max_concurrent_downloads=_env_int("MAX_CONCURRENT_DOWNLOADS", 4, minimum=1),
        max_concurrent_per_site=_env_int("MAX_CONCURRENT_PER_SITE", 2, minimum=1),
        max_concurrent_transcodes=_env_int("MAX_CONCURRENT_TRANSCODES", 1, minimum=1),
        transcode_threads=_env_int("TRANSCODE_THREADS", 0, minimum=0),
        transcode_recommend_mb=_env_int("TRANSCODE_RECOMMEND_MB", 250, minimum=1),
        max_live_duration_seconds=_env_int("MAX_LIVE_DURATION_SECONDS", 14400, minimum=60),
        ready_ttl_seconds=_env_int("READY_TTL_SECONDS", 1800, minimum=60),
        cancelled_ttl_seconds=_env_int("CANCELLED_TTL_SECONDS", 3600, minimum=60),
        active_ttl_seconds=_env_int("ACTIVE_TTL_SECONDS", 21600, minimum=300),
        cleanup_interval_seconds=_env_int("CLEANUP_INTERVAL_SECONDS", 300, minimum=10),
        session_cookie_ttl_days=_env_int("SESSION_COOKIE_TTL_DAYS", 30, minimum=1),
        log_level=os.environ.get("LOG_LEVEL", "INFO").strip().upper(),
        allow_private_urls=_env_bool("ALLOW_PRIVATE_URLS", False),
        allow_settings_update=_env_bool("ALLOW_SETTINGS_UPDATE", True),
        max_download_filesize_mb=_env_int("MAX_DOWNLOAD_FILESIZE_MB", 16384, minimum=0),
        min_free_disk_mb=_env_int("MIN_FREE_DISK_MB", 256, minimum=0),
        transcode_timeout_seconds=_env_int("TRANSCODE_TIMEOUT_SECONDS", 7200, minimum=60),
        allowed_hosts=_env_csv("ALLOWED_HOSTS"),
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1").strip() or "127.0.0.1",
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
        return {
            "ytdlp_channel": self.ytdlp_channel,
            "ytdlp_version": self.ytdlp_version,
            "last_update_at": self.last_update_at,
            "last_update_status": self.last_update_status,
            "last_update_message": self.last_update_message,
        }


class SettingsStore:
    def __init__(self, settings_file: Path, default_channel: Channel) -> None:
        self._path = settings_file
        self._default_channel = default_channel
        self._settings = self._load()

    def _load(self) -> ServerSettings:
        if self._path.is_file():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                ch = raw.get("ytdlp_channel", self._default_channel)
                channel: Channel = "nightly" if ch == "nightly" else "stable"
                return ServerSettings(
                    ytdlp_channel=channel,
                    ytdlp_version=raw.get("ytdlp_version"),
                    last_update_at=raw.get("last_update_at"),
                    last_update_status=raw.get("last_update_status", "idle"),
                    last_update_message=raw.get("last_update_message"),
                )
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


def is_valid_http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    url = url.strip()
    if not url or len(url) > 4096 or any(ch in url for ch in "\r\n\x00\t"):
        return False
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id is not None:
            return False
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        if ip in _NAT64_LOCAL_USE:
            return False
        if ip in _NAT64_WELL_KNOWN:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            return is_public_ip(embedded)
        if ip.sixtofour is not None and not is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None:
            teredo_server, teredo_client = ip.teredo
            if not is_public_ip(teredo_server) or not is_public_ip(teredo_client):
                return False
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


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
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if not is_public_ip(literal_ip):
            raise ValueError("Private, loopback, or non-public URLs are blocked by server policy.")
        return [str(literal_ip)]

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Could not resolve URL hostname.") from exc
    if not infos:
        raise ValueError("Could not resolve URL hostname.")

    resolved_ips: list[str] = []
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError("Disallowed URL address.") from exc
        if not is_public_ip(ip):
            raise ValueError("Private, loopback, or non-public URLs are blocked by server policy.")
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)
    return resolved_ips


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
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass
        return

    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
        return
    except asyncio.TimeoutError:
        pass

    if initial_sig != signal.SIGTERM:
        _signal_group(signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            pass

    if initial_sig != signal.SIGKILL:
        if not _signal_group(signal.SIGKILL):
            try:
                proc.kill()
            except OSError:
                pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


def is_public_suffix(domain: str) -> bool:
    """Return True if domain is a bare TLD or known multi-label public suffix."""
    d = domain.lower().strip().strip(".")
    if not d:
        return True
    parts = d.split(".")
    if len(parts) < 2:
        return True
    if d in MULTI_LABEL_PUBLIC_SUFFIXES:
        return True
    if len(parts) == 2 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"}:
        return True
    return False


def normalize_site_key(url: str) -> str:
    """Normalize a URL into a fair-scheduling domain key (e.g. youtu.be -> youtube.com)."""
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return "unknown"
    if not host:
        return "unknown"
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    if host.startswith("www."):
        host = host[4:]
    if host in SITE_ALIASES:
        return SITE_ALIASES[host]
    parts = host.split(".")
    if len(parts) >= 3:
        two_part = ".".join(parts[-2:])
        if two_part in SITE_ALIASES:
            return SITE_ALIASES[two_part]
        if two_part in MULTI_LABEL_PUBLIC_SUFFIXES:
            return ".".join(parts[-3:])
        # Handle other common 2-level ccTLDs like co.xx / com.xx / org.xx / net.xx / gov.xx / ac.xx
        if len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"}:
            return ".".join(parts[-3:])
        return two_part
    return host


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
    text = value.strip()
    if not text:
        return None
    match = TIMESTAMP_RE.match(text)
    if not match:
        raise ValueError(f"Invalid timestamp format: {value!r} (use HH:MM:SS, MM:SS, or seconds)")
    if match.group("sec") is not None:
        val = float(match.group("sec"))
        if not math.isfinite(val) or val > MAX_TIMESTAMP_SECONDS:
            raise ValueError("Timestamp out of allowed range.")
        return val
    hours = int(match.group("h") or 0)
    minutes = int(match.group("m"))
    seconds = float(match.group("s"))
    if minutes >= 60 or seconds >= 60:
        raise ValueError(f"Invalid timestamp value: {value!r}")
    total = hours * 3600 + minutes * 60 + seconds
    if not math.isfinite(total) or total > MAX_TIMESTAMP_SECONDS:
        raise ValueError("Timestamp out of allowed range.")
    return total


def format_timestamp(seconds: float) -> str:
    ms = max(0, int(round(float(seconds) * 1000)))
    total_s, rem_ms = divmod(ms, 1000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    frac = f".{rem_ms:03d}".rstrip("0") if rem_ms else ""
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}{frac}"
    return f"{m:02d}:{s:02d}{frac}"


class ThumbnailSigner:
    """Signs and verifies session-bound HMAC tokens for server-observed thumbnail URLs."""

    MAX_OBSERVED = 4096
    DEFAULT_TTL_SECONDS = 86400

    def __init__(self, secret: bytes, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self._secret = secret
        self._ttl = ttl_seconds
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
        clean = url.strip()
        now = time.monotonic()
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
        clean = url.strip()
        now = time.monotonic()
        with self._lock:
            key = (session_id, clean)
            expires = self._observed.get(key)
            if expires is None:
                return None
            if now > expires:
                self._observed.pop(key, None)
                return None
            self._observed.move_to_end(key)
        return self.sign_url(session_id, clean)

    def verify(self, session_id: str, url: str, exp: int, sig: str) -> bool:
        if not session_id or not url or not sig or len(sig) != 32:
            return False
        if exp < int(time.time()):
            return False
        expected = self._compute_sig(session_id, url.strip(), exp)
        return hmac.compare_digest(sig, expected)

