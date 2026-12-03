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
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from croniter import croniter

from app.config import AppConfig, Channel, SettingsStore

logger = logging.getLogger(__name__)

IMPERSONATE_FALLBACK_TARGET = "chrome"


def should_retry_with_impersonate(error_text: str) -> bool:
    """Return True if a yt-dlp failure looks like a TLS/bot 403 block that browser impersonation can bypass."""
    lower = (error_text or "").lower()
    return any(
        marker in lower
        for marker in (
            "http error 403",
            "403: forbidden",
            "403: blocked",
            "impersonat",
            "cloudflare",
            "unable to access the reddit api",
        )
    )


class YtdlpManager:
    """Manages standalone yt-dlp zipapp binary, atomic stable/nightly switching, and cron auto-updates."""

    def __init__(
        self,
        config: AppConfig,
        settings_store: SettingsStore,
        on_status_change: Callable[[dict], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._settings = settings_store
        self._on_status_change = on_status_change
        self._lock = asyncio.Lock()
        self._updating = False
        self._cron_task: asyncio.Task | None = None
        self._effective_cron = self._validate_cron(config.update_cron)
        self._next_update_at: float | None = None
        self._fallback_binary: Path | None = None
        self._unpacked_dir: Path | None = None
        self._impersonate_supported: bool | None = None

    @staticmethod
    def _validate_cron(expr: str) -> str:
        try:
            croniter(expr)
            return expr
        except Exception:
            logger.warning("Invalid YTDLP_UPDATE_CRON=%r, falling back to '0 4 * * *'", expr)
            return "0 4 * * *"

    @property
    def binary_path(self) -> Path:
        if self._config.ytdlp_bin.is_file():
            return self._config.ytdlp_bin
        if self._fallback_binary and self._fallback_binary.is_file():
            return self._fallback_binary
        return self._config.ytdlp_bin

    def _prepare_unpacked_sync(self, zip_path: Path) -> Path | None:
        """Unpack zipimport yt-dlp & compile .pyc bytecode once for ~5x faster subprocess startup."""
        if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
            return None

        digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()[:16]
        target_dir = self._config.ytdlp_dir / f"unpacked-{digest}"

        if not (target_dir / "__main__.py").is_file():
            tmp_dir = self._config.ytdlp_dir / f".unpacked-{digest}-{uuid.uuid4().hex[:8]}"
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(tmp_dir)
                compileall.compile_dir(str(tmp_dir), quiet=1, force=False)
                if target_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                else:
                    os.replace(tmp_dir, target_dir)
            except Exception as exc:
                logger.warning("Failed precompiling yt-dlp zipapp (will run zipapp directly): %s", exc)
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return None

        # Keep current + 1 previous unpacked dir (safe for in-flight jobs), prune older ones
        try:
            unpacked_dirs = sorted(
                (p for p in self._config.ytdlp_dir.iterdir() if p.is_dir() and p.name.startswith("unpacked-")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old_dir in unpacked_dirs[2:]:
                if old_dir != target_dir:
                    shutil.rmtree(old_dir, ignore_errors=True)
        except OSError:
            pass

        return target_dir

    async def _prepare_unpacked(self, zip_path: Path) -> None:
        unpacked = await asyncio.to_thread(self._prepare_unpacked_sync, zip_path)
        self._unpacked_dir = unpacked
        self._impersonate_supported = None
        if unpacked:
            logger.info("Precompiled yt-dlp ready at %s", unpacked.name)

    def has_impersonate_support(self) -> bool:
        """Return True if the active yt-dlp binary supports browser TLS impersonation."""
        if self._impersonate_supported is None:
            cmd = self.command_prefix()
            self._impersonate_supported = bool(
                cmd
                and cmd[0] == sys.executable
                and importlib.util.find_spec("curl_cffi") is not None
            )
        return self._impersonate_supported

    async def _probe_impersonate_support(self) -> bool:
        """Ask the active yt-dlp binary directly whether our impersonation target is available."""
        if not self.binary_path.is_file():
            self._impersonate_supported = False
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command_prefix(),
                "--list-impersonate-targets",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=15)
            output = (
                stdout_b.decode("utf-8", errors="replace")
                + "\n"
                + stderr_b.decode("utf-8", errors="replace")
            )
            target_prefix = IMPERSONATE_FALLBACK_TARGET.lower()
            supported = proc.returncode == 0 and any(
                target_prefix in line.lower() and "unavailable" not in line.lower()
                for line in output.splitlines()
            )
            self._impersonate_supported = supported
            logger.info("yt-dlp browser impersonation (%s): %s", IMPERSONATE_FALLBACK_TARGET, "available" if supported else "unavailable")
            return supported
        except Exception as exc:
            logger.warning("Failed checking yt-dlp impersonation support: %s", exc)
            self._impersonate_supported = False
            return False

    def command_prefix(self) -> list[str]:
        """Return argv prefix to execute yt-dlp fast (prefers precompiled unpacked dir over zipimport)."""
        if self._unpacked_dir and (self._unpacked_dir / "__main__.py").is_file():
            return [sys.executable, str(self._unpacked_dir)]
        bin_path = self.binary_path
        # Zipimport executable starts with shebang + PK zip header; invoke via sys.executable if Python script/zipapp
        try:
            with bin_path.open("rb") as f:
                head = f.read(64)
            if head.startswith(b"#!") and b"python" in head.lower():
                return [sys.executable, str(bin_path)]
        except OSError:
            pass
        return [str(bin_path)]

    async def initialize(self) -> None:
        """Seed yt-dlp binary into /data/yt-dlp if needed and read its current version."""
        self._config.ytdlp_dir.mkdir(parents=True, exist_ok=True)
        target = self._config.ytdlp_bin

        if not target.is_file():
            if self._config.ytdlp_seed_path.is_file():
                tmp = self._config.ytdlp_dir / ".yt-dlp.seed"
                shutil.copy2(self._config.ytdlp_seed_path, tmp)
                os.chmod(tmp, 0o755)
                os.replace(tmp, target)
                logger.info("Seeded yt-dlp binary from %s to %s", self._config.ytdlp_seed_path, target)
            else:
                system_bin = shutil.which("yt-dlp")
                if system_bin:
                    self._fallback_binary = Path(system_bin)
                    logger.info("Using system yt-dlp binary at %s", self._fallback_binary)
                else:
                    logger.warning("No yt-dlp binary found at %s or PATH", target)

        if self.binary_path.is_file():
            await self._prepare_unpacked(self.binary_path)
            await self._probe_impersonate_support()

        version = await self.read_version()
        if version:
            self._settings.update(ytdlp_version=version)
            logger.info(
                "yt-dlp ready: version=%s channel=%s cron=%r",
                version,
                self._settings.get().ytdlp_channel,
                self._effective_cron,
            )

    async def read_version(self, bin_path: Path | None = None) -> str | None:
        path = bin_path or self.binary_path
        if not path.is_file():
            return None
        try:
            with path.open("rb") as f:
                head = f.read(64)
            cmd = [sys.executable, str(path), "--version"] if (head.startswith(b"#!") and b"python" in head.lower()) else [str(path), "--version"]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            if proc.returncode == 0:
                return stdout.decode("utf-8", errors="replace").strip().splitlines()[0]
        except Exception as exc:
            logger.warning("Failed reading yt-dlp version from %s: %s", path, exc)
        return None

    def get_status(self) -> dict:
        s = self._settings.get()
        return {
            "ytdlp_channel": s.ytdlp_channel,
            "ytdlp_version": s.ytdlp_version,
            "updating": self._updating,
            "update_cron": self._effective_cron,
            "next_update_at": self._next_update_at,
            "last_update_at": s.last_update_at,
            "last_update_status": s.last_update_status,
            "last_update_message": s.last_update_message,
            "transcode_recommend_mb": self._config.transcode_recommend_mb,
            "max_concurrent_downloads": self._config.max_concurrent_downloads,
            "max_concurrent_per_site": self._config.max_concurrent_per_site,
            "max_concurrent_transcodes": self._config.max_concurrent_transcodes,
            "max_live_duration_seconds": self._config.max_live_duration_seconds,
            "ready_ttl_seconds": self._config.ready_ttl_seconds,
            "cancelled_ttl_seconds": self._config.cancelled_ttl_seconds,
        }

    async def _emit_status(self) -> None:
        if self._on_status_change:
            try:
                await self._on_status_change(self.get_status())
            except Exception:
                logger.exception("Error broadcasting yt-dlp settings update")

    async def set_channel_and_update(self, channel: Channel) -> dict:
        self._settings.update(ytdlp_channel=channel)
        return await self.update_now(channel=channel, reason=f"channel switch ({channel})")

    async def update_now(self, channel: Channel | None = None, reason: str = "manual") -> dict:
        target_channel = channel or self._settings.get().ytdlp_channel

        async with self._lock:
            self._updating = True
            self._settings.update(
                ytdlp_channel=target_channel,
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

                # Use "<channel>@latest" so switching from nightly back to stable downgrades cleanly,
                # while staying up-to-date on the same channel remains a no-op.
                update_spec = f"{target_channel}@latest"
                with staging_path.open("rb") as f:
                    head = f.read(64)
                if head.startswith(b"#!") and b"python" in head.lower():
                    cmd = [sys.executable, str(staging_path), "--update-to", update_spec]
                else:
                    cmd = [str(staging_path), "--update-to", update_spec]

                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=180)
                output = (
                    stdout_b.decode("utf-8", errors="replace").strip()
                    + "\n"
                    + stderr_b.decode("utf-8", errors="replace").strip()
                ).strip()

                if proc.returncode != 0:
                    raise RuntimeError(output or f"yt-dlp updater exited with code {proc.returncode}")

                new_version = await self.read_version(staging_path)
                if not new_version:
                    raise RuntimeError("Updated yt-dlp binary failed version verification.")

                os.chmod(staging_path, 0o755)
                os.replace(staging_path, self._config.ytdlp_bin)
                self._fallback_binary = None
                await self._prepare_unpacked(self._config.ytdlp_bin)
                await self._probe_impersonate_support()

                last_line = output.splitlines()[-1] if output else f"Updated to {new_version}"
                self._settings.update(
                    ytdlp_channel=target_channel,
                    ytdlp_version=new_version,
                    last_update_at=time.time(),
                    last_update_status="ok",
                    last_update_message=last_line[:300],
                )
                logger.info("yt-dlp update (%s) succeeded: %s (%s)", reason, new_version, target_channel)
            except Exception as exc:
                logger.exception("yt-dlp update (%s) failed", reason)
                staging_path.unlink(missing_ok=True)
                self._settings.update(
                    last_update_at=time.time(),
                    last_update_status="error",
                    last_update_message=str(exc)[:300],
                )
            finally:
                self._updating = False
                await self._emit_status()

        return self.get_status()

    def start_scheduler(self) -> None:
        if self._cron_task is None or self._cron_task.done():
            self._cron_task = asyncio.create_task(self._cron_loop(), name="ytdlp-cron-updater")

    async def stop_scheduler(self) -> None:
        if self._cron_task and not self._cron_task.done():
            self._cron_task.cancel()
            try:
                await self._cron_task
            except asyncio.CancelledError:
                pass

    async def _cron_loop(self) -> None:
        while True:
            try:
                now_dt = datetime.now().astimezone()
                itr = croniter(self._effective_cron, now_dt)
                next_dt = itr.get_next(datetime)
                self._next_update_at = next_dt.timestamp()
                delay = max(1.0, (next_dt - now_dt).total_seconds())
                logger.info(
                    "Next scheduled yt-dlp update (%s): %s (in %.0fs)",
                    self._effective_cron,
                    next_dt.isoformat(),
                    delay,
                )
                await asyncio.sleep(delay)
                await self.update_now(reason="scheduled cron")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in yt-dlp cron loop; retrying in 60s")
                await asyncio.sleep(60)
