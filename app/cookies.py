from __future__ import annotations

import json
import logging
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
from urllib.parse import urlparse

from app.config import is_public_suffix, normalize_site_key, write_private_file

logger = logging.getLogger(__name__)

MAX_COOKIE_FILE_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_COOKIES_PER_SESSION = 50
MAX_COOKIE_UPLOAD_FILES = 20
MAX_TOTAL_COOKIE_SESSIONS = 1000
MAX_TOTAL_COOKIE_BYTES = 100 * 1024 * 1024  # 100 MB across all private sessions

SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EXPIRES_RE = re.compile(r"^(?:|-1|[0-9]+(?:\.[0-9]+)?)$")
DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# Explicit companion authentication/CDN domains that legitimately accompany primary site logins
# (e.g. Google login cookies required by YouTube, CDN domains for video/auth).
COMPANION_AUTH_DOMAINS: dict[str, frozenset[str]] = {
    "youtube.com": frozenset({"google.com", "googlevideo.com", "ytimg.com"}),
    "twitter.com": frozenset({"x.com", "twimg.com"}),
    "reddit.com": frozenset({"redd.it", "redditmedia.com"}),
    "twitch.tv": frozenset({"jtvnw.net", "ttvnw.net"}),
    "vimeo.com": frozenset({"vimeocdn.com"}),
    "instagram.com": frozenset({"facebook.com", "cdninstagram.com"}),
    "tiktok.com": frozenset({"tiktokv.com", "tiktokcdn.com"}),
    "bilibili.com": frozenset({"b23.tv", "bilivideo.com"}),
}

_LOCK_STRIPES = 64


@dataclass
class ParsedCookie:
    raw_line: str
    domain: str
    path: str
    name: str


@dataclass
class CookieFileInfo:
    id: str  # "shared:<filename>" or "private:<filename>"
    scope: str  # "shared" or "private"
    filename: str
    domains: list[str]
    cookie_count: int
    size: int
    enabled: bool
    readonly: bool

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def build(cls, scope: str, name: str, entries: list[ParsedCookie], size: int, enabled: bool) -> CookieFileInfo:
        return cls(
            id=f"{scope}:{name}",
            scope=scope,
            filename=name,
            domains=extract_display_domains(entries),
            cookie_count=len(entries),
            size=size,
            enabled=enabled,
            readonly=(scope == "shared"),
        )


def is_valid_cookie_domain(raw_domain: str) -> bool:
    """Validate a Netscape cookie domain is a syntactically legal, non-public-suffix hostname."""
    if not raw_domain or any(ch in raw_domain for ch in " \t\r\n@/:\\"):
        return False
    cleaned = raw_domain.strip().lower()
    if cleaned.startswith("."):
        cleaned = cleaned[1:]
    if not cleaned or len(cleaned) > 253 or cleaned.endswith("."):
        return False
    labels = cleaned.split(".")
    if len(labels) < 2 or not all(DNS_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return False
    return not is_public_suffix(cleaned)


def parse_netscape_cookies(content: str) -> list[ParsedCookie]:
    """Parse valid Netscape cookies.txt entries (matching yt-dlp's YoutubeDLCookieJar)."""
    entries: list[ParsedCookie] = []
    for raw_line in content.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        prefix = "#HttpOnly_" if line.startswith("#HttpOnly_") else ""
        if not prefix and line.lstrip().startswith("#"):
            continue
        parts = line[len(prefix) :].split("\t")
        if len(parts) != 7:
            continue
        raw_domain, sub, path, sec, exp = (p.strip() for p in parts[:5])
        if not is_valid_cookie_domain(raw_domain):
            continue
        sub, sec = sub.upper(), sec.upper()
        if sub not in {"TRUE", "FALSE"} or sec not in {"TRUE", "FALSE"} or not EXPIRES_RE.fullmatch(exp):
            continue
        # Canonicalize fields yt-dlp's MozillaCookieJar is strict about (TRUE/FALSE case, -1 session expiry)
        canon_exp = "0" if exp == "-1" else exp
        canonical_line = prefix + "\t".join((raw_domain, sub, path, sec, canon_exp, parts[5], parts[6]))
        entries.append(ParsedCookie(raw_line=canonical_line, domain=raw_domain.lower(), path=path, name=parts[5].strip()))
    return entries


def extract_display_domains(entries: list[ParsedCookie], limit: int = 8) -> list[str]:
    counts = Counter(
        normalize_site_key(f"https://{e.domain.lstrip('.').removeprefix('www.')}")
        for e in entries
    )
    return [dom for dom, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


def _domain_matches_host(cookie_domain: str, target_host: str, target_site_key: str) -> bool:
    cd, th = cookie_domain.lower().lstrip("."), target_host.lower().lstrip(".")
    if not cd or not th or is_public_suffix(cd):
        return False
    if th == cd or th.endswith("." + cd):
        return True
    if target_site_key and target_site_key != "unknown":
        if cd == target_site_key or cd.endswith("." + target_site_key):
            return True
        if target_site_key.endswith("." + cd) and not is_public_suffix(cd):
            return True
        if normalize_site_key(f"https://{cd}") == target_site_key:
            return True
    return False


def _domain_is_companion(cookie_domain: str, target_site_key: str) -> bool:
    companions = COMPANION_AUTH_DOMAINS.get(target_site_key)
    if not companions:
        return False
    cd = cookie_domain.lower().lstrip(".")
    if not cd or is_public_suffix(cd):
        return False
    return any(cd == comp or cd.endswith("." + comp) for comp in companions)


def sanitize_cookie_filename(original_name: str) -> str:
    base = Path(original_name).name.strip() or "cookies.txt"
    clean_stem = SAFE_NAME_RE.sub("_", Path(base).stem or "cookies").strip("._-") or "cookies"
    return f"{clean_stem[:64]}.txt"


def _iter_cookie_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    with suppress(OSError):
        return [
            p
            for p in sorted(directory.iterdir(), key=lambda x: x.name.lower())
            if not p.is_symlink() and p.is_file() and not p.name.startswith(".") and p.suffix.lower() == ".txt"
        ]
    return []


def _read_cookie_file(path: Path) -> tuple[int, list[ParsedCookie]] | None:
    with suppress(OSError):
        if (size := path.stat().st_size) <= MAX_COOKIE_FILE_BYTES:
            return size, parse_netscape_cookies(path.read_text(encoding="utf-8", errors="replace"))
    return None


def _validate_cookie_filename(filename: str) -> None:
    if (
        not filename
        or filename != os.path.basename(filename)
        or filename.startswith(".")
        or not filename.lower().endswith(".txt")
    ):
        raise ValueError("Invalid cookie filename.")


class CookieManager:
    """Hybrid cookie store: shared read-only bind mount (/cookies) + private per-session uploads."""

    def __init__(self, shared_dir: Path, session_cookies_root: Path) -> None:
        self._shared_dir = shared_dir
        self._session_root = session_cookies_root
        self._session_root.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(self._session_root, 0o700)
        # Fixed-size striped lock pool (O(1) memory, zero leak on rotating read-only sessions)
        self._session_locks: tuple[threading.Lock, ...] = tuple(threading.Lock() for _ in range(_LOCK_STRIPES))
        self._quota_lock = threading.Lock()

    def _get_session_lock(self, session_id: str) -> threading.Lock:
        return self._session_locks[zlib.crc32(session_id.encode("utf-8")) % _LOCK_STRIPES]

    def _session_dir(self, session_id: str, *, create: bool = False) -> Path:
        if not UUID_RE.fullmatch(session_id):
            raise ValueError("Invalid session ID")
        path = self._session_root / session_id
        if create:
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            with suppress(OSError):
                os.chmod(path, 0o700)
        return path

    def _prefs_path(self, session_id: str, *, create: bool = False) -> Path:
        return self._session_dir(session_id, create=create) / ".prefs.json"

    def _load_prefs(self, session_id: str) -> dict[str, bool]:
        path = self._prefs_path(session_id, create=False)
        if not path.is_file():
            return {}
        with suppress(OSError, ValueError):
            if isinstance(data := json.loads(path.read_text(encoding="utf-8")), dict):
                return {str(k): bool(v) for k, v in data.items()}
        return {}

    def _save_prefs(self, session_id: str, prefs: dict[str, bool]) -> None:
        write_private_file(self._prefs_path(session_id, create=True), json.dumps(prefs, indent=2), mode=0o600)

    def _check_global_storage_quota(self, session_id: str, new_bytes: int, replacing_bytes: int) -> None:
        if not self._session_root.is_dir():
            return
        session_dirs = 0
        total_bytes = 0
        session_exists = False
        for entry in self._session_root.iterdir():
            if not entry.is_dir() or not UUID_RE.fullmatch(entry.name):
                continue
            session_dirs += 1
            if entry.name == session_id:
                session_exists = True
            with suppress(OSError):
                for child in entry.iterdir():
                    if child.is_file():
                        total_bytes += child.stat().st_size
        if not session_exists and session_dirs >= MAX_TOTAL_COOKIE_SESSIONS:
            raise ValueError("Server private cookie session capacity reached. Please try again later.")
        if max(0, total_bytes - replacing_bytes) + new_bytes > MAX_TOTAL_COOKIE_BYTES:
            raise ValueError("Server private cookie storage quota reached. Please delete unused cookies first.")

    def _scan_dir(self, directory: Path, scope: str, prefs: dict[str, bool]) -> list[CookieFileInfo]:
        return [
            CookieFileInfo.build(scope, p.name, res[1], res[0], prefs.get(f"{scope}:{p.name}", True))
            for p in _iter_cookie_files(directory)
            if (res := _read_cookie_file(p)) is not None
        ]

    def list_cookies(self, session_id: str) -> dict[str, list[dict]]:
        with self._get_session_lock(session_id):
            prefs = self._load_prefs(session_id)
            return {
                "shared": [item.to_dict() for item in self._scan_dir(self._shared_dir, "shared", prefs)],
                "private": [item.to_dict() for item in self._scan_dir(self._session_dir(session_id), "private", prefs)],
            }

    def save_private_cookie(self, session_id: str, original_filename: str, raw_bytes: bytes) -> CookieFileInfo:
        if not raw_bytes:
            raise ValueError("Uploaded cookie file is empty.")
        if len(raw_bytes) > MAX_COOKIE_FILE_BYTES:
            raise ValueError("Cookie file exceeds maximum allowed size (2 MB).")
        if b"\x00" in raw_bytes:
            raise ValueError("Uploaded file appears to be binary, not a Netscape cookies.txt file.")
        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            content = raw_bytes.decode("latin-1")

        if not (entries := parse_netscape_cookies(content)):
            raise ValueError(
                "No valid Netscape cookies found. Please export cookies in Netscape cookies.txt format."
            )

        filename = sanitize_cookie_filename(original_filename)
        normalized_bytes = ("\n".join(("# Netscape HTTP Cookie File", *(e.raw_line for e in entries))) + "\n").encode(
            "utf-8"
        )

        with self._get_session_lock(session_id):
            session_dir = self._session_dir(session_id, create=False)
            target = session_dir / filename
            existing_size = target.stat().st_size if target.is_file() and not target.is_symlink() else 0
            if not target.is_file() and len(_iter_cookie_files(session_dir)) >= MAX_COOKIES_PER_SESSION:
                raise ValueError(
                    f"Maximum number of private cookie files per browser reached ({MAX_COOKIES_PER_SESSION})."
                )
            with self._quota_lock:
                self._check_global_storage_quota(session_id, len(normalized_bytes), existing_size)
                session_dir = self._session_dir(session_id, create=True)
                target = session_dir / filename
                write_private_file(target, normalized_bytes, mode=0o600)

            prefs = self._load_prefs(session_id)
            prefs[f"private:{filename}"] = True
            self._save_prefs(session_id, prefs)
            return CookieFileInfo.build("private", filename, entries, target.stat().st_size, True)

    def delete_private_cookie(self, session_id: str, filename: str) -> bool:
        _validate_cookie_filename(filename)
        with self._get_session_lock(session_id):
            target = self._session_dir(session_id, create=False) / filename
            if target.is_symlink() or not target.is_file():
                return False
            target.unlink()
            prefs = self._load_prefs(session_id)
            prefs.pop(f"private:{filename}", None)
            self._save_prefs(session_id, prefs)
            return True

    def set_cookie_enabled(self, session_id: str, cookie_id: str, enabled: bool) -> bool:
        scope, sep, filename = cookie_id.partition(":")
        if not sep or scope not in {"shared", "private"}:
            raise ValueError("Invalid cookie identifier.")
        _validate_cookie_filename(filename)
        with self._get_session_lock(session_id):
            base_dir = self._shared_dir if scope == "shared" else self._session_dir(session_id, create=False)
            target_file = base_dir / filename
            if target_file.is_symlink() or not target_file.is_file():
                return False
            prefs = self._load_prefs(session_id)
            prefs[cookie_id] = bool(enabled)
            with self._quota_lock:
                self._check_global_storage_quota(session_id, 512, 0)
                self._save_prefs(session_id, prefs)
            return True

    def build_job_cookie_file(self, session_id: str, target_url: str, output_dir: Path) -> Path | None:
        """Merge enabled shared + private cookie entries matching target_url into an isolated 0o600 temp copy.

        Private session cookies override shared cookies on (domain, path, name) collisions.
        Only cookies belonging to target_url's domain (or an explicit companion auth domain when
        at least one primary-domain cookie matched) are written, preventing cross-site leakage.
        """
        with self._get_session_lock(session_id):
            prefs = self._load_prefs(session_id)
            target_host = ""
            with suppress(ValueError):
                target_host = (urlparse(target_url).hostname or "").lower()
            target_site_key = normalize_site_key(target_url)

            # Shared first, private second so private cookies override shared on collisions
            session_dir = self._session_dir(session_id, create=False)
            sources = [
                p
                for scope, directory in (("shared", self._shared_dir), ("private", session_dir))
                for p in _iter_cookie_files(directory)
                if prefs.get(f"{scope}:{p.name}", True)
            ]
            if not sources:
                return None

            # Touch session dir mtime for stale session cleanup tracking (only if dir already exists)
            if session_dir.is_dir():
                with suppress(OSError):
                    os.utime(session_dir, None)

            matched_entries: dict[tuple[str, str, str], str] = {}
            for path in sources:
                parsed = _read_cookie_file(path)
                if not parsed or not parsed[1]:
                    continue
                entries = parsed[1]
                if not any(_domain_matches_host(e.domain, target_host, target_site_key) for e in entries):
                    continue
                # Include matching site entries plus explicit companion auth domains (e.g. google.com for YouTube)
                for entry in entries:
                    if _domain_matches_host(entry.domain, target_host, target_site_key) or _domain_is_companion(
                        entry.domain, target_site_key
                    ):
                        matched_entries[(entry.domain, entry.path, entry.name)] = entry.raw_line

            if not matched_entries:
                return None

            output_dir.mkdir(parents=True, exist_ok=True)
            out_path = output_dir / f".cookies-{uuid.uuid4().hex}.txt"
            write_private_file(
                out_path,
                "\n".join(("# Netscape HTTP Cookie File", *matched_entries.values())) + "\n",
                mode=0o600,
            )
            return out_path

    def cleanup_stale_sessions(self, ttl_days: int) -> int:
        if not self._session_root.is_dir():
            return 0
        cutoff, removed = time.time() - ttl_days * 86400, 0
        for entry in list(self._session_root.iterdir()):
            if not entry.is_dir() or not UUID_RE.fullmatch(entry.name):
                continue
            with self._get_session_lock(entry.name):
                with suppress(OSError):
                    if not entry.is_dir():
                        continue
                    children = list(entry.iterdir())
                    if max(p.stat().st_mtime for p in (entry, *children)) < cutoff:
                        for child in children:
                            child.unlink(missing_ok=True)
                        entry.rmdir()
                        removed += 1
        return removed
