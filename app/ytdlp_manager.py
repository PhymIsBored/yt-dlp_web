from __future__ import annotations

import asyncio
import compileall
import hashlib
import importlib.util
import logging
import os
import shutil
import sys
import time
import uuid
import zipfile
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from croniter import croniter

from app.config import AppConfig, Channel, SettingsStore, run_subprocess

logger = logging.getLogger(__name__)

IMPERSONATE_FALLBACK_TARGET = "chrome"
_IMPERSONATE_MARKERS = (
    "http error 403", "403: forbidden", "403: blocked",
    "impersonat", "cloudflare", "unable to access the reddit api",
)
_STATUS_CONFIG_KEYS = (
    "allow_settings_update", "transcode_recommend_mb", "max_concurrent_downloads",
    "max_concurrent_per_site", "max_concurrent_transcodes", "max_live_duration_seconds",
    "ready_ttl_seconds", "cancelled_ttl_seconds",
)


def should_retry_with_impersonate(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return any(marker in lower for marker in _IMPERSONATE_MARKERS)


def _exec_prefix_for(path: Path) -> list[str]:
    with suppress(OSError):
        with path.open("rb") as f:
            head = f.read(64)
        if head.startswith(b"#!") and b"python" in head.lower():
            return [sys.executable, str(path)]
    return [str(path)]


class YtdlpManager:
    def __init__(
        self, config: AppConfig, settings_store: SettingsStore,
        on_status_change: Callable[[dict], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._settings = settings_store
        self._on_status_change = on_status_change
        self._lock = asyncio.Lock()
        self._updating = False
        self._update_task: asyncio.Task | None = None
        self._cron_task: asyncio.Task | None = None
        self._next_update_at: float | None = None
        self._fallback_binary: Path | None = None
        self._unpacked_dir: Path | None = None
        self._impersonate_supported: bool | None = None
        try:
            croniter(config.update_cron)
            self._effective_cron = config.update_cron
        except Exception:
            logger.warning("Invalid YTDLP_UPDATE_CRON=%r, falling back to '0 4 * * *'", config.update_cron)
            self._effective_cron = "0 4 * * *"

    @property
    def is_updating(self) -> bool:
        return self._updating or self._lock.locked()

    @property
    def binary_path(self) -> Path:
        if not self._config.ytdlp_bin.is_file() and self._fallback_binary and self._fallback_binary.is_file():
            return self._fallback_binary
        return self._config.ytdlp_bin

    def _prepare_unpacked_sync(self, zip_path: Path) -> Path | None:
        if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
            return None
        digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()[:16]
        target_dir = self._config.ytdlp_dir / f"unpacked-{digest}"
        if not (target_dir / "__main__.py").is_file():
            tmp_dir = self._config.ytdlp_dir / f".unpacked-{digest}-{uuid.uuid4().hex[:8]}"
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(tmp_dir)
                compileall.compile_dir(tmp_dir, quiet=1, force=False)
                if target_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                else:
                    os.replace(tmp_dir, target_dir)
            except Exception as exc:
                logger.warning("Failed precompiling yt-dlp zipapp (will run zipapp directly): %s", exc)
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return None

        # Keep current + 1 previous unpacked dir for in-flight jobs
        with suppress(OSError):
            dirs = sorted(
                (p for p in self._config.ytdlp_dir.glob("unpacked-*") if p.is_dir()),
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
            for old_dir in dirs[2:]:
                if old_dir != target_dir:
                    shutil.rmtree(old_dir, ignore_errors=True)
        return target_dir

    async def _prepare_binary(self, binary: Path) -> None:
        self._unpacked_dir = await asyncio.to_thread(self._prepare_unpacked_sync, binary)
        self._impersonate_supported = None
        if self._unpacked_dir:
            logger.info("Precompiled yt-dlp ready at %s", self._unpacked_dir.name)
        if not self.binary_path.is_file():
            self._impersonate_supported = False
            return
        try:
            rc, stdout, stderr = await run_subprocess(
                [*self.command_prefix(), "--list-impersonate-targets"], timeout=15,
            )
            target = IMPERSONATE_FALLBACK_TARGET.lower()
            supported = rc == 0 and any(
                target in line.lower() and "unavailable" not in line.lower()
                for line in f"{stdout}\n{stderr}".splitlines()
            )
            self._impersonate_supported = supported
            state = "available" if supported else "unavailable"
            logger.info("yt-dlp browser impersonation (%s): %s", IMPERSONATE_FALLBACK_TARGET, state)
        except Exception as exc:
            logger.warning("Failed checking yt-dlp impersonation support: %s", exc)
            self._impersonate_supported = False

    def has_impersonate_support(self) -> bool:
        if self._impersonate_supported is None:
            cmd = self.command_prefix()
            self._impersonate_supported = bool(
                cmd and cmd[0] == sys.executable and importlib.util.find_spec("curl_cffi") is not None
            )
        return self._impersonate_supported

    def command_prefix(self) -> list[str]:
        if self._unpacked_dir and (self._unpacked_dir / "__main__.py").is_file():
            return [sys.executable, str(self._unpacked_dir)]
        return _exec_prefix_for(self.binary_path)

    async def initialize(self) -> None:
        self._config.ytdlp_dir.mkdir(parents=True, exist_ok=True)
        target = self._config.ytdlp_bin
        if not target.is_file():
            if self._config.ytdlp_seed_path.is_file():
                tmp = self._config.ytdlp_dir / ".yt-dlp.seed"
                shutil.copy2(self._config.ytdlp_seed_path, tmp)
                os.chmod(tmp, 0o755)
                os.replace(tmp, target)
                logger.info("Seeded yt-dlp binary from %s to %s", self._config.ytdlp_seed_path, target)
            elif system_bin := shutil.which("yt-dlp"):
                self._fallback_binary = Path(system_bin)
                logger.info("Using system yt-dlp binary at %s", self._fallback_binary)
            else:
                logger.warning("No yt-dlp binary found at %s or PATH", target)

        if self.binary_path.is_file():
            await self._prepare_binary(self.binary_path)
        if version := await self.read_version():
            self._settings.update(ytdlp_version=version)
            logger.info(
                "yt-dlp ready: version=%s channel=%s cron=%r",
                version, self._settings.get().ytdlp_channel, self._effective_cron,
            )

    async def read_version(self, bin_path: Path | None = None) -> str | None:
        path = bin_path or self.binary_path
        if not path.is_file():
            return None
        try:
            rc, stdout, _ = await run_subprocess([*_exec_prefix_for(path), "--version"], timeout=15)
            if rc == 0 and (lines := stdout.strip().splitlines()):
                return lines[0]
        except Exception as exc:
            logger.warning("Failed reading yt-dlp version from %s: %s", path, exc)
        return None

    def get_status(self) -> dict:
        return {
            **self._settings.get().to_dict(),
            "updating": self._updating,
            "update_cron": self._effective_cron,
            "next_update_at": self._next_update_at,
            **{key: getattr(self._config, key) for key in _STATUS_CONFIG_KEYS},
        }

    async def _emit_status(self) -> None:
        if self._on_status_change:
            try:
                await self._on_status_change(self.get_status())
            except Exception:
                logger.exception("Error broadcasting yt-dlp settings update")

    def start_background_update(
        self, *, channel: Channel | None = None, reason: str = "manual",
    ) -> tuple[bool, dict]:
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
            target_channel = channel or self._settings.get().ytdlp_channel
            self._updating = True
            self._settings.update(
                last_update_status="updating",
                last_update_message=f"Updating to {target_channel} ({reason})…",
            )
            await self._emit_status()
            staging_path = self._config.ytdlp_dir / "yt-dlp.updating"
            try:
                source_bin = self.binary_path
                if not source_bin.is_file():
                    raise RuntimeError("yt-dlp binary is not installed.")
                shutil.copy2(source_bin, staging_path)
                os.chmod(staging_path, 0o755)
                # "<channel>@latest" lets nightly -> stable downgrade cleanly while keeping same-channel idempotent
                cmd = [*_exec_prefix_for(staging_path), "--update-to", f"{target_channel}@latest"]
                rc, stdout, stderr = await run_subprocess(cmd, timeout=180)
                output = f"{stdout.strip()}\n{stderr.strip()}".strip()
                if rc != 0:
                    raise RuntimeError(output or f"yt-dlp updater exited with code {rc}")
                if not (new_version := await self.read_version(staging_path)):
                    raise RuntimeError("Updated yt-dlp binary failed version verification.")
                os.chmod(staging_path, 0o755)
                os.replace(staging_path, self._config.ytdlp_bin)
                self._fallback_binary = None
                await self._prepare_binary(self._config.ytdlp_bin)
                last_line = output.splitlines()[-1] if output else f"Updated to {new_version}"
                self._settings.update(
                    ytdlp_channel=target_channel, ytdlp_version=new_version,
                    last_update_at=time.time(), last_update_status="ok", last_update_message=last_line[:300],
                )
                logger.info("yt-dlp update (%s) succeeded: %s (%s)", reason, new_version, target_channel)
            except Exception as exc:
                logger.exception("yt-dlp update (%s) failed", reason)
                self._settings.update(
                    last_update_at=time.time(), last_update_status="error", last_update_message=str(exc)[:300],
                )
            finally:
                staging_path.unlink(missing_ok=True)
                self._updating = False
                await self._emit_status()
        return self.get_status()

    def start_scheduler(self) -> None:
        if self._cron_task is None or self._cron_task.done():
            self._cron_task = asyncio.create_task(self._cron_loop(), name="ytdlp-cron-updater")

    async def stop_scheduler(self) -> None:
        for task in (self._cron_task, self._update_task):
            if task and not task.done():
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
                logger.info(
                    "Next scheduled yt-dlp update (%s): %s (in %.0fs)",
                    self._effective_cron, next_dt.isoformat(), delay,
                )
                await asyncio.sleep(delay)
                await self.update_now(reason="scheduled cron")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in yt-dlp cron loop; retrying in 60s")
                await asyncio.sleep(60)
