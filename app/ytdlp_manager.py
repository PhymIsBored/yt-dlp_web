from __future__ import annotations

import asyncio
import compileall
import logging
import sys
import time
import zipfile
from contextlib import suppress
from datetime import datetime
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from shutil import copy2, rmtree, which
from croniter import croniter
from app.config import AppConfig, Channel, SettingsStore, run_subprocess

logger = logging.getLogger(__name__)
IMPERSONATE_FALLBACK_TARGET = "chrome"
_IMPERSONATE_MARKERS = (
    "http error 403", "403: forbidden", "403: blocked", "impersonat", "cloudflare", "unable to access the reddit api")
_STATUS_CONFIG_KEYS = (
    "allow_settings_update", "transcode_recommend_mb", "max_concurrent_downloads", "max_concurrent_per_site",
    "max_concurrent_transcodes", "max_live_duration_seconds", "ready_ttl_seconds", "cancelled_ttl_seconds")

def should_retry_with_impersonate(error_text: str) -> bool:
    return any(marker in (error_text or "").lower() for marker in _IMPERSONATE_MARKERS)

def _exec_prefix_for(path: Path) -> list[str]:
    with suppress(OSError), path.open("rb") as fh:
        if (head := fh.read(64)).startswith(b"#!") and b"python" in head.lower():
            return [sys.executable, str(path)]
    return [str(path)]

class YtdlpManager:
    def __init__(self, config: AppConfig, settings_store: SettingsStore, on_status_change=None) -> None:
        self._config, self._settings, self._on_status_change = config, settings_store, on_status_change
        self._lock, self._updating = asyncio.Lock(), False
        self._update_task = self._cron_task = self._next_update_at = None
        self._fallback_binary = self._unpacked_dir = self._impersonate_supported = None
        valid = isinstance(config.update_cron, str) and croniter.is_valid(config.update_cron)
        self._effective_cron = config.update_cron if valid else "0 4 * * *"
        if not valid:
            logger.warning("Invalid YTDLP_UPDATE_CRON=%r, falling back to '0 4 * * *'", config.update_cron)

    @property
    def is_updating(self) -> bool:
        return self._updating or self._lock.locked()
    @property
    def binary_path(self) -> Path:
        bin_p, fb = self._config.ytdlp_bin, self._fallback_binary
        return fb if not bin_p.is_file() and fb and fb.is_file() else bin_p
    def command_prefix(self) -> list[str]:
        if self._unpacked_dir and (self._unpacked_dir / "__main__.py").is_file():
            return [sys.executable, str(self._unpacked_dir)]
        return _exec_prefix_for(self.binary_path)
    def has_impersonate_support(self) -> bool:
        if self._impersonate_supported is None:
            uses_py = self.command_prefix()[:1] == [sys.executable]
            self._impersonate_supported = uses_py and find_spec("curl_cffi") is not None
        return self._impersonate_supported

    def _prepare_unpacked_sync(self, zip_path: Path) -> Path | None:
        if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
            return None
        ytdlp_dir, digest = self._config.ytdlp_dir, sha256(zip_path.read_bytes()).hexdigest()[:16]
        target_dir = ytdlp_dir / f"unpacked-{digest}"
        if not (target_dir / "__main__.py").is_file():
            tmp_dir = ytdlp_dir / f".unpacked-{digest}-{time.time_ns()}"
            try:
                with zipfile.ZipFile(zip_path) as zf:
                    zf.extractall(tmp_dir)
                compileall.compile_dir(tmp_dir, quiet=1, force=False)
                if not target_dir.exists():
                    tmp_dir.replace(target_dir)
            except Exception as exc:
                logger.warning("Failed precompiling yt-dlp zipapp (will run zipapp directly): %s", exc)
                return None
            finally:
                rmtree(tmp_dir, ignore_errors=True)
        # Keep current + 1 previous unpacked dir for in-flight jobs
        with suppress(OSError):
            dirs = sorted((p for p in ytdlp_dir.glob("unpacked-*") if p.is_dir()), key=lambda p: p.stat().st_mtime)
            for old_dir in (d for d in dirs[:-2] if d != target_dir):
                rmtree(old_dir, ignore_errors=True)
        return target_dir

    async def _prepare_binary(self, binary: Path) -> None:
        self._unpacked_dir, self._impersonate_supported = None, False
        if not binary.is_file():
            return
        self._unpacked_dir = await asyncio.to_thread(self._prepare_unpacked_sync, binary)
        if self._unpacked_dir:
            logger.info("Precompiled yt-dlp ready at %s", self._unpacked_dir.name)
        try:
            rc, out, err = await run_subprocess([*self.command_prefix(), "--list-impersonate-targets"], timeout=15)
            tgt = IMPERSONATE_FALLBACK_TARGET.lower()
            ok = rc == 0 and any(tgt in ln and "unavailable" not in ln for ln in f"{out}\n{err}".lower().splitlines())
            self._impersonate_supported = ok
            logger.info("yt-dlp browser impersonation (%s): %s", tgt, "available" if ok else "unavailable")
        except Exception as exc:
            logger.warning("Failed checking yt-dlp impersonation support: %s", exc)

    async def initialize(self) -> None:
        cfg = self._config
        cfg.ytdlp_dir.mkdir(parents=True, exist_ok=True)
        if not (target := cfg.ytdlp_bin).is_file():
            if cfg.ytdlp_seed_path.is_file():
                copy2(cfg.ytdlp_seed_path, tmp := cfg.ytdlp_dir / ".yt-dlp.seed").chmod(0o755)
                tmp.replace(target)
                logger.info("Seeded yt-dlp binary from %s to %s", cfg.ytdlp_seed_path, target)
            elif system_bin := which("yt-dlp"):
                self._fallback_binary = Path(system_bin)
                logger.info("Using system yt-dlp binary at %s", self._fallback_binary)
            else:
                logger.warning("No yt-dlp binary found at %s or PATH", target)
        await self._prepare_binary(self.binary_path)
        if version := await self.read_version():
            ch = self._settings.update(ytdlp_version=version).ytdlp_channel
            logger.info("yt-dlp ready: version=%s channel=%s cron=%r", version, ch, self._effective_cron)

    async def read_version(self, bin_path: Path | None = None) -> str | None:
        if (path := bin_path or self.binary_path).is_file():
            try:
                rc, stdout, _ = await run_subprocess([*_exec_prefix_for(path), "--version"], timeout=15)
                if rc == 0 and (lines := stdout.strip().splitlines()):
                    return lines[0]
            except Exception as exc:
                logger.warning("Failed reading yt-dlp version from %s: %s", path, exc)
        return None

    def get_status(self) -> dict:
        return {
            **self._settings.get().to_dict(), "updating": self._updating, "update_cron": self._effective_cron,
            "next_update_at": self._next_update_at, **{k: getattr(self._config, k) for k in _STATUS_CONFIG_KEYS},
        }
    async def _emit_status(self) -> None:
        if self._on_status_change:
            try:
                await self._on_status_change(self.get_status())
            except Exception:
                logger.exception("Error broadcasting yt-dlp settings update")
    def start_background_update(self, *, channel: Channel | None = None, reason: str = "manual") -> tuple[bool, dict]:
        if self.is_updating:
            return False, self.get_status()
        self._updating = True
        name = "ytdlp-channel-switch" if channel else "ytdlp-manual-update"
        self._update_task = asyncio.create_task(self.update_now(channel=channel, reason=reason), name=name)
        return True, self.get_status()
    async def set_channel_and_update(self, channel: Channel) -> dict:
        return await self.update_now(channel=channel, reason=f"channel switch ({channel})")

    async def update_now(self, channel: Channel | None = None, reason: str = "manual") -> dict:
        async with self._lock:
            ch, staging = channel or self._settings.get().ytdlp_channel, self._config.ytdlp_dir / "yt-dlp.updating"
            self._updating, res = True, None
            self._settings.update(last_update_status="updating", last_update_message=f"Updating to {ch} ({reason})…")
            await self._emit_status()
            try:
                if not (source_bin := self.binary_path).is_file():
                    raise RuntimeError("yt-dlp binary is not installed.")
                copy2(source_bin, staging).chmod(0o755)
                # "<channel>@latest" lets nightly -> stable downgrade cleanly while keeping same-channel idempotent
                rc, out, err = await run_subprocess([*_exec_prefix_for(staging), "--update-to", f"{ch}@latest"], 180)
                output = f"{out.strip()}\n{err.strip()}".strip()
                if rc != 0:
                    raise RuntimeError(output or f"yt-dlp updater exited with code {rc}")
                if not (ver := await self.read_version(staging)):
                    raise RuntimeError("Updated yt-dlp binary failed version verification.")
                staging.chmod(0o755)
                staging.replace(self._config.ytdlp_bin)
                self._fallback_binary = None
                await self._prepare_binary(self._config.ytdlp_bin)
                msg = output.splitlines()[-1] if output else f"Updated to {ver}"
                res = dict(ytdlp_channel=ch, ytdlp_version=ver, last_update_status="ok", last_update_message=msg[:300])
                logger.info("yt-dlp update (%s) succeeded: %s (%s)", reason, ver, ch)
            except Exception as exc:
                logger.exception("yt-dlp update (%s) failed", reason)
                res = dict(last_update_status="error", last_update_message=str(exc)[:300])
            finally:
                if res is not None:
                    self._settings.update(last_update_at=time.time(), **res)
                staging.unlink(missing_ok=True)
                self._updating = False
                await self._emit_status()
        return self.get_status()

    def start_scheduler(self) -> None:
        if not self._cron_task or self._cron_task.done():
            self._cron_task = asyncio.create_task(self._cron_loop(), name="ytdlp-cron-updater")
    async def stop_scheduler(self) -> None:
        for task in (t for t in (self._cron_task, self._update_task) if t and not t.done()):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _cron_loop(self) -> None:
        while True:
            try:
                now_dt = datetime.now().astimezone()
                next_dt = croniter(self._effective_cron, now_dt).get_next(datetime)
                self._next_update_at = next_dt.timestamp()
                await self._emit_status()
                delay = max(1.0, (next_dt - now_dt).total_seconds())
                logger.info("Next yt-dlp update (%s): %s (in %.0fs)", self._effective_cron, next_dt.isoformat(), delay)
                await asyncio.sleep(delay)
                await self.update_now(reason="scheduled cron")
            except Exception:
                logger.exception("Unexpected error in yt-dlp cron loop; retrying in 60s")
                await asyncio.sleep(60)
