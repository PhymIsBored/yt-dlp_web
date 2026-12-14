from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import os
import re
import signal
import socket
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

logger = logging.getLogger(__name__)
Channel = Literal["stable", "nightly"]

_ALIAS_GROUPS = {
    "youtube.com": "youtu.be m.youtube.com music.youtube.com youtube-nocookie.com",
    "twitter.com": "x.com mobile.twitter.com", "twitch.tv": "m.twitch.tv", "soundcloud.com": "m.soundcloud.com",
    "vimeo.com": "m.vimeo.com player.vimeo.com", "tiktok.com": "vm.tiktok.com m.tiktok.com",
    "reddit.com": "redd.it v.redd.it i.redd.it redditmedia.com old.reddit.com sh.reddit.com new.reddit.com",
}
SITE_ALIASES: dict[str, str] = {alias: target for target, names in _ALIAS_GROUPS.items() for alias in names.split()}
TIMESTAMP_RE = re.compile(r"^(?:(?P<h>\d+):)?(?P<m>\d{1,2}):(?P<s>\d{1,2}(?:\.\d+)?)$|^(?P<sec>\d+(?:\.\d+)?)$")
_BOOL_VALUES = {**dict.fromkeys(("1", "true", "yes", "on"), True), **dict.fromkeys(("0", "false", "no", "off"), False)}
_INT_SETTINGS: dict[str, tuple[int, int]] = {
    "port": (5000, 1), "max_concurrent_downloads": (4, 1), "max_concurrent_per_site": (2, 1),
    "max_concurrent_transcodes": (1, 1), "transcode_threads": (0, 0), "transcode_recommend_mb": (250, 1),
    "max_live_duration_seconds": (14400, 60), "ready_ttl_seconds": (1800, 60),
    "cancelled_ttl_seconds": (3600, 60), "active_ttl_seconds": (21600, 300),
    "cleanup_interval_seconds": (300, 10), "session_cookie_ttl_days": (30, 1),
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

def atomic_write(path: Path, data: str | bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}-{uuid.uuid4().hex}.tmp"
    raw = data.encode("utf-8") if isinstance(data, str) else data
    if mode is None:
        tmp.write_bytes(raw)
    else:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as fh:
            fh.write(raw)
    os.replace(tmp, path)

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
        atomic_write(self._path, json.dumps(settings.to_dict(), indent=2))
    def get(self) -> ServerSettings:
        return self._settings
    def update(self, **kwargs) -> ServerSettings:
        for key, value in kwargs.items():
            if hasattr(self._settings, key):
                setattr(self._settings, key, value)
        self._save(self._settings)
        return self._settings

def is_valid_http_url(url: object) -> bool:
    if not isinstance(url, str) or not (s := url.strip()) or len(s) > 4096 or any(c in s for c in "\r\n\x00"):
        return False
    with suppress(ValueError):
        parsed = urlparse(s)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    return False

def validate_url_target(url: str, *, allow_private: bool = False) -> list[str]:
    if not is_valid_http_url(url):
        raise ValueError("Please enter a valid HTTP or HTTPS URL.")
    if allow_private:
        return []
    parsed = urlparse(url.strip())
    port, infos = parsed.port or (443 if parsed.scheme == "https" else 80), []
    with suppress(OSError):
        infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    if not (resolved := list(dict.fromkeys(info[4][0] for info in infos))):
        raise ValueError("Could not resolve URL hostname.")
    for ip_str in resolved:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError("Disallowed URL address.") from exc
        ip = getattr(ip, "ipv4_mapped", None) or ip
        blocked = (ip.is_private, ip.is_loopback, ip.is_link_local, ip.is_multicast, ip.is_reserved, ip.is_unspecified)
        if not ip.is_global or any(blocked):
            raise ValueError("Private, loopback, or non-public URLs are blocked by server policy.")
    return resolved

async def terminate_process_group(
    proc: asyncio.subprocess.Process, initial_sig: int = signal.SIGTERM, grace_seconds: float = 3.0,
) -> None:
    if proc.returncode is not None:
        return
    steps = [(initial_sig, grace_seconds)]
    steps += [s for s in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)) if initial_sig not in (s[0], signal.SIGKILL)]
    for idx, (sig, timeout) in enumerate(steps):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            try:
                proc.send_signal(sig)
            except OSError:
                if idx == 0:
                    return
        with suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=timeout)
            return

async def run_subprocess(
    cmd: list[str], timeout: float, *, max_stdout: int | None = None, max_stderr: int | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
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

def normalize_site_key(url: str) -> str:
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
            is_cc = len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"}
            return ".".join(parts[-3:]) if is_cc else two
    return "unknown"

def parse_timestamp_seconds(value: str | float | int | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError("Timestamp cannot be negative")
        return float(value)
    if not (text := value.strip()):
        return None
    if not (match := TIMESTAMP_RE.match(text)):
        raise ValueError(f"Invalid timestamp format: {value!r} (use HH:MM:SS, MM:SS, or seconds)")
    if (sec := match.group("sec")) is not None:
        return float(sec)
    h, m, s = int(match.group("h") or 0), int(match.group("m")), float(match.group("s"))
    if m >= 60 or s >= 60:
        raise ValueError(f"Invalid timestamp value: {value!r}")
    return h * 3600 + m * 60 + s

def format_timestamp(seconds: float) -> str:
    total_s, rem_ms = divmod(max(0, int(round(float(seconds) * 1000))), 1000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    frac = f".{rem_ms:03d}".rstrip("0") if rem_ms else ""
    return f"{h:02d}:{m:02d}:{s:02d}{frac}" if h else f"{m:02d}:{s:02d}{frac}"
