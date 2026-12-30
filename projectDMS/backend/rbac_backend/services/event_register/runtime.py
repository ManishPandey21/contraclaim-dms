"""The worker that carries out queued register runs.

Started only where ``START_EVENT_REGISTER_WORKERS`` is set, and idle unless
``EVENT_REGISTER_ENABLED`` is. One run at a time per worker; the lease is
extended while a run is being worked and a run whose worker stops answering
is taken up again by another. A run that fails is recorded with its error and
tried again up to the configured number of attempts; then it stays failed,
visibly, and nothing is marked done.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from typing import Any, Optional

from .processor import RunProcessor
from .runs import RunQueue

__all__ = ["RegisterWorker", "start_event_register_worker", "stop_event_register_worker"]

logger = logging.getLogger(__name__)


class RegisterWorker:
    def __init__(self, db: Any, *, settings: Any, worker_id: Optional[str] = None, idle_seconds: float = 5.0) -> None:
        self.db = db
        self.settings = settings
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.idle_seconds = idle_seconds
        self.queue = RunQueue(db, lease_seconds=settings.EVENT_REGISTER_RUN_LEASE_SECONDS,
                              max_attempts=settings.EVENT_REGISTER_RUN_MAX_ATTEMPTS)
        self._stop = asyncio.Event()

    async def run_one(self) -> Optional[str]:
        """Carry out one waiting run. Returns its final status, or ``None`` when nothing was waiting."""
        if not getattr(self.settings, "EVENT_REGISTER_ENABLED", False):
            return None
        run = await self.queue.claim(self.worker_id)
        if run is None:
            return None
        run_id = run["run_id"]

        async def heartbeat() -> bool:
            return await self.queue.heartbeat(run_id, self.worker_id)

        try:
            counts = await RunProcessor(self.db, settings=self.settings, heartbeat=heartbeat).process(run)
        except Exception as exc:  # fail-visible: the error is kept on the run
            logger.warning("[event_register] run %s failed", run_id, exc_info=True)
            return await self.queue.fail(run_id, self.worker_id, f"{type(exc).__name__}: {exc}")
        done = await self.queue.complete(run_id, self.worker_id, counts)
        return "completed" if done else "lost"

    async def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                outcome = await self.run_one()
            except Exception:
                logger.warning("[event_register] worker loop error", exc_info=True)
                outcome = None
            if outcome is None:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.idle_seconds)
                except asyncio.TimeoutError:
                    pass

    def stop(self) -> None:
        self._stop.set()


_worker: Optional[RegisterWorker] = None
_task: Optional["asyncio.Task[None]"] = None


async def start_event_register_worker(db: Any, settings: Any) -> None:
    global _worker, _task
    if _task is not None and not _task.done():
        return
    _worker = RegisterWorker(db, settings=settings)
    _task = asyncio.create_task(_worker.run_forever(), name="event-register-worker")
    logger.info("[event_register] worker started as %s", _worker.worker_id)


async def stop_event_register_worker() -> None:
    global _worker, _task
    if _worker is not None:
        _worker.stop()
    if _task is not None:
        try:
            await asyncio.wait_for(_task, timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            _task.cancel()
    _worker, _task = None, None
