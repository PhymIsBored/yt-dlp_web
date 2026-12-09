from __future__ import annotations

import asyncio
import logging
import shutil
import time

from app.config import AppConfig
from app.cookies import CookieManager
from app.queue_manager import QueueManager

logger = logging.getLogger(__name__)


class CleanupWorker:
    """Periodically purges expired downloads, orphaned temp directories, and stale private cookie sessions."""

    def __init__(
        self,
        config: AppConfig,
        queue_manager: QueueManager,
        cookie_manager: CookieManager,
    ) -> None:
        self._config = config
        self._queue = queue_manager
        self._cookies = cookie_manager
        self._task: asyncio.Task | None = None

    def startup_sweep(self) -> int:
        """Clean leftover download directories from a prior container run."""
        removed = 0
        downloads_dir = self._config.downloads_dir
        if downloads_dir.is_dir():
            for entry in list(downloads_dir.iterdir()):
                try:
                    if entry.is_dir():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
                    removed += 1
                except OSError:
                    pass
        if removed:
            logger.info("Startup sweep removed %d leftover download item(s)", removed)
        return removed

    def _sweep_disk_orphans_sync(
        self,
        now: float,
        tracked_job_ids: set[str],
        active_tmp: set[str],
    ) -> int:
        orphan_dirs = 0
        downloads_dir = self._config.downloads_dir
        if downloads_dir.is_dir():
            for entry in list(downloads_dir.iterdir()):
                if entry.name in tracked_job_ids:
                    continue
                try:
                    mtime = entry.stat().st_mtime
                    if now - mtime > 60:
                        if entry.is_dir():
                            shutil.rmtree(entry)
                        else:
                            entry.unlink()
                        orphan_dirs += 1
                except OSError:
                    pass

        # Sweep stale probe/job temp files (protecting any actively referenced per-job files)
        tmp_dir = self._config.tmp_dir
        tmp_ttl = max(3600, self._config.active_ttl_seconds)
        if tmp_dir.is_dir():
            for entry in list(tmp_dir.iterdir()):
                if entry.name in {"cache", "deno"} or entry.name in active_tmp:
                    continue
                try:
                    if now - entry.stat().st_mtime > tmp_ttl:
                        if entry.is_dir():
                            shutil.rmtree(entry)
                        else:
                            entry.unlink()
                except OSError:
                    pass

        return orphan_dirs

    async def cleanup_once(self) -> dict[str, int]:
        now = time.time()
        expired_jobs = 0

        for job in list(self._queue.all_jobs()):
            if job.active_transfers > 0:
                continue
            age = now - job.updated_at

            if job.status in {"ready", "downloaded"} and age > self._config.ready_ttl_seconds:
                await self._queue.expire_job(job)
                expired_jobs += 1
            elif job.status in {"cancelled", "failed"} and age > self._config.cancelled_ttl_seconds:
                await self._queue.expire_job(job)
                expired_jobs += 1
            elif (
                job.status in {"queued", "starting", "downloading", "recording", "processing", "transcoding"}
                and age > self._config.active_ttl_seconds
            ):
                logger.warning("Expiring stuck job %s (status=%s, age=%.0fs)", job.id, job.status, age)
                await self._queue.expire_job(job)
                expired_jobs += 1

        tracked = self._queue.tracked_job_ids()
        active_tmp = self._queue.active_tmp_names()
        orphan_dirs = await asyncio.to_thread(self._sweep_disk_orphans_sync, now, tracked, active_tmp)
        stale_cookie_sessions = await asyncio.to_thread(
            self._cookies.cleanup_stale_sessions, self._config.session_cookie_ttl_days
        )

        if expired_jobs or orphan_dirs or stale_cookie_sessions:
            logger.info(
                "Cleanup swept: expired_jobs=%d orphan_dirs=%d stale_cookie_sessions=%d",
                expired_jobs,
                orphan_dirs,
                stale_cookie_sessions,
            )
        return {
            "expired_jobs": expired_jobs,
            "orphan_dirs": orphan_dirs,
            "stale_cookie_sessions": stale_cookie_sessions,
        }

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="stale-cleanup")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._config.cleanup_interval_seconds)
                await self.cleanup_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in cleanup loop")
