from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import signal
import socket
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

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

TIMESTAMP_RE = re.compile(
    r"^(?:(?P<h>\d+):)?(?P<m>\d{1,2}):(?P<s>\d{1,2}(?:\.\d+)?)$|^(?P<sec>\d+(?:\.\d+)?)$"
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
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.parent / f".settings-{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(settings.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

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
    if not url or len(url) > 4096 or any(ch in url for ch in "\r\n\x00"):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def validate_url_target(url: str, *, allow_private: bool = False) -> list[str]:
    """Validate an HTTP(S) URL and, unless allow_private=True, verify all resolved IPs are public."""
    if not is_valid_http_url(url):
        raise ValueError("Please enter a valid HTTP or HTTPS URL.")
    if allow_private:
        return []
    parsed = urlparse(url.strip())
    host = parsed.hostname
    if not host:
        raise ValueError("Please enter a valid HTTP or HTTPS URL.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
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


async def terminate_process_group(
    proc: asyncio.subprocess.Process,
    initial_sig: int = signal.SIGTERM,
    grace_seconds: float = 3.0,
) -> None:
    """Gracefully terminate a process group, escalating SIGINT -> SIGTERM -> SIGKILL and reaping."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, initial_sig)
    except OSError:
        try:
            proc.send_signal(initial_sig)
        except OSError:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
        return
    except asyncio.TimeoutError:
        pass

    if initial_sig != signal.SIGTERM:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            pass

    if initial_sig != signal.SIGKILL:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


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
        # Handle common 2-level ccTLDs like co.uk / com.au
        if len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"}:
            return ".".join(parts[-3:])
        return two_part
    return host


def parse_timestamp_seconds(value: str | float | int | None) -> float | None:
    """Parse HH:MM:SS, MM:SS, or raw seconds into float seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError("Timestamp cannot be negative")
        return float(value)
    text = value.strip()
    if not text:
        return None
    match = TIMESTAMP_RE.match(text)
    if not match:
        raise ValueError(f"Invalid timestamp format: {value!r} (use HH:MM:SS, MM:SS, or seconds)")
    if match.group("sec") is not None:
        return float(match.group("sec"))
    hours = int(match.group("h") or 0)
    minutes = int(match.group("m"))
    seconds = float(match.group("s"))
    if minutes >= 60 or seconds >= 60:
        raise ValueError(f"Invalid timestamp value: {value!r}")
    return hours * 3600 + minutes * 60 + seconds


def format_timestamp(seconds: float) -> str:
    ms = max(0, int(round(float(seconds) * 1000)))
    total_s, rem_ms = divmod(ms, 1000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    frac = f".{rem_ms:03d}".rstrip("0") if rem_ms else ""
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}{frac}"
    return f"{m:02d}:{s:02d}{frac}"
