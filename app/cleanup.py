from __future__ import annotations

import asyncio
import logging
import shutil
import time
from contextlib import suppress
from pathlib import Path

from app.config import AppConfig
from app.cookies import CookieManager
from app.models import ACTIVE_JOB_STATUSES, DONE_JOB_STATUSES
from app.queue_manager import QueueManager

logger = logging.getLogger(__name__)


def _sweep_dir(directory: Path, *, skip: set[str] | tuple = (), min_age: float = 0.0, now: float = 0.0) -> int:
    if not directory.is_dir():
        return 0
    removed = 0
    with suppress(OSError):
        for entry in [p for p in directory.iterdir() if p.name not in skip]:
            with suppress(OSError):
                if not min_age or now - entry.stat().st_mtime > min_age:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
                    removed += 1
    return removed


class CleanupWorker:
    """Periodically purges expired downloads, orphaned temp directories, and stale private cookie sessions."""

    def __init__(self, config: AppConfig, queue_manager: QueueManager, cookie_manager: CookieManager) -> None:
        self._config, self._queue, self._cookies = config, queue_manager, cookie_manager
        self._task: asyncio.Task | None = None

    def startup_sweep(self) -> int:
        """Clean leftover download directories from a prior container run."""
        if removed := _sweep_dir(self._config.downloads_dir):
            logger.info("Startup sweep removed %d leftover download item(s)", removed)
        return removed

    def _sweep_disk_orphans_sync(
        self,
        now: float,
        tracked_job_ids: set[str],
        active_tmp: set[str],
    ) -> int:
        orphan_dirs = _sweep_dir(self._config.downloads_dir, skip=tracked_job_ids, min_age=60.0, now=now)
        # Sweep stale probe/job temp files (protecting any actively referenced per-job files)
        tmp_skip = {"cache", "deno"} | active_tmp
        _sweep_dir(self._config.tmp_dir, skip=tmp_skip, min_age=max(3600, self._config.active_ttl_seconds), now=now)
        return orphan_dirs

    async def cleanup_once(self) -> dict[str, int]:
        now, cfg, expired_jobs = time.time(), self._config, 0
        ttls = (
            dict.fromkeys(DONE_JOB_STATUSES, cfg.ready_ttl_seconds)
            | dict.fromkeys(("cancelled", "failed"), cfg.cancelled_ttl_seconds)
            | dict.fromkeys(ACTIVE_JOB_STATUSES, cfg.active_ttl_seconds)
        )
        for job in list(self._queue.all_jobs()):
            if job.active_transfers <= 0 and (age := now - job.updated_at) > ttls.get(job.status, float("inf")):
                if job.status in ACTIVE_JOB_STATUSES:
                    logger.warning("Expiring stuck job %s (status=%s, age=%.0fs)", job.id, job.status, age)
                await self._queue.expire_job(job)
                expired_jobs += 1

        tracked = self._queue.tracked_job_ids()
        active_tmp = self._queue.active_tmp_names()
        orphan_dirs = await asyncio.to_thread(self._sweep_disk_orphans_sync, now, tracked, active_tmp)
        stale_cookie_sessions = await asyncio.to_thread(
            self._cookies.cleanup_stale_sessions, cfg.session_cookie_ttl_days
        )

        stats = {
            "expired_jobs": expired_jobs,
            "orphan_dirs": orphan_dirs,
            "stale_cookie_sessions": stale_cookie_sessions,
        }
        if any(stats.values()):
            logger.info("Cleanup swept: %s", " ".join(f"{k}={v}" for k, v in stats.items()))
        return stats

    def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="stale-cleanup")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._config.cleanup_interval_seconds)
                await self.cleanup_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in cleanup loop")
