from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

from app.config import atomic_write, normalize_site_key

MAX_COOKIE_FILE_BYTES = 2 * 1024 * 1024
MAX_COOKIES_PER_SESSION = 50
MAX_COOKIE_UPLOAD_FILES = 20
SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EXPIRES_RE = re.compile(r"^(?:|-1|[0-9]+(?:\.[0-9]+)?)$")


@dataclass
class ParsedCookie:
    raw_line: str
    domain: str
    path: str
    name: str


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


def parse_netscape_cookies(content: str) -> list[ParsedCookie]:
    entries: list[ParsedCookie] = []
    for line in content.splitlines():
        is_httponly = line.startswith("#HttpOnly_")
        if not line.strip() or (line.lstrip().startswith("#") and not is_httponly):
            continue
        parts = line.removeprefix("#HttpOnly_").split("\t")
        if len(parts) != 7:
            continue
        raw_dom, sub, path, secure, expires = (part.strip() for part in parts[:5])
        sub, secure = sub.upper(), secure.upper()
        if not raw_dom or not ({sub, secure} <= {"TRUE", "FALSE"}) or not EXPIRES_RE.fullmatch(expires):
            continue
        # Canonicalize fields yt-dlp's MozillaCookieJar is strict about (TRUE/FALSE case, -1 session expiry)
        expires = "0" if expires == "-1" else expires
        prefix = "#HttpOnly_" if is_httponly else ""
        canonical = prefix + "\t".join((raw_dom, sub, path, secure, expires, parts[5], parts[6]))
        entries.append(ParsedCookie(canonical, raw_dom.lower(), path, parts[5].strip()))
    return entries


def extract_display_domains(entries: list[ParsedCookie], limit: int = 8) -> list[str]:
    counts = Counter(
        ".".join(entry.domain.lstrip(".").removeprefix("www.").split(".")[-2:]) for entry in entries
    )
    return [dom for dom, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


def _domain_matches_host(cookie_domain: str, target_host: str, target_site_key: str) -> bool:
    cd, th = cookie_domain.lower().lstrip("."), target_host.lower().lstrip(".")
    if not cd or not th:
        return False
    return (
        th == cd or th.endswith(f".{cd}") or cd == target_site_key
        or cd.endswith(f".{target_site_key}") or target_site_key.endswith(f".{cd}")
        or (target_site_key != "unknown" and normalize_site_key(f"https://{cd}") == target_site_key)
    )


def sanitize_cookie_filename(original_name: str) -> str:
    base = Path(original_name).name.strip() or "cookies.txt"
    clean_stem = SAFE_NAME_RE.sub("_", Path(base).stem or "cookies").strip("._-") or "cookies"
    return f"{clean_stem[:64]}.txt"


def _iter_cookie_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    with suppress(OSError):
        return [
            p for p in sorted(directory.iterdir(), key=lambda x: x.name.lower())
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() == ".txt"
        ]
    return []


def _read_cookie_file(path: Path) -> tuple[int, list[ParsedCookie]] | None:
    with suppress(OSError):
        size = path.stat().st_size
        if size <= MAX_COOKIE_FILE_BYTES:
            return size, parse_netscape_cookies(path.read_text(encoding="utf-8", errors="replace"))
    return None


def _format_cookie_lines(raw_lines: Iterable[str]) -> str:
    return "\n".join(["# Netscape HTTP Cookie File", *raw_lines]) + "\n"


def _cookie_info(scope: str, filename: str, entries: list[ParsedCookie], size: int, enabled: bool) -> CookieFileInfo:
    return CookieFileInfo(
        id=f"{scope}:{filename}", scope=scope, filename=filename,
        domains=extract_display_domains(entries), cookie_count=len(entries),
        size=size, enabled=enabled, readonly=(scope == "shared"),
    )


def _validate_cookie_filename(filename: str) -> None:
    if (
        not filename or filename != os.path.basename(filename)
        or filename.startswith(".") or not filename.lower().endswith(".txt")
    ):
        raise ValueError("Invalid cookie filename.")


class CookieManager:
    def __init__(self, shared_dir: Path, session_cookies_root: Path) -> None:
        self._shared_dir = shared_dir
        self._session_root = session_cookies_root
        self._session_root.mkdir(parents=True, exist_ok=True)

    def _session_dir(self, session_id: str, *, create: bool = False) -> Path:
        if not UUID_RE.fullmatch(session_id):
            raise ValueError("Invalid session ID")
        path = self._session_root / session_id
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path

    def _load_prefs(self, session_id: str) -> dict[str, bool]:
        path = self._session_dir(session_id) / ".prefs.json"
        if path.is_file():
            with suppress(OSError, ValueError):
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {str(k): bool(v) for k, v in data.items()}
        return {}

    def _update_pref(self, session_id: str, cookie_id: str, enabled: bool | None) -> None:
        prefs = self._load_prefs(session_id)
        if enabled is None:
            prefs.pop(cookie_id, None)
        else:
            prefs[cookie_id] = enabled
        path = self._session_dir(session_id, create=True) / ".prefs.json"
        atomic_write(path, json.dumps(prefs, indent=2))

    def _scan_dir(self, directory: Path, scope: str, prefs: dict[str, bool]) -> list[dict]:
        results: list[dict] = []
        for path in _iter_cookie_files(directory):
            if (parsed := _read_cookie_file(path)) is None:
                continue
            size, entries = parsed
            enabled = prefs.get(f"{scope}:{path.name}", True)
            results.append(_cookie_info(scope, path.name, entries, size, enabled).to_dict())
        return results

    def list_cookies(self, session_id: str) -> dict[str, list[dict]]:
        prefs = self._load_prefs(session_id)
        return {
            "shared": self._scan_dir(self._shared_dir, "shared", prefs),
            "private": self._scan_dir(self._session_dir(session_id), "private", prefs),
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
        entries = parse_netscape_cookies(content)
        if not entries:
            raise ValueError("No valid Netscape cookies found. Please export cookies in Netscape cookies.txt format.")

        filename = sanitize_cookie_filename(original_filename)
        session_dir = self._session_dir(session_id, create=True)
        target = session_dir / filename
        if not target.is_file() and len(_iter_cookie_files(session_dir)) >= MAX_COOKIES_PER_SESSION:
            raise ValueError(f"Maximum number of private cookie files per browser reached ({MAX_COOKIES_PER_SESSION}).")

        atomic_write(target, _format_cookie_lines(entry.raw_line for entry in entries), mode=0o600)
        self._update_pref(session_id, f"private:{filename}", True)
        return _cookie_info("private", filename, entries, target.stat().st_size, True)

    def delete_private_cookie(self, session_id: str, filename: str) -> bool:
        _validate_cookie_filename(filename)
        target = self._session_dir(session_id) / filename
        if not target.is_file():
            return False
        target.unlink()
        self._update_pref(session_id, f"private:{filename}", None)
        return True

    def set_cookie_enabled(self, session_id: str, cookie_id: str, enabled: bool) -> bool:
        scope, sep, filename = cookie_id.partition(":")
        if not sep or scope not in {"shared", "private"}:
            raise ValueError("Invalid cookie identifier.")
        _validate_cookie_filename(filename)
        base_dir = self._shared_dir if scope == "shared" else self._session_dir(session_id)
        if not (base_dir / filename).is_file():
            return False
        self._update_pref(session_id, cookie_id, bool(enabled))
        return True

    def build_job_cookie_file(self, session_id: str, target_url: str, output_dir: Path) -> Path | None:
        prefs = self._load_prefs(session_id)
        try:
            target_host = (urlparse(target_url).hostname or "").lower()
        except ValueError:
            target_host = ""
        target_site_key = normalize_site_key(target_url)
        session_dir = self._session_dir(session_id)

        # Shared first, private second so private cookies override shared on collisions
        sources = [
            path
            for scope, directory in (("shared", self._shared_dir), ("private", session_dir))
            for path in _iter_cookie_files(directory)
            if prefs.get(f"{scope}:{path.name}", True)
        ]
        if not sources:
            return None
        if session_dir.is_dir():
            with suppress(OSError):
                os.utime(session_dir, None)

        site_stem = target_site_key.split(".")[0]
        matched_entries: dict[tuple[str, str, str], str] = {}
        for path in sources:
            if not (parsed := _read_cookie_file(path)) or not parsed[1]:
                continue
            entries = parsed[1]
            if (
                any(_domain_matches_host(entry.domain, target_host, target_site_key) for entry in entries)
                or (len(site_stem) >= 3 and path.stem.lower() == site_stem)
            ):
                for entry in entries:
                    matched_entries[(entry.domain, entry.path, entry.name)] = entry.raw_line

        if not matched_entries:
            return None
        out_path = output_dir / f".cookies-{uuid.uuid4().hex}.txt"
        atomic_write(out_path, _format_cookie_lines(matched_entries.values()), mode=0o600)
        return out_path

    def cleanup_stale_sessions(self, ttl_days: int) -> int:
        if not self._session_root.is_dir():
            return 0
        cutoff = time.time() - ttl_days * 86400
        removed = 0
        for entry in list(self._session_root.iterdir()):
            if not entry.is_dir() or not UUID_RE.fullmatch(entry.name):
                continue
            with suppress(OSError):
                children = list(entry.iterdir())
                if max(p.stat().st_mtime for p in (entry, *children)) < cutoff:
                    for child in children:
                        child.unlink(missing_ok=True)
                    entry.rmdir()
                    removed += 1
        return removed
