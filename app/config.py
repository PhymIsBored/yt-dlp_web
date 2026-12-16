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
import shutil
import signal
import socket
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Collection
from contextlib import suppress
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Literal, TypeVar
from urllib.parse import ParseResult, quote, urlparse

T = TypeVar("T")
logger = logging.getLogger(__name__)
Channel = Literal["stable", "nightly"]
_ALIAS_GROUPS = {
    "youtube.com": "youtu.be m.youtube.com music.youtube.com youtube-nocookie.com",
    "twitter.com": "x.com mobile.twitter.com",
    "twitch.tv": "m.twitch.tv",
    "soundcloud.com": "m.soundcloud.com",
    "vimeo.com": "m.vimeo.com player.vimeo.com",
    "tiktok.com": "vm.tiktok.com m.tiktok.com",
    "reddit.com": "redd.it v.redd.it i.redd.it redditmedia.com old.reddit.com sh.reddit.com new.reddit.com",
}
SITE_ALIASES = {a: t for t, names in _ALIAS_GROUPS.items() for a in names.split()}
MULTI_LABEL_PUBLIC_SUFFIXES = frozenset(
    (
        "co.uk org.uk ac.uk gov.uk me.uk net.uk com.au net.au org.au edu.au gov.au"
        " co.jp ne.jp or.jp ac.jp go.jp co.nz org.nz net.nz co.kr or.kr go.kr"
        " com.br net.br org.br gov.br com.cn net.cn org.cn com.mx com.tw com.hk"
        " com.sg co.in org.in net.in co.za org.za gouv.fr gv.at co.at or.at"
        " github.io gitlab.io vercel.app netlify.app pages.dev workers.dev"
        " cloudfront.net amazonaws.com herokuapp.com appspot.com azurewebsites.net"
        " blogspot.com wordpress.com tumblr.com firebaseapp.com web.app fly.dev"
        " onrender.com railway.app ngrok.io ngrok-free.app trycloudflare.com"
    ).split()
)
TIMESTAMP_RE = re.compile(r"^(?:(?P<h>\d+):)?(?P<m>\d{1,2}):(?P<s>\d{1,2}(?:\.\d+)?)$|^(?P<sec>\d+(?:\.\d+)?)$")
MAX_TIMESTAMP_SECONDS, DNS_LOOKUP_TIMEOUT_SECONDS = 7 * 86400.0, 8.0
_NAT64_WELL_KNOWN, _NAT64_LOCAL_USE = ipaddress.IPv6Network("64:ff9b::/96"), ipaddress.IPv6Network("64:ff9b:1::/48")
_DNS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="dns-validate")
_INTERNAL_PROXY_RE = re.compile(r"https?://ytdlp:[^@\s]+@127\.0\.0\.1:\d+")
_INTERNAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._~:/-])(?:/(?:data|downloads|opt/yt-dlp|cookies|app|tmp))/[^\s'\":,;)\]]+"
)
_LINE_SPLIT_RE = re.compile(rb"[\r\n]+")
_BOOLS = {**dict.fromkeys(("1", "true", "yes", "on"), True), **dict.fromkeys(("0", "false", "no", "off"), False)}
_INTS = dict(
    port=(5000, 1),
    max_concurrent_downloads=(4, 1),
    max_concurrent_per_site=(2, 1),
    max_concurrent_transcodes=(1, 1),
    transcode_threads=(0, 0),
    transcode_recommend_mb=(250, 1),
    max_live_duration_seconds=(14400, 60),
    ready_ttl_seconds=(1800, 60),
    cancelled_ttl_seconds=(3600, 60),
    active_ttl_seconds=(21600, 300),
    cleanup_interval_seconds=(300, 10),
    session_cookie_ttl_days=(30, 1),
    max_download_filesize_mb=(16384, 0),
    min_free_disk_mb=(256, 0),
    transcode_timeout_seconds=(7200, 60),
)


def check(cond: object, msg: str, exc: type[Exception] = ValueError) -> None:
    if not cond:
        raise exc(msg)


def require(val: T | None, msg: str, exc: type[Exception] = ValueError) -> T:
    if not val:
        raise exc(msg)
    return val


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    if raw := os.environ.get(name, "").strip():
        try:
            return max(int(raw), minimum)
        except ValueError:
            logger.warning("Invalid integer for %s=%r, using default %d", name, raw, default)
    return default


def write_private_file(path: Path, data: bytes | str, mode: int = 0o600, *, exclusive: bool = False) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}-{uuid.uuid4().hex}.tmp"
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as fh:
            fh.write(data.encode("utf-8") if isinstance(data, str) else data)
        os.chmod(tmp, mode)
        try:
            (os.link if exclusive else os.replace)(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def hmac_sig(secret: bytes, msg: str) -> str:
    return hmac.new(secret, msg.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def format_host_port(host: str, port: int, default: int | None = None) -> str:
    return f"{f'[{host}]' if ':' in host else host}{f':{port}' if port != default else ''}"


def sanitize_error_text(text: str, *, extra_redactions: Collection[str] = ()) -> str:
    cleaned = _INTERNAL_PROXY_RE.sub("<internal-proxy>", text or "")
    for secret in filter(None, extra_redactions):
        cleaned = cleaned.replace(secret, "<redacted>")
    return _INTERNAL_PATH_RE.sub("<internal-path>", cleaned)


def sanitize_thumbnail(val: object) -> str | None:
    return s if isinstance(val, str) and (s := val.strip()) and len(s) <= 2048 and parse_http_url(s) else None


def parse_positive_float(val: object, *, allow_str: bool = False) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float, str) if allow_str else (int, float)):
        return None
    with suppress(ValueError):
        if math.isfinite(num := float(val)) and num > 0:
            return num
    return None


def _subpath(rel: str) -> property:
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
    def env(k: str, d: str = "") -> str:
        return os.environ.get(k, d).strip()

    def _bool(k: str, d: bool) -> bool:
        if (v := env(k).lower()) and v not in _BOOLS:
            logger.warning("Invalid boolean for %s=%r, using default %s", k, v, d)
        return _BOOLS.get(v, d)

    data_dir, raw_dl = Path(os.environ.get("DATA_DIR", "./data")).resolve(), env("DOWNLOADS_DIR")
    cfg = AppConfig(
        data_dir=data_dir,
        downloads_dir=Path(raw_dl).resolve() if raw_dl else data_dir / "downloads",
        cookies_dir=Path(os.environ.get("COOKIES_DIR", "./cookies")).resolve(),
        ytdlp_seed_path=Path(os.environ.get("YTDLP_SEED_PATH", "/opt/yt-dlp/yt-dlp")),
        default_channel="nightly" if env("YTDLP_CHANNEL", "stable").lower() == "nightly" else "stable",
        update_cron=env("YTDLP_UPDATE_CRON", "0 4 * * *") or "0 4 * * *",
        **{k: _env_int(k.upper(), d, m) for k, (d, m) in _INTS.items()},
        log_level=env("LOG_LEVEL", "INFO").upper(),
        allow_private_urls=_bool("ALLOW_PRIVATE_URLS", False),
        allow_settings_update=_bool("ALLOW_SETTINGS_UPDATE", True),
        allowed_hosts=tuple(dict.fromkeys(x.strip().lower() for x in env("ALLOWED_HOSTS").split(",") if x.strip())),
        forwarded_allow_ips=env("FORWARDED_ALLOW_IPS", "127.0.0.1") or "127.0.0.1",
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
    def __init__(self, path: Path, default_channel: Channel) -> None:
        self._path, self._settings = path, None
        if path.is_file():
            try:
                raw = json.loads(path.read_text("utf-8"))
                data = {f.name: raw[f.name] for f in fields(ServerSettings) if f.name in raw}
                self._settings = ServerSettings(
                    **{
                        **data,
                        "ytdlp_channel": "nightly"
                        if raw.get("ytdlp_channel", default_channel) == "nightly"
                        else "stable",
                    }
                )
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Failed reading settings file %s: %s", path, exc)
        if self._settings is None:
            self._settings = ServerSettings(ytdlp_channel=default_channel)
            write_private_file(path, json.dumps(self._settings.to_dict(), indent=2))

    def get(self):
        return self._settings

    def update(self, **kwargs):
        for k, v in kwargs.items():
            if hasattr(self._settings, k):
                setattr(self._settings, k, v)
        write_private_file(self._path, json.dumps(self._settings.to_dict(), indent=2))
        return self._settings


def parse_http_url(url: object) -> tuple[str, str, int, ParseResult] | None:
    if not isinstance(url, str) or not (s := url.strip()) or len(s) > 4096 or any(c in s for c in "\r\n\x00\t"):
        return None
    with suppress(ValueError):
        p = urlparse(s)
        eff = (443 if p.scheme == "https" else 80) if p.port is None else p.port
        if (
            p.scheme in {"http", "https"}
            and p.hostname
            and p.username is None
            and p.password is None
            and 1 <= eff <= 65535
        ):
            return p.scheme, p.hostname, eff, p
    return None


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id is not None or ip in _NAT64_LOCAL_USE:
            return False
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        if ip in _NAT64_WELL_KNOWN:
            return is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if (ip.sixtofour and not is_public_ip(ip.sixtofour)) or (ip.teredo and not all(map(is_public_ip, ip.teredo))):
            return False
    return ip.is_global and not any(
        (ip.is_private, ip.is_loopback, ip.is_link_local, ip.is_multicast, ip.is_reserved, ip.is_unspecified)
    )


def validate_url_target(
    url: str, *, allow_private: bool = False, allowed_ports: Collection[int] | None = None
) -> list[str]:
    _, host, port, _ = require(parse_http_url(url), "Please enter a valid HTTP or HTTPS URL.")
    check(allowed_ports is None or port in allowed_ports, "Disallowed URL port.")
    if allow_private:
        return []
    try:
        resolved = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            resolved = list(dict.fromkeys(i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        except OSError as exc:
            raise ValueError("Could not resolve URL hostname.") from exc
    check(resolved, "Could not resolve URL hostname.")
    for ip_str in resolved:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError("Disallowed URL address.") from exc
        check(is_public_ip(ip), "Private, loopback, or non-public URLs are blocked by server policy.")
    return resolved


async def validate_url_target_async(
    url: str,
    *,
    allow_private: bool = False,
    allowed_ports: Collection[int] | None = None,
    timeout: float = DNS_LOOKUP_TIMEOUT_SECONDS,
) -> list[str]:
    try:
        return await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(
                _DNS_EXECUTOR,
                lambda: validate_url_target(url, allow_private=allow_private, allowed_ports=allowed_ports),
            ),
            timeout,
        )
    except TimeoutError as exc:
        raise ValueError("Timed out resolving URL hostname.") from exc


def sweep_dir(
    directory: Path, *, skip: Collection[str] = (), min_age: float = 0.0, now: float = 0.0, prefix: str = ""
) -> int:
    removed = 0
    if directory.is_dir():
        with suppress(OSError):
            for e in list(directory.iterdir()):
                if e.name not in skip and (not prefix or e.name.startswith(prefix)):
                    with suppress(OSError):
                        if not min_age or now - e.stat().st_mtime > min_age:
                            (shutil.rmtree if e.is_dir() and not e.is_symlink() else Path.unlink)(e)
                            removed += 1
    return removed


async def cancel_tasks(*tasks: asyncio.Task | None, timeout: float | None = None) -> None:
    if live := [t for t in tasks if t and not t.done()]:
        for t in live:
            t.cancel()
        coro = asyncio.gather(*live, return_exceptions=True)
        with suppress(TimeoutError):
            await (asyncio.wait_for(coro, timeout) if timeout is not None else coro)


async def read_stream_capped(stream: asyncio.StreamReader, limit: int | None = None, strict: bool = False) -> bytes:
    buf = bytearray()
    while chunk := await stream.read(65536):
        if limit is not None and len(buf) + len(chunk) > limit:
            check(not strict, "Probe output exceeded maximum size limit.", RuntimeError)
            chunk = chunk[: max(0, limit - len(buf))]
        buf.extend(chunk)
    return bytes(buf)


async def iter_lines(stream: asyncio.StreamReader):
    buf = b""
    while chunk := await stream.read(4096):
        buf += chunk
        if b"\r" in buf or b"\n" in buf:
            *parts, buf = _LINE_SPLIT_RE.split(buf)
        elif len(buf) > 16384:
            parts, buf = [buf], b""
        else:
            continue
        for p in parts:
            if text := p.decode("utf-8", "replace").strip():
                yield text
    if text := buf.decode("utf-8", "replace").strip():
        yield text


async def terminate_process_group(
    proc: asyncio.subprocess.Process, initial_sig: int = signal.SIGTERM, grace_seconds: float = 3.0
) -> None:
    if proc.returncode is not None:
        return

    def _sig(s: int) -> bool:
        for fn in (lambda: os.killpg(proc.pid, s), lambda: proc.send_signal(s)):
            with suppress(OSError):
                fn()
                return True
        return False

    plan = (
        *(
            [
                (None, grace_seconds),
                *([(signal.SIGTERM, 3.0)] if initial_sig != signal.SIGTERM else []),
                *([(signal.SIGKILL, 2.0)] if initial_sig != signal.SIGKILL else []),
            ]
            if _sig(initial_sig)
            else []
        ),
        (None, 2.0),
    )
    for s, wait in plan:
        if s is not None and not _sig(s) and s == signal.SIGKILL:
            with suppress(OSError):
                proc.kill()
        with suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), wait)
            return


async def run_subprocess(
    cmd: list[str],
    timeout: float,
    *,
    max_stdout: int | None = None,
    max_stderr: int | None = None,
    strict_stdout: bool = False,
    env: dict[str, str] | None = None,
    on_proc=None,
    kill_sig: int = signal.SIGKILL,
    grace: float = 1.0,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True, env=env
    )
    if on_proc:
        on_proc(proc)
    try:
        async with asyncio.timeout(timeout):
            out_b, err_b = await asyncio.gather(
                read_stream_capped(proc.stdout, max_stdout, strict_stdout), read_stream_capped(proc.stderr, max_stderr)
            )  # type: ignore[arg-type]
            await proc.wait()
    except BaseException:
        await terminate_process_group(proc, kill_sig, grace)
        raise
    return proc.returncode or 0, out_b.decode("utf-8", "replace"), err_b.decode("utf-8", "replace")


def is_public_suffix(domain: str) -> bool:
    d = domain.lower().strip(" .")
    p = d.split(".") if d else []
    return (
        len(p) < 2
        or d in MULTI_LABEL_PUBLIC_SUFFIXES
        or (len(p) == 2 and len(p[1]) == 2 and p[0] in {"co", "com", "org", "net", "gov", "ac"})
    )


def normalize_site_key(url: str) -> str:
    with suppress(ValueError):
        if host := (urlparse(url).hostname or "").lower().rstrip("."):
            try:
                ipaddress.ip_address(host)
                return host
            except ValueError:
                pass
            parts = (host := host.removeprefix("www.")).split(".")
            if host in SITE_ALIASES or len(parts) < 3:
                return SITE_ALIASES.get(host, host)
            two = ".".join(parts[-2:])
            return SITE_ALIASES.get(two, ".".join(parts[-3:]) if is_public_suffix(two) else two)
    return "unknown"


def parse_timestamp_seconds(value: str | float | None) -> float | None:
    if value is None:
        return None
    check(not isinstance(value, bool), "Invalid timestamp value.")
    if isinstance(value, (int, float)):
        total = float(value)
    elif not (text := value.strip()):
        return None
    elif (
        m := require(TIMESTAMP_RE.match(text), f"Invalid timestamp format: {value!r} (use HH:MM:SS, MM:SS, or seconds)")
    )["sec"] is not None:
        total = float(m["sec"])
    else:
        h = int(m["h"] or 0)
        mn = int(m["m"])
        s = float(m["s"])
        check(mn < 60 and s < 60, f"Invalid timestamp value: {value!r}")
        total = h * 3600 + mn * 60 + s
    check(math.isfinite(total) and 0 <= total <= MAX_TIMESTAMP_SECONDS, "Timestamp out of allowed range.")
    return total


def format_timestamp(seconds: float) -> str:
    total_s, ms = divmod(max(0, int(round(float(seconds) * 1000))), 1000)
    h, (m, s) = total_s // 3600, divmod(total_s % 3600, 60)
    frac = f".{ms:03d}".rstrip("0") if ms else ""
    return f"{h:02d}:{m:02d}:{s:02d}{frac}" if h else f"{m:02d}:{s:02d}{frac}"


class ThumbnailSigner:
    def __init__(self, secret: bytes, ttl_seconds: int = 86400) -> None:
        self._secret, self._ttl, self._lock, self._obs = secret, ttl_seconds, threading.Lock(), OrderedDict()

    def sign_url(self, sid: str, url: str) -> str:
        clean, exp = url.strip(), int(time.time()) + self._ttl
        sig = hmac_sig(self._secret, f"{sid}\n{exp}\n{clean}")
        return f"/api/thumbnail?url={quote(clean, safe='')}&exp={exp}&sig={sig}"

    def _track(self, sid: str, url: str | None, *, register: bool) -> str | None:
        if not (url and parse_http_url(url)):
            return None
        clean, now = url.strip(), time.monotonic()
        key = (sid, clean)
        with self._lock:
            if register:
                self._obs[key] = now + self._ttl
                self._obs.move_to_end(key)
                while len(self._obs) > 4096:
                    self._obs.popitem(last=False)
            elif (exp := self._obs.get(key)) is None or now > exp:
                self._obs.pop(key, None)
                return None
            else:
                self._obs.move_to_end(key)
        return self.sign_url(sid, clean)

    def register_and_sign(self, sid: str, url: str | None) -> str | None:
        return self._track(sid, url, register=True)

    def sign_if_observed(self, sid: str, url: str | None) -> str | None:
        return self._track(sid, url, register=False)

    def verify(self, sid: str, url: str, exp: int, sig: str) -> bool:
        return bool(
            sid
            and url
            and len(sig or "") == 32
            and exp >= int(time.time())
            and hmac.compare_digest(sig, hmac_sig(self._secret, f"{sid}\n{exp}\n{url.strip()}"))
        )
