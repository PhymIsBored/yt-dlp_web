from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
import zlib
from collections import Counter
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse

from app.config import (
    check,
    is_public_suffix,
    normalize_site_key,
    require,
    write_private_file,
)

MAX_COOKIE_FILE_BYTES = 2 * 1024 * 1024
MAX_COOKIES_PER_SESSION = 50
MAX_COOKIE_UPLOAD_FILES = 20
MAX_TOTAL_COOKIE_SESSIONS = 1000
MAX_TOTAL_COOKIE_BYTES = 100 * 1024 * 1024
_LOCK_STRIPES = 64
SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EXPIRES_RE = re.compile(r"^(?:|-1|[0-9]+(?:\.[0-9]+)?)$")
DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
COMPANION_AUTH_DOMAINS = {
    k: frozenset(v.split())
    for k, v in {
        "youtube.com": "google.com googlevideo.com ytimg.com",
        "twitter.com": "x.com twimg.com",
        "reddit.com": "redd.it redditmedia.com",
        "twitch.tv": "jtvnw.net ttvnw.net",
        "vimeo.com": "vimeocdn.com",
        "instagram.com": "facebook.com cdninstagram.com",
        "tiktok.com": "tiktokv.com tiktokcdn.com",
        "bilibili.com": "b23.tv bilivideo.com",
    }.items()
}
ParsedCookie = NamedTuple("ParsedCookie", [("raw_line", str), ("domain", str), ("path", str), ("name", str)])


@dataclass
class CookieFileInfo:
    id: str
    scope: str
    filename: str
    domains: list[str]
    cookie_count: int
    size: int
    enabled: bool
    readonly: bool

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def build(cls, sc: str, name: str, es: list[ParsedCookie], sz: int, en: bool) -> CookieFileInfo:
        return cls(f"{sc}:{name}", sc, name, extract_display_domains(es), len(es), sz, en, sc == "shared")


def _is_reg(p: Path) -> bool:
    return not p.is_symlink() and p.is_file()


def is_valid_cookie_domain(raw: str) -> bool:
    if not raw or any(c in raw for c in " \t\r\n@/:\\"):
        return False
    d = raw.strip().lower().removeprefix(".")
    return (
        0 < len(d) <= 253
        and not d.endswith(".")
        and len(lbs := d.split(".")) >= 2
        and all(DNS_LABEL_RE.fullmatch(x) for x in lbs)
        and not is_public_suffix(d)
    )


def parse_netscape_cookies(content: str) -> list[ParsedCookie]:
    entries = []
    for raw in content.splitlines():
        line = raw.rstrip("\r\n")
        prefix = "#HttpOnly_" if line.startswith("#HttpOnly_") else ""
        if (
            not line.strip()
            or (not prefix and line.lstrip().startswith("#"))
            or len(p := line[len(prefix) :].split("\t")) != 7
        ):
            continue
        dom, sub, path, sec, exp = (x.strip() for x in p[:5])
        if (
            is_valid_cookie_domain(dom)
            and (sub := sub.upper()) in {"TRUE", "FALSE"}
            and (sec := sec.upper()) in {"TRUE", "FALSE"}
            and EXPIRES_RE.fullmatch(exp)
        ):
            entries.append(
                ParsedCookie(
                    prefix + "\t".join((dom, sub, path, sec, "0" if exp == "-1" else exp, p[5], p[6])),
                    dom.lower(),
                    path,
                    p[5].strip(),
                )
            )
    return entries


def extract_display_domains(entries: list[ParsedCookie], limit: int = 8) -> list[str]:
    counts = Counter(normalize_site_key(f"https://{e.domain.lstrip('.').removeprefix('www.')}") for e in entries)
    return [dom for dom, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


def _matches(cookie_domain: str, host: str, sk: str, companion: bool = False) -> bool:
    cd, th = cookie_domain.lower().lstrip("."), host.lower().lstrip(".")
    if not cd or is_public_suffix(cd):
        return False
    if th and (th == cd or th.endswith("." + cd)):
        return True
    if not sk or sk == "unknown":
        return False
    if cd == sk or cd.endswith("." + sk) or sk.endswith("." + cd) or normalize_site_key(f"https://{cd}") == sk:
        return True
    return companion and any(cd == c or cd.endswith("." + c) for c in COMPANION_AUTH_DOMAINS.get(sk, ()))


def sanitize_cookie_filename(name: str) -> str:
    stem = Path(Path(name).name.strip() or "cookies.txt").stem or "cookies"
    clean = SAFE_NAME_RE.sub("_", stem).strip("._-") or "cookies"
    return f"{clean[:64]}.txt"


def _iter_files(directory: Path) -> list[Path]:
    with suppress(OSError):
        return [
            p
            for p in sorted(directory.iterdir(), key=lambda x: x.name.lower())
            if _is_reg(p) and not p.name.startswith(".") and p.suffix.lower() == ".txt"
        ]
    return []


def _read_file(path: Path) -> tuple[int, list[ParsedCookie]] | None:
    with suppress(OSError):
        if (sz := path.stat().st_size) <= MAX_COOKIE_FILE_BYTES:
            return sz, parse_netscape_cookies(path.read_text("utf-8", "replace"))
    return None


def _valid_name(n: str) -> None:
    check(
        n and n == os.path.basename(n) and not n.startswith(".") and n.lower().endswith(".txt"),
        "Invalid cookie filename.",
    )


class CookieManager:
    def __init__(self, shared_dir: Path, session_root: Path) -> None:
        self._shared = shared_dir
        self._root = session_root
        self._locks = tuple(threading.Lock() for _ in range(_LOCK_STRIPES))
        self._qlock = threading.Lock()
        session_root.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(session_root, 0o700)

    def _lock(self, sid: str):
        return self._locks[zlib.crc32(sid.encode()) % _LOCK_STRIPES]

    def _sdir(self, sid: str, *, create: bool = False) -> Path:
        check(UUID_RE.fullmatch(sid), "Invalid session ID")
        p = self._root / sid
        if create:
            p.mkdir(parents=True, exist_ok=True, mode=0o700)
            with suppress(OSError):
                os.chmod(p, 0o700)
        return p

    def _sessions(self) -> list[Path]:
        return (
            [e for e in self._root.iterdir() if e.is_dir() and UUID_RE.fullmatch(e.name)] if self._root.is_dir() else []
        )

    def _prefs(self, sid: str) -> dict[str, bool]:
        with suppress(OSError, ValueError):
            if isinstance(d := json.loads((self._sdir(sid) / ".prefs.json").read_text("utf-8")), dict):
                return {str(k): bool(v) for k, v in d.items()}
        return {}

    def _save_prefs(self, sid: str, prefs: dict[str, bool]) -> None:
        write_private_file(self._sdir(sid, create=True) / ".prefs.json", json.dumps(prefs, indent=2))

    def _check_quota(self, sid: str, new_b: int, rep: int = 0) -> None:
        dirs, total = self._sessions(), 0
        for e in dirs:
            with suppress(OSError):
                total += sum(c.stat().st_size for c in e.iterdir() if c.is_file())
        check(
            any(e.name == sid for e in dirs) or len(dirs) < MAX_TOTAL_COOKIE_SESSIONS,
            "Server private cookie session capacity reached. Please try again later.",
        )
        check(
            max(0, total - rep) + new_b <= MAX_TOTAL_COOKIE_BYTES,
            "Server private cookie storage quota reached. Please delete unused cookies first.",
        )

    def _scan(self, d: Path, sc: str, prefs: dict[str, bool]) -> list[dict]:
        return [
            CookieFileInfo.build(sc, p.name, r[1], r[0], prefs.get(f"{sc}:{p.name}", True)).to_dict()
            for p in _iter_files(d)
            if (r := _read_file(p)) is not None
        ]

    def list_cookies(self, sid: str) -> dict[str, list[dict]]:
        with self._lock(sid):
            prefs = self._prefs(sid)
            return {
                "shared": self._scan(self._shared, "shared", prefs),
                "private": self._scan(self._sdir(sid), "private", prefs),
            }

    def save_private_cookie(self, sid: str, original_filename: str, raw: bytes):
        check(raw, "Uploaded cookie file is empty.")
        check(len(raw) <= MAX_COOKIE_FILE_BYTES, "Cookie file exceeds maximum allowed size (2 MB).")
        check(b"\x00" not in raw, "Uploaded file appears to be binary, not a Netscape cookies.txt file.")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            content = raw.decode("latin-1")
        entries = require(
            parse_netscape_cookies(content),
            "No valid Netscape cookies found. Please export cookies in Netscape cookies.txt format.",
        )
        fn = sanitize_cookie_filename(original_filename)
        payload = ("\n".join(("# Netscape HTTP Cookie File", *(e.raw_line for e in entries))) + "\n").encode("utf-8")
        with self._lock(sid):
            sdir = self._sdir(sid)
            target = sdir / fn
            check(
                target.is_file() or len(_iter_files(sdir)) < MAX_COOKIES_PER_SESSION,
                f"Maximum number of private cookie files per browser reached ({MAX_COOKIES_PER_SESSION}).",
            )
            with self._qlock:
                self._check_quota(sid, len(payload), target.stat().st_size if _is_reg(target) else 0)
                target = self._sdir(sid, create=True) / fn
                write_private_file(target, payload)
            self._save_prefs(sid, {**self._prefs(sid), f"private:{fn}": True})
            return CookieFileInfo.build("private", fn, entries, target.stat().st_size, True)

    def delete_private_cookie(self, sid: str, fn: str) -> bool:
        _valid_name(fn)
        with self._lock(sid):
            if not _is_reg(target := self._sdir(sid) / fn):
                return False
            target.unlink()
            self._save_prefs(sid, {k: v for k, v in self._prefs(sid).items() if k != f"private:{fn}"})
            return True

    def set_cookie_enabled(self, sid: str, cid: str, enabled: bool) -> bool:
        sc, sep, fn = cid.partition(":")
        check(sep and sc in {"shared", "private"}, "Invalid cookie identifier.")
        _valid_name(fn)
        with self._lock(sid):
            if not _is_reg((self._shared if sc == "shared" else self._sdir(sid)) / fn):
                return False
            prefs = {**self._prefs(sid), cid: bool(enabled)}
            with self._qlock:
                self._check_quota(sid, 512)
                self._save_prefs(sid, prefs)
            return True

    def build_job_cookie_file(self, sid: str, url: str, out_dir: Path) -> Path | None:
        with self._lock(sid):
            prefs = self._prefs(sid)
            sdir = self._sdir(sid)
            host = ""
            sk = normalize_site_key(url)
            with suppress(ValueError):
                host = (urlparse(url).hostname or "").lower()
            sources = [
                p
                for sc, d in (("shared", self._shared), ("private", sdir))
                for p in _iter_files(d)
                if prefs.get(f"{sc}:{p.name}", True)
            ]
            if not sources:
                return None
            if sdir.is_dir():
                with suppress(OSError):
                    os.utime(sdir, None)
            matched = {}
            for path in sources:
                if (parsed := _read_file(path)) and any(_matches(e.domain, host, sk) for e in parsed[1]):
                    matched.update(
                        {
                            (e.domain, e.path, e.name): e.raw_line
                            for e in parsed[1]
                            if _matches(e.domain, host, sk, True)
                        }
                    )
            if not matched:
                return None
            out = out_dir / f".cookies-{uuid.uuid4().hex}.txt"
            write_private_file(out, "\n".join(("# Netscape HTTP Cookie File", *matched.values())) + "\n")
            return out

    def cleanup_stale_sessions(self, ttl_days: int) -> int:
        cutoff, removed = time.time() - ttl_days * 86400, 0
        for e in self._sessions():
            with self._lock(e.name), suppress(OSError):
                if e.is_dir() and max(p.stat().st_mtime for p in (e, *e.iterdir())) < cutoff:
                    for c in e.iterdir():
                        c.unlink(missing_ok=True)
                    e.rmdir()
                    removed += 1
        return removed
