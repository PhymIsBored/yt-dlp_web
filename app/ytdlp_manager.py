from __future__ import annotations

import asyncio
import compileall
import contextlib
import hashlib
import importlib.util
import logging
import os
import shutil
import sys
import threading
import time
import uuid
import zipfile
from asyncio import to_thread
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from croniter import croniter

from app.config import (
    AppConfig,
    Channel,
    SettingsStore,
    cancel_tasks,
    check,
    require,
    run_subprocess,
    sweep_dir,
    write_private_file,
)

logger, IMPERSONATE_FALLBACK_TARGET = logging.getLogger(__name__), "chrome"
_IMPERSONATE_MARKERS = (
    "http error 403",
    "403: forbidden",
    "403: blocked",
    "impersonat",
    "cloudflare",
    "unable to access the reddit api",
)
_STATUS_KEYS = (
    "allow_settings_update",
    "transcode_recommend_mb",
    "max_concurrent_downloads",
    "max_concurrent_per_site",
    "max_concurrent_transcodes",
    "max_live_duration_seconds",
    "ready_ttl_seconds",
    "cancelled_ttl_seconds",
)


def should_retry_with_impersonate(error_text: str) -> bool:
    return any(m in (error_text or "").lower() for m in _IMPERSONATE_MARKERS)


def _exec_prefix(path: Path) -> list[str]:
    with suppress(OSError), path.open("rb") as fh:
        if (head := fh.read(64)).startswith(b"#!") and b"python" in head.lower():
            return [sys.executable, str(path)]
    return [str(path)]


def _short(cmd: list[str], timeout: float):
    return run_subprocess(cmd, timeout, max_stdout=2 * 1024 * 1024, max_stderr=512 * 1024)


class YtdlpManager:
    def __init__(self, config: AppConfig, settings_store: SettingsStore, on_status_change=None) -> None:
        self._config = config
        self._settings = settings_store
        self._on_change = on_status_change
        self._lock, self._updating, self._ref_lock, self._refs = asyncio.Lock(), False, threading.Lock(), {}
        self._update_task = self._cron_task = self._next_at = self._fallback = self._unpacked = (
            self._impersonate_supported
        ) = None
        try:
            croniter(config.update_cron)
            self._cron = config.update_cron
        except Exception:
            logger.warning("Invalid YTDLP_UPDATE_CRON=%r, falling back to '0 4 * * *'", config.update_cron)
            self._cron = "0 4 * * *"

    @property
    def is_updating(self) -> bool:
        return self._updating or self._lock.locked()

    @property
    def binary_path(self) -> Path:
        return (
            fb
            if not self._config.ytdlp_bin.is_file() and (fb := self._fallback) and fb.is_file()
            else self._config.ytdlp_bin
        )

    def _prepare_unpacked_sync(self, zip_path: Path) -> Path | None:
        if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
            return None
        ydir, digest = self._config.ytdlp_dir, hashlib.sha256(zip_path.read_bytes()).hexdigest()[:16]
        target = ydir / f"unpacked-{digest}"
        if not (target / "__main__.py").is_file():
            tmp = ydir / f".unpacked-{digest}-{uuid.uuid4().hex[:8]}"
            try:
                with zipfile.ZipFile(zip_path) as zf:
                    zf.extractall(tmp)
                compileall.compile_dir(str(tmp), quiet=1)
                if not target.exists():
                    os.replace(tmp, target)
            except Exception as exc:
                logger.warning("Failed precompiling yt-dlp zipapp: %s", exc)
                return None
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        with suppress(OSError):
            os.utime(target, None)
        with self._ref_lock:
            pinned = {p for p, c in self._refs.items() if c > 0}
        sweep_dir(ydir, min_age=600.0, now=time.time(), prefix=".unpacked-")
        with suppress(OSError):
            for old in sorted(
                (p for p in ydir.iterdir() if p.is_dir() and p.name.startswith("unpacked-")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[2:]:
                if old != target and old not in pinned:
                    shutil.rmtree(old, ignore_errors=True)
        return target

    async def _prepare_unpacked(self, zip_path: Path) -> None:
        self._unpacked, self._impersonate_supported = await to_thread(self._prepare_unpacked_sync, zip_path), None

    def has_impersonate_support(self) -> bool:
        if self._impersonate_supported is None:
            cmd = self.command_prefix()
            self._impersonate_supported = bool(
                cmd and cmd[0] == sys.executable and importlib.util.find_spec("curl_cffi")
            )
        return self._impersonate_supported

    async def _refresh(self, path: Path) -> None:
        await self._prepare_unpacked(path)
        try:
            with self.acquire_command_prefix() as prefix:
                rc, out, err = await _short([*prefix, "--list-impersonate-targets"], 15)
            self._impersonate_supported = rc == 0 and any(
                IMPERSONATE_FALLBACK_TARGET in ln.lower() and "unavailable" not in ln.lower()
                for ln in (out + "\n" + err).splitlines()
            )
        except Exception:
            self._impersonate_supported = False

    def command_prefix(self) -> list[str]:
        return (
            [sys.executable, str(self._unpacked)]
            if self._unpacked and (self._unpacked / "__main__.py").is_file()
            else _exec_prefix(self.binary_path)
        )

    @contextlib.contextmanager
    def acquire_command_prefix(self):
        leased = None
        with self._ref_lock:
            if (cand := self._unpacked) and (cand / "__main__.py").is_file():
                leased = cand
                self._refs[leased] = self._refs.get(leased, 0) + 1
        try:
            yield [sys.executable, str(leased)] if leased else _exec_prefix(self.binary_path)
        finally:
            if leased:
                with self._ref_lock:
                    if (rem := self._refs.get(leased, 1) - 1) <= 0:
                        self._refs.pop(leased, None)
                    else:
                        self._refs[leased] = rem

    async def initialize(self) -> None:
        self._config.ytdlp_dir.mkdir(parents=True, exist_ok=True)
        target = self._config.ytdlp_bin
        if not target.is_file():
            if self._config.ytdlp_seed_path.is_file():
                await to_thread(lambda: write_private_file(target, self._config.ytdlp_seed_path.read_bytes(), 0o755))
            elif sb := shutil.which("yt-dlp"):
                self._fallback = Path(sb)
        if self.binary_path.is_file():
            await self._refresh(self.binary_path)
        if ver := await self.read_version():
            self._settings.update(ytdlp_version=ver)

    async def read_version(self, bin_path: Path | None = None) -> str | None:
        if not (path := bin_path or self.binary_path).is_file():
            return None
        with suppress(Exception):
            rc, out, _ = await _short([*_exec_prefix(path), "--version"], 15)
            if rc == 0 and (lines := out.strip().splitlines()):
                return lines[0]
        return None

    def get_status(self) -> dict:
        return {
            **self._settings.get().to_dict(),
            "updating": self._updating,
            "update_cron": self._cron,
            "next_update_at": self._next_at,
            **{k: getattr(self._config, k) for k in _STATUS_KEYS},
            "max_playlist_entries": 250,
        }

    async def _emit(self) -> None:
        if self._on_change:
            try:
                await self._on_change(self.get_status())
            except Exception:
                logger.exception("Error broadcasting yt-dlp settings update")

    def start_background_update(self, *, channel: Channel | None = None, reason: str = "manual") -> tuple[bool, dict]:
        if self.is_updating:
            return False, self.get_status()
        self._update_task = asyncio.create_task(self.update_now(channel, reason), name="ytdlp-update")
        self._updating = True

        def _done(t):
            if not self._lock.locked():
                self._updating = False
            if not t.cancelled() and t.exception():
                logger.error("Background yt-dlp update failed: %s", t.exception())

        self._update_task.add_done_callback(_done)
        return True, self.get_status()

    async def set_channel_and_update(self, channel: Channel) -> dict:
        return await self.update_now(channel, f"channel switch ({channel})")

    async def update_now(
        self, channel: Channel | None = None, reason: str = "manual", *, skip_if_busy: bool = False
    ) -> dict:
        if skip_if_busy and self.is_updating:
            return self.get_status()
        async with self._lock:
            ch, self._updating = channel or self._settings.get().ytdlp_channel, True
            self._settings.update(last_update_status="updating", last_update_message=f"Updating to {ch} ({reason})…")
            await self._emit()
            staging = self._config.ytdlp_dir / f"yt-dlp.updating-{uuid.uuid4().hex[:8]}"
            try:
                src = self.binary_path
                check(src.is_file(), "yt-dlp binary is not installed.", RuntimeError)
                await to_thread(lambda: (shutil.copy2(src, staging), os.chmod(staging, 0o755)))
                rc, out, err = await _short([*_exec_prefix(staging), "--update-to", f"{ch}@latest"], 180)
                output = (out.strip() + "\n" + err.strip()).strip()
                check(rc == 0, output or f"yt-dlp updater exited with code {rc}", RuntimeError)
                ver = require(
                    await self.read_version(staging), "Updated yt-dlp binary failed version verification.", RuntimeError
                )
                await to_thread(lambda: (os.chmod(staging, 0o755), os.replace(staging, self._config.ytdlp_bin)))
                self._fallback = None
                await self._refresh(self._config.ytdlp_bin)
                self._settings.update(
                    ytdlp_channel=ch,
                    ytdlp_version=ver,
                    last_update_at=time.time(),
                    last_update_status="ok",
                    last_update_message=(output.splitlines()[-1] if output else f"Updated to {ver}")[:300],
                )
            except Exception as exc:
                logger.exception("yt-dlp update (%s) failed", reason)
                self._settings.update(
                    last_update_at=time.time(), last_update_status="error", last_update_message=str(exc)[:300]
                )
            finally:
                await to_thread(staging.unlink, missing_ok=True)
                self._updating = False
                await self._emit()
        return self.get_status()

    def start_scheduler(self) -> None:
        if not self._cron_task or self._cron_task.done():
            self._cron_task = asyncio.create_task(self._cron_loop(), name="ytdlp-cron-updater")

    async def stop_scheduler(self) -> None:
        await cancel_tasks(self._cron_task, self._update_task)

    async def _cron_loop(self) -> None:
        while True:
            try:
                now_dt = datetime.now().astimezone()
                next_dt = croniter(self._cron, now_dt).get_next(datetime)
                self._next_at = next_dt.timestamp()
                await self._emit()
                await asyncio.sleep(max(1.0, (next_dt - now_dt).total_seconds()))
                await self.update_now(reason="scheduled cron", skip_if_busy=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in yt-dlp cron loop; retrying in 60s")
                await asyncio.sleep(60)
