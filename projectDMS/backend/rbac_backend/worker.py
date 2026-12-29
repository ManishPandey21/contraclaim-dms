"""Worker process entrypoint for queue consumers."""

from __future__ import annotations

import asyncio
import logging
import signal

from .core.config import settings
from .core.database import connect as connect_database, disconnect as disconnect_database
from .services.background_jobs import (
    start_background_services,
    start_document_extraction_workers,
    stop_background_services,
    stop_document_extraction_workers,
)
from .services.contract_ingest_queue import start_contract_ingest_queue, stop_contract_ingest_queue
from .services.contract_reprojection_runtime import (
    ContractReprojectionRuntime,
    ReprojectionPassReport,
    start_contract_reprojection_runtime,
    stop_contract_reprojection_runtime,
)
from .services.letter_drafting.drafting_queue import start_drafting_queue, stop_drafting_queue
from .services.arbitration_drafting.filing_export_queue import (
    start_filing_export_queue,
    stop_filing_export_queue,
)
from .services.runtime_state import get_runtime_state
from .services.scheduler import start_scheduler, stop_scheduler

logger = logging.getLogger(__name__)


async def run_contract_reprojection_pass(db, *, runtime=None) -> ReprojectionPassReport:
    """One pass of the contract-worker's Contract Master reprojection owner.

    The loop started below calls exactly this; exposed so a test drives the same
    code path the deployed process runs, instead of marking a projection current
    by hand.
    """
    runtime = runtime or ContractReprojectionRuntime(db)
    return await runtime.run_once()


async def _run() -> None:
    settings.validate_runtime_configuration()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    # Establish the DB connection (also builds indexes) before running jobs.
    await connect_database()

    if settings.START_BACKGROUND_SERVICES:
        await start_background_services()
    if settings.START_DOCUMENT_EXTRACTION_WORKERS:
        await start_document_extraction_workers()
    if settings.START_CONTRACT_QUEUE_WORKERS:
        await start_contract_ingest_queue()
    if settings.START_DRAFTING_QUEUE_WORKERS:
        await start_drafting_queue()
    if settings.START_FILING_EXPORT_QUEUE_WORKERS:
        await start_filing_export_queue()
    if settings.START_CONTRACT_REPROJECTION_WORKERS:
        from .core.database import get_database

        await start_contract_reprojection_runtime(
            await get_database(),
            interval_seconds=float(settings.CONTRACT_REPROJECTION_POLL_SECONDS),
        )
    # getattr: the flag defaults to off wherever a settings object predates it.
    run_event_register = bool(getattr(settings, "START_EVENT_REGISTER_WORKERS", False))
    if run_event_register:
        from .core.database import get_database
        from .services.event_register.runtime import start_event_register_worker

        await start_event_register_worker(await get_database(), settings)
    # H2: run the leader-locked cron scheduler here (set RUN_SCHEDULER=true on
    # the worker, false on the web tier, for a clean single-owner setup).
    scheduler = await start_scheduler()

    logger.info("Worker process started")
    try:
        await stop_event.wait()
    finally:
        # Reprojection first: releasing an in-flight claim must not wait behind
        # the scheduler inside Docker's stop grace period.
        if settings.START_CONTRACT_REPROJECTION_WORKERS:
            await stop_contract_reprojection_runtime()
        if run_event_register:
            from .services.event_register.runtime import stop_event_register_worker

            await stop_event_register_worker()
        await stop_scheduler(scheduler)
        if settings.START_CONTRACT_QUEUE_WORKERS:
            await stop_contract_ingest_queue()
        if settings.START_DRAFTING_QUEUE_WORKERS:
            await stop_drafting_queue()
        if settings.START_FILING_EXPORT_QUEUE_WORKERS:
            await stop_filing_export_queue()
        if settings.START_DOCUMENT_EXTRACTION_WORKERS:
            await stop_document_extraction_workers()
        if settings.START_BACKGROUND_SERVICES:
            await stop_background_services()
        await disconnect_database()
        await get_runtime_state().close()
        logger.info("Worker process stopped")


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
