from __future__ import annotations

import json
import os
import re
import time
from collections import Counter, namedtuple
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse
from app.config import atomic_write, normalize_site_key

MAX_COOKIE_FILE_BYTES = 2 * 1024 * 1024
MAX_COOKIES_PER_SESSION = 50
MAX_COOKIE_UPLOAD_FILES = 20
SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EXPIRES_RE = re.compile(r"^(?:|-1|[0-9]+(?:\.[0-9]+)?)$")
ParsedCookie = namedtuple("ParsedCookie", "raw_line domain path name")

class CookieFileInfo(namedtuple("CookieFileInfo", "id scope filename domains cookie_count size enabled readonly")):
    def to_dict(self) -> dict:
        return self._asdict()
    @classmethod
    def build(cls, scope: str, name: str, entries: list[ParsedCookie], size: int, enabled: bool) -> CookieFileInfo:
        domains = extract_display_domains(entries)
        return cls(f"{scope}:{name}", scope, name, domains, len(entries), size, enabled, scope == "shared")

def parse_netscape_cookies(content: str) -> list[ParsedCookie]:
    entries: list[ParsedCookie] = []
    for line in content.splitlines():
        prefix = "#HttpOnly_" if line.startswith("#HttpOnly_") else ""
        if (not prefix and line.lstrip().startswith("#")) or len(parts := line[len(prefix):].split("\t")) != 7:
            continue
        dom, sub, path, sec, exp = (p.strip() for p in parts[:5])
        if dom and {(sub := sub.upper()), (sec := sec.upper())} <= {"TRUE", "FALSE"} and EXPIRES_RE.fullmatch(exp):
            # Canonicalize TRUE/FALSE case and -1 session expiry for yt-dlp's MozillaCookieJar
            canon = prefix + "\t".join((dom, sub, path, sec, "0" if exp == "-1" else exp, parts[5], parts[6]))
            entries.append(ParsedCookie(canon, dom.lower(), path, parts[5].strip()))
    return entries

def extract_display_domains(entries: list[ParsedCookie], limit: int = 8) -> list[str]:
    counts = Counter(".".join(e.domain.lstrip(".").removeprefix("www.").split(".")[-2:]) for e in entries)
    return [dom for dom, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]

def sanitize_cookie_filename(original_name: str) -> str:
    base = Path(original_name).name.strip() or "cookies.txt"
    clean_stem = SAFE_NAME_RE.sub("_", Path(base).stem or "cookies").strip("._-") or "cookies"
    return f"{clean_stem[:64]}.txt"

def _domain_matches_host(cookie_domain: str, target_host: str, site_key: str) -> bool:
    cd, th = cookie_domain.lower().lstrip("."), target_host.lower().lstrip(".")
    return bool(cd and th) and (
        f".{th}".endswith(f".{cd}") or f".{cd}".endswith(f".{site_key}") or f".{site_key}".endswith(f".{cd}")
        or (site_key != "unknown" and normalize_site_key(f"https://{cd}") == site_key)
    )

def _iter_cookie_files(directory: Path) -> list[Path]:
    with suppress(OSError):
        files = [p for p in directory.iterdir() if p.is_file() and p.name[0] != "." and p.suffix.lower() == ".txt"]
        return sorted(files, key=lambda p: p.name.lower())
    return []

def _read_cookie_file(path: Path) -> tuple[int, list[ParsedCookie]] | None:
    with suppress(OSError):
        if (size := path.stat().st_size) <= MAX_COOKIE_FILE_BYTES:
            return size, parse_netscape_cookies(path.read_text(encoding="utf-8", errors="replace"))
    return None

def _write_cookie_file(path: Path, raw_lines) -> Path:
    atomic_write(path, "\n".join(("# Netscape HTTP Cookie File", *raw_lines)) + "\n", mode=0o600)
    return path

class CookieManager:
    def __init__(self, shared_dir: Path, session_cookies_root: Path) -> None:
        self._shared_dir, self._session_root = shared_dir, session_cookies_root
        self._session_root.mkdir(parents=True, exist_ok=True)

    def _session_dir(self, session_id: str, *, create: bool = False) -> Path:
        if not UUID_RE.fullmatch(session_id):
            raise ValueError("Invalid session ID")
        path = self._session_root / session_id
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path

    def _load_prefs(self, session_dir: Path) -> dict[str, bool]:
        with suppress(OSError, ValueError):
            if isinstance(data := json.loads((session_dir / ".prefs.json").read_text(encoding="utf-8")), dict):
                return {str(k): bool(v) for k, v in data.items()}
        return {}

    def _update_pref(self, session_id: str, cookie_id: str, enabled: bool | None) -> None:
        prefs = self._load_prefs(session_dir := self._session_dir(session_id, create=True))
        prefs = {k: v for k, v in prefs.items() if k != cookie_id}
        if enabled is not None:
            prefs[cookie_id] = enabled
        atomic_write(session_dir / ".prefs.json", json.dumps(prefs, indent=2))

    def _resolve_target(self, session_id: str, scope: str, filename: str) -> Path | None:
        if scope not in {"shared", "private"}:
            raise ValueError("Invalid cookie identifier.")
        if not filename or os.sep in filename or filename[0] == "." or not filename.lower().endswith(".txt"):
            raise ValueError("Invalid cookie filename.")
        path = (self._shared_dir if scope == "shared" else self._session_dir(session_id)) / filename
        return path if path.is_file() else None

    def list_cookies(self, session_id: str) -> dict[str, list[dict]]:
        prefs = self._load_prefs(session_dir := self._session_dir(session_id))
        return {
            scope: [
                CookieFileInfo.build(scope, p.name, res[1], res[0], prefs.get(f"{scope}:{p.name}", True)).to_dict()
                for p in _iter_cookie_files(directory) if (res := _read_cookie_file(p)) is not None
            ]
            for scope, directory in (("shared", self._shared_dir), ("private", session_dir))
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
            raise ValueError("No valid Netscape cookies found. Please export cookies in Netscape cookies.txt format.")
        filename, session_dir = sanitize_cookie_filename(original_filename), self._session_dir(session_id, create=True)
        target = session_dir / filename
        if not target.is_file() and len(_iter_cookie_files(session_dir)) >= MAX_COOKIES_PER_SESSION:
            raise ValueError(f"Maximum number of private cookie files per browser reached ({MAX_COOKIES_PER_SESSION}).")
        _write_cookie_file(target, (e.raw_line for e in entries))
        self._update_pref(session_id, f"private:{filename}", True)
        return CookieFileInfo.build("private", filename, entries, target.stat().st_size, True)

    def delete_private_cookie(self, session_id: str, filename: str) -> bool:
        if not (target := self._resolve_target(session_id, "private", filename)):
            return False
        target.unlink()
        self._update_pref(session_id, f"private:{filename}", None)
        return True

    def set_cookie_enabled(self, session_id: str, cookie_id: str, enabled: bool) -> bool:
        scope, sep, filename = cookie_id.partition(":")
        if not self._resolve_target(session_id, scope if sep else "", filename):
            return False
        self._update_pref(session_id, cookie_id, bool(enabled))
        return True

    def build_job_cookie_file(self, session_id: str, target_url: str, output_dir: Path) -> Path | None:
        prefs = self._load_prefs(session_dir := self._session_dir(session_id))
        # Shared first, private second so private cookies override shared on collisions
        sources = [
            path for scope, directory in (("shared", self._shared_dir), ("private", session_dir))
            for path in _iter_cookie_files(directory) if prefs.get(f"{scope}:{path.name}", True)
        ]
        if not sources:
            return None
        with suppress(OSError):
            os.utime(session_dir, None)
        target_host, site_key = "", normalize_site_key(target_url)
        with suppress(ValueError):
            target_host = (urlparse(target_url).hostname or "").lower()
        site_stem, matched = site_key.split(".")[0], {}
        for path in sources:
            if (parsed := _read_cookie_file(path)) and (entries := parsed[1]):
                stem_hit = len(site_stem) >= 3 and path.stem.lower() == site_stem
                if stem_hit or any(_domain_matches_host(e.domain, target_host, site_key) for e in entries):
                    matched.update({(e.domain, e.path, e.name): e.raw_line for e in entries})
        if not matched:
            return None
        return _write_cookie_file(output_dir / f".cookies-{os.urandom(16).hex()}.txt", matched.values())

    def cleanup_stale_sessions(self, ttl_days: int) -> int:
        cutoff, removed = time.time() - ttl_days * 86400, 0
        with suppress(OSError):
            for entry in [p for p in self._session_root.iterdir() if p.is_dir() and UUID_RE.fullmatch(p.name)]:
                with suppress(OSError):
                    children = list(entry.iterdir())
                    if max(p.stat().st_mtime for p in (entry, *children)) < cutoff:
                        for child in children:
                            child.unlink(missing_ok=True)
                        entry.rmdir()
                        removed += 1
        return removed
