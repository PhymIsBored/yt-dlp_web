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
    removed = 0
    with suppress(OSError):
        for entry in [p for p in directory.iterdir() if p.name not in skip]:
            with suppress(OSError):
                if not min_age or now - entry.stat().st_mtime > min_age:
                    (shutil.rmtree if entry.is_dir() else Path.unlink)(entry)
                    removed += 1
    return removed

class CleanupWorker:
    def __init__(self, config: AppConfig, queue_manager: QueueManager, cookie_manager: CookieManager) -> None:
        self._config, self._queue, self._cookies = config, queue_manager, cookie_manager
        self._task: asyncio.Task | None = None

    def startup_sweep(self) -> int:
        if removed := _sweep_dir(self._config.downloads_dir):
            logger.info("Startup sweep removed %d leftover download item(s)", removed)
        return removed

    async def cleanup_once(self) -> dict[str, int]:
        now, cfg, expired_jobs = time.time(), self._config, 0
        ttls = dict.fromkeys(DONE_JOB_STATUSES, cfg.ready_ttl_seconds) | dict.fromkeys(
            ("cancelled", "failed"), cfg.cancelled_ttl_seconds
        ) | dict.fromkeys(ACTIVE_JOB_STATUSES, cfg.active_ttl_seconds)
        for job in self._queue.all_jobs():
            if job.active_transfers <= 0 and (age := now - job.updated_at) > ttls.get(job.status, float("inf")):
                if job.status in ACTIVE_JOB_STATUSES:
                    logger.warning("Expiring stuck job %s (status=%s, age=%.0fs)", job.id, job.status, age)
                await self._queue.expire_job(job)
                expired_jobs += 1
        tmp_skip = {"cache", "deno"} | self._queue.active_tmp_names()
        _sweep_dir(cfg.tmp_dir, skip=tmp_skip, min_age=max(3600, cfg.active_ttl_seconds), now=now)
        stats = {
            "expired_jobs": expired_jobs,
            "orphan_dirs": _sweep_dir(cfg.downloads_dir, skip=self._queue.tracked_job_ids(), min_age=60.0, now=now),
            "stale_cookie_sessions": self._cookies.cleanup_stale_sessions(cfg.session_cookie_ttl_days),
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
            except Exception:
                logger.exception("Unexpected error in cleanup loop")
