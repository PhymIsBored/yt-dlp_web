from __future__ import annotations

import asyncio
import compileall
import contextlib
import hashlib
import importlib.util
import logging
import os
import shutil
import signal
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Iterator

from croniter import croniter

from app.config import AppConfig, Channel, SettingsStore, terminate_process_group

logger = logging.getLogger(__name__)

IMPERSONATE_FALLBACK_TARGET = "chrome"
MAX_SHORT_CMD_STDOUT_BYTES = 2 * 1024 * 1024
MAX_SHORT_CMD_STDERR_BYTES = 512 * 1024
STALE_UNPACK_TMP_SECONDS = 600.0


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


def _exec_prefix_for(path: Path) -> list[str]:
    """Return argv prefix to run a yt-dlp binary (invokes via sys.executable for Python scripts/zipapps)."""
    try:
        with path.open("rb") as f:
            head = f.read(64)
        if head.startswith(b"#!") and b"python" in head.lower():
            return [sys.executable, str(path)]
    except OSError:
        pass
    return [str(path)]


async def _read_capped(stream: asyncio.StreamReader, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if total < max_bytes:
            take = chunk[: max_bytes - total]
            chunks.append(take)
            total += len(take)
    return b"".join(chunks)


async def _run_short_cmd(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    """Run a subprocess in its own process group with bounded output buffers and clean kill+reap on timeout/cancel."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    stdout_task = asyncio.create_task(_read_capped(proc.stdout, MAX_SHORT_CMD_STDOUT_BYTES))
    stderr_task = asyncio.create_task(_read_capped(proc.stderr, MAX_SHORT_CMD_STDERR_BYTES))
    try:
        stdout_b, stderr_b = await asyncio.wait_for(asyncio.gather(stdout_task, stderr_task), timeout=timeout)
        await proc.wait()
        return proc.returncode or 0, stdout_b, stderr_b
    except BaseException:
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        await terminate_process_group(proc, signal.SIGKILL, grace_seconds=1.0)
        raise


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
        self._update_task: asyncio.Task | None = None
        self._cron_task: asyncio.Task | None = None
        self._effective_cron = self._validate_cron(config.update_cron)
        self._next_update_at: float | None = None
        self._fallback_binary: Path | None = None
        self._unpacked_dir: Path | None = None
        self._impersonate_supported: bool | None = None
        self._unpacked_ref_lock = threading.Lock()
        self._active_unpacked_refs: dict[Path, int] = {}

    @property
    def is_updating(self) -> bool:
        return self._updating or self._lock.locked()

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

        # Refresh mtime on active dir so reuse always counts as most recent
        try:
            os.utime(target_dir, None)
        except OSError:
            pass

        # Prune stale crashed .unpacked-* temp dirs and older unpacked-* dirs not referenced by active jobs
        now = time.time()
        try:
            with self._unpacked_ref_lock:
                pinned = {p for p, count in self._active_unpacked_refs.items() if count > 0}

            for entry in list(self._config.ytdlp_dir.iterdir()):
                if entry.is_dir() and entry.name.startswith(".unpacked-"):
                    try:
                        if now - entry.stat().st_mtime > STALE_UNPACK_TMP_SECONDS:
                            shutil.rmtree(entry, ignore_errors=True)
                    except OSError:
                        pass

            unpacked_dirs = sorted(
                (p for p in self._config.ytdlp_dir.iterdir() if p.is_dir() and p.name.startswith("unpacked-")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old_dir in unpacked_dirs[2:]:
                if old_dir != target_dir and old_dir not in pinned:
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
            with self.acquire_command_prefix() as prefix:
                rc, stdout_b, stderr_b = await _run_short_cmd(
                    [*prefix, "--list-impersonate-targets"],
                    timeout=15,
                )
            output = (
                stdout_b.decode("utf-8", errors="replace")
                + "\n"
                + stderr_b.decode("utf-8", errors="replace")
            )
            target_prefix = IMPERSONATE_FALLBACK_TARGET.lower()
            supported = rc == 0 and any(
                target_prefix in line.lower() and "unavailable" not in line.lower()
                for line in output.splitlines()
            )
            self._impersonate_supported = supported
            logger.info(
                "yt-dlp browser impersonation (%s): %s",
                IMPERSONATE_FALLBACK_TARGET,
                "available" if supported else "unavailable",
            )
            return supported
        except Exception as exc:
            logger.warning("Failed checking yt-dlp impersonation support: %s", exc)
            self._impersonate_supported = False
            return False

    def command_prefix(self) -> list[str]:
        """Return argv prefix to execute yt-dlp fast (prefers precompiled unpacked dir over zipimport)."""
        if self._unpacked_dir and (self._unpacked_dir / "__main__.py").is_file():
            return [sys.executable, str(self._unpacked_dir)]
        return _exec_prefix_for(self.binary_path)

    @contextlib.contextmanager
    def acquire_command_prefix(self) -> Iterator[list[str]]:
        """Acquire a lease on the current unpacked directory so concurrent updates cannot prune it mid-job."""
        leased: Path | None = None
        with self._unpacked_ref_lock:
            candidate = self._unpacked_dir
            if candidate and (candidate / "__main__.py").is_file():
                leased = candidate
                self._active_unpacked_refs[leased] = self._active_unpacked_refs.get(leased, 0) + 1
        try:
            if leased is not None:
                yield [sys.executable, str(leased)]
            else:
                yield _exec_prefix_for(self.binary_path)
        finally:
            if leased is not None:
                with self._unpacked_ref_lock:
                    rem = self._active_unpacked_refs.get(leased, 1) - 1
                    if rem <= 0:
                        self._active_unpacked_refs.pop(leased, None)
                    else:
                        self._active_unpacked_refs[leased] = rem

    async def initialize(self) -> None:
        """Seed yt-dlp binary into /data/yt-dlp if needed and read its current version."""
        self._config.ytdlp_dir.mkdir(parents=True, exist_ok=True)
        target = self._config.ytdlp_bin

        if not target.is_file():
            if self._config.ytdlp_seed_path.is_file():
                def _seed_sync() -> None:
                    tmp = self._config.ytdlp_dir / f".yt-dlp.seed-{uuid.uuid4().hex[:8]}"
                    shutil.copy2(self._config.ytdlp_seed_path, tmp)
                    os.chmod(tmp, 0o755)
                    os.replace(tmp, target)

                await asyncio.to_thread(_seed_sync)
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
            rc, stdout, _ = await _run_short_cmd([*_exec_prefix_for(path), "--version"], timeout=15)
            if rc == 0:
                lines = stdout.decode("utf-8", errors="replace").strip().splitlines()
                return lines[0] if lines else None
        except Exception as exc:
            logger.warning("Failed reading yt-dlp version from %s: %s", path, exc)
        return None

    def get_status(self) -> dict:
        s = self._settings.get()
        return {
            "ytdlp_channel": s.ytdlp_channel,
            "ytdlp_version": s.ytdlp_version,
            "updating": self._updating,
            "allow_settings_update": self._config.allow_settings_update,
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
            "max_playlist_entries": 250,
        }

    async def _emit_status(self) -> None:
        if self._on_status_change:
            try:
                await self._on_status_change(self.get_status())
            except Exception:
                logger.exception("Error broadcasting yt-dlp settings update")

    def start_background_update(
        self,
        *,
        channel: Channel | None = None,
        reason: str = "manual",
    ) -> tuple[bool, dict]:
        """Trigger a single background update; returns (False, status) if an update is already running."""
        if self.is_updating:
            return False, self.get_status()
        self._updating = True
        task_name = "ytdlp-channel-switch" if channel else "ytdlp-manual-update"
        task = asyncio.create_task(
            self.update_now(channel=channel, reason=reason),
            name=task_name,
        )

        def _on_done(t: asyncio.Task) -> None:
            if not self._lock.locked():
                self._updating = False
            if not t.cancelled():
                exc = t.exception()
                if exc:
                    logger.error("Background yt-dlp update task failed: %s", exc)

        task.add_done_callback(_on_done)
        self._update_task = task
        return True, self.get_status()

    async def set_channel_and_update(self, channel: Channel) -> dict:
        return await self.update_now(channel=channel, reason=f"channel switch ({channel})")

    async def update_now(
        self,
        channel: Channel | None = None,
        reason: str = "manual",
        *,
        skip_if_busy: bool = False,
    ) -> dict:
        if skip_if_busy and self.is_updating:
            return self.get_status()
        async with self._lock:
            target_channel = channel or self._settings.get().ytdlp_channel
            self._updating = True
            self._settings.update(
                last_update_status="updating",
                last_update_message=f"Updating to {target_channel} ({reason})…",
            )
            await self._emit_status()

            staging_path = self._config.ytdlp_dir / f"yt-dlp.updating-{uuid.uuid4().hex[:8]}"
            try:
                source_bin = self.binary_path
                if not source_bin.is_file():
                    raise RuntimeError("yt-dlp binary is not installed.")

                def _stage_sync() -> None:
                    shutil.copy2(source_bin, staging_path)
                    os.chmod(staging_path, 0o755)

                await asyncio.to_thread(_stage_sync)

                # Use "<channel>@latest" so switching from nightly back to stable downgrades cleanly,
                # while staying up-to-date on the same channel remains a no-op.
                update_spec = f"{target_channel}@latest"
                cmd = [*_exec_prefix_for(staging_path), "--update-to", update_spec]
                rc, stdout_b, stderr_b = await _run_short_cmd(cmd, timeout=180)
                output = (
                    stdout_b.decode("utf-8", errors="replace").strip()
                    + "\n"
                    + stderr_b.decode("utf-8", errors="replace").strip()
                ).strip()

                if rc != 0:
                    raise RuntimeError(output or f"yt-dlp updater exited with code {rc}")

                new_version = await self.read_version(staging_path)
                if not new_version:
                    raise RuntimeError("Updated yt-dlp binary failed version verification.")

                def _promote_sync() -> None:
                    os.chmod(staging_path, 0o755)
                    os.replace(staging_path, self._config.ytdlp_bin)

                await asyncio.to_thread(_promote_sync)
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
                self._settings.update(
                    last_update_at=time.time(),
                    last_update_status="error",
                    last_update_message=str(exc)[:300],
                )
            finally:
                await asyncio.to_thread(staging_path.unlink, True)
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
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _cron_loop(self) -> None:
        while True:
            try:
                now_dt = datetime.now().astimezone()
                itr = croniter(self._effective_cron, now_dt)
                next_dt = itr.get_next(datetime)
                self._next_update_at = next_dt.timestamp()
                await self._emit_status()
                delay = max(1.0, (next_dt - now_dt).total_seconds())
                logger.info(
                    "Next scheduled yt-dlp update (%s): %s (in %.0fs)",
                    self._effective_cron,
                    next_dt.isoformat(),
                    delay,
                )
                await asyncio.sleep(delay)
                await self.update_now(reason="scheduled cron", skip_if_busy=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in yt-dlp cron loop; retrying in 60s")
                await asyncio.sleep(60)
