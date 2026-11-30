# services/background_jobs.py - UPDATED WITH MISSING FUNCTIONS

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional
from datetime import datetime, timedelta, timezone
from enum import Enum
from dataclasses import dataclass, field
from uuid import uuid4
import traceback

logger = logging.getLogger(__name__)

class JobStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

@dataclass
class Job:
    id: str
    name: str
    func: Callable
    args: tuple = field(default_factory=tuple)
    kwargs: dict = field(default_factory=dict)
    status: JobStatus = JobStatus.PENDING
    created_at: datetime = field(default_factory=datetime.utcnow)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    result: Any = None
    error: Optional[str] = None
    retry_count: int = 0
    max_retries: int = 3
    priority: int = 0  # Higher number = higher priority, note: priority not enforced in queue

class BackgroundJobProcessor:
    """
    Background job processor using asyncio.
    Note: Job priority is not enforced due to use of simple asyncio.Queue.
    Consider a PriorityQueue or external queue like Celery for real priority support.
    """

    def __init__(self, max_workers: int = 5):
        self.max_workers = max_workers
        self.jobs: Dict[str, Job] = {}
        self.job_queue: asyncio.Queue = asyncio.Queue()
        self.workers: List[asyncio.Task] = []
        self.running = False
        self._stats = {
            'total_jobs': 0,
            'completed_jobs': 0,
            'failed_jobs': 0,
            'cancelled_jobs': 0,
        }

    async def start(self):
        if self.running:
            return

        self.running = True
        logger.info(f"Starting background job processor with {self.max_workers} workers")

        for i in range(self.max_workers):
            worker = asyncio.create_task(self._worker(f"worker-{i}"))
            self.workers.append(worker)

    async def stop(self):
        if not self.running:
            return

        logger.info("Stopping background job processor")
        self.running = False

        for worker in self.workers:
            worker.cancel()

        # Await worker shutdown with timeout to avoid indefinite waits
        try:
            await asyncio.wait_for(asyncio.gather(*self.workers, return_exceptions=True), timeout=10)
        except asyncio.TimeoutError:
            logger.warning("Timeout waiting for workers to stop")

        self.workers.clear()

    async def _worker(self, worker_name: str):
        logger.info(f"Worker {worker_name} started")

        while self.running:
            try:
                job: Job = await asyncio.wait_for(self.job_queue.get(), timeout=1.0)

                if job.status == JobStatus.CANCELLED:
                    continue

                logger.info(f"Worker {worker_name} processing job {job.id}: {job.name}")
                await self._execute_job(job)

            except asyncio.TimeoutError:
                continue
            except Exception as e:
                logger.error(f"Worker {worker_name} error: {e}")
                logger.debug(traceback.format_exc())
                continue

        logger.info(f"Worker {worker_name} stopped")

    async def _execute_job(self, job: Job):
        job.status = JobStatus.RUNNING
        job.started_at = datetime.utcnow()

        try:
            if asyncio.iscoroutinefunction(job.func):
                result = await job.func(*job.args, **job.kwargs)
            else:
                result = job.func(*job.args, **job.kwargs)

            job.result = result
            job.status = JobStatus.COMPLETED
            job.completed_at = datetime.utcnow()
            self._stats['completed_jobs'] += 1
            logger.info(f"Job {job.id} completed successfully")

        except Exception as e:
            job.error = str(e)
            job.retry_count += 1

            if job.retry_count <= job.max_retries:
                job.status = JobStatus.PENDING
                await self.job_queue.put(job)
                logger.warning(f"Job {job.id} failed, retrying ({job.retry_count}/{job.max_retries}): {e}")
            else:
                job.status = JobStatus.FAILED
                job.completed_at = datetime.utcnow()
                self._stats['failed_jobs'] += 1
                logger.error(f"Job {job.id} failed permanently: {e}")
                logger.error(traceback.format_exc())

    async def submit_job(self, name: str, func: Callable, *args, priority: int = 0, max_retries: int = 3, **kwargs) -> str:
        """
        Submit a job for processing.
        Note: priority parameter is currently informational only.
        """
        job_id = str(uuid4())
        job = Job(
            id=job_id,
            name=name,
            func=func,
            args=args,
            kwargs=kwargs,
            priority=priority,
            max_retries=max_retries,
        )

        self.jobs[job_id] = job
        await self.job_queue.put(job)
        self._stats['total_jobs'] += 1
        logger.info(f"Submitted job {job_id}: {name}")
        return job_id

    def get_job(self, job_id: str) -> Optional[Job]:
        return self.jobs.get(job_id)

    def get_job_status(self, job_id: str) -> Optional[JobStatus]:
        job = self.jobs.get(job_id)
        return job.status if job else None

    def cancel_job(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job and job.status == JobStatus.PENDING:
            job.status = JobStatus.CANCELLED
            self._stats['cancelled_jobs'] += 1
            logger.info(f"Cancelled job {job_id}")
            return True
        return False

    def get_stats(self) -> Dict[str, Any]:
        active_jobs = sum(1 for job in self.jobs.values() if job.status in [JobStatus.PENDING, JobStatus.RUNNING])
        return {
            **self._stats,
            'active_jobs': active_jobs,
            'queue_size': self.job_queue.qsize(),
            'workers': len(self.workers),
            'running': self.running,
        }

    def cleanup_old_jobs(self, max_age_hours: int = 24):
        cutoff_time = datetime.utcnow() - timedelta(hours=max_age_hours)
        old_job_ids = [
            job_id for job_id, job in self.jobs.items()
            if job.status in [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED]
            and job.completed_at and job.completed_at < cutoff_time
        ]

        for job_id in old_job_ids:
            del self.jobs[job_id]

        if old_job_ids:
            logger.info(f"Cleaned up {len(old_job_ids)} old jobs")

# Global background job processor instance
_background_processor: Optional[BackgroundJobProcessor] = None

def get_background_processor() -> BackgroundJobProcessor:
    """Get the global background processor instance."""
    global _background_processor
    if _background_processor is None:
        _background_processor = BackgroundJobProcessor()
    return _background_processor

# Assignment alerts are retried with a per-item backoff and abandoned after a
# capped number of attempts. Without this, a rejected mail credential made the
# 30-second scanner retry the same alert on every pass, indefinitely.
ALERT_MAX_ATTEMPTS = 8
ALERT_BASE_BACKOFF = timedelta(minutes=1)
ALERT_MAX_BACKOFF = timedelta(hours=6)


def _as_aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _alert_fields(prefix: str) -> tuple[str, str, str]:
    return f"{prefix}_alert_for", f"{prefix}_alert_failures", f"{prefix}_alert_retry_at"


def _alert_on_hold(doc: Dict[str, Any], prefix: str, target: str, now: datetime) -> bool:
    """True while an earlier failed alert to the same target is waiting or exhausted."""
    for_key, failures_key, retry_key = _alert_fields(prefix)
    if doc.get(for_key) != target:
        return False  # never tried, or the target changed: a fresh alert
    if int(doc.get(failures_key) or 0) >= ALERT_MAX_ATTEMPTS:
        return True
    retry_at = doc.get(retry_key)
    return retry_at is not None and _as_aware(retry_at) > now


async def _deliver_alert(
    collection: Any,
    doc: Dict[str, Any],
    *,
    prefix: str,
    target: str,
    message: Any,
    send: Callable[[Any], Any],
    on_success: Dict[str, Any],
    now: datetime,
) -> None:
    """Send one alert; on failure record the attempt and when to try again."""
    for_key, failures_key, retry_key = _alert_fields(prefix)
    if await send(message):
        await collection.update_one(
            {"_id": doc["_id"]},
            {"$set": on_success, "$unset": {for_key: "", failures_key: "", retry_key: ""}},
        )
        return
    previous = int(doc.get(failures_key) or 0) if doc.get(for_key) == target else 0
    failures = previous + 1
    wait = min(ALERT_BASE_BACKOFF * (2 ** (failures - 1)), ALERT_MAX_BACKOFF)
    await collection.update_one(
        {"_id": doc["_id"]},
        {"$set": {for_key: target, failures_key: failures, retry_key: now + wait}},
    )
    if failures >= ALERT_MAX_ATTEMPTS:
        logger.error(
            "Assignment alert abandoned after %s failed sends: kind=%s record=%s",
            failures,
            prefix,
            doc.get("_id"),
        )


async def scan_and_alert_assignments(db):
    """
    Scans the database collections:
    1. letters: Trigger email alerts for new/reassigned drafters.
    2. letter_draft_assignments: Trigger email alerts for reviewers and overdue assignments.

    Each query reads only records that still need an alert. A failed send is
    retried after a doubling backoff and abandoned after ALERT_MAX_ATTEMPTS.
    """
    from ..services.email_service import EmailService
    from email.message import EmailMessage
    from bson import ObjectId

    email_service = EmailService(db)
    if not email_service._smtp_enabled:
        return

    now = datetime.now(timezone.utc)

    # Phase 1: Scan for new/reassigned drafters in 'letters' collection
    try:
        cursor = db.letters.find(
            {
                "assigned_to": {"$nin": [None, ""]},
                "$expr": {"$ne": ["$assigned_to", "$last_notified_drafter"]},
            }
        )
        letters = await cursor.to_list(length=None)
        for letter in letters:
            assigned_to = letter.get("assigned_to")
            if not assigned_to:
                continue
            last_notified = letter.get("last_notified_drafter")
            if assigned_to != last_notified and not _alert_on_hold(letter, "drafter", str(assigned_to), now):
                user = await db.users.find_one({"_id": ObjectId(assigned_to) if ObjectId.is_valid(assigned_to) else assigned_to})
                if user and user.get("email"):
                    msg = EmailMessage()
                    msg["Subject"] = f"Assignment Alert: You have been assigned to draft letter: {letter.get('title') or letter.get('subject')}"
                    msg["From"] = email_service.from_email
                    msg["To"] = user.get("email")

                    body = (
                        f"Hello {user.get('first_name') or user.get('username') or 'there'},\n\n"
                        f"You have been assigned to draft a contractual reply letter.\n\n"
                        f"Letter ID: {letter.get('_id')}\n"
                        f"Subject: {letter.get('subject')}\n"
                        f"Recipient: {letter.get('recipient')}\n\n"
                        f"Please log in to ContraClaim DMS to begin drafting.\n\n"
                        f"Best regards,\nContraClaim DMS"
                    )
                    msg.set_content(body)
                    await _deliver_alert(
                        db.letters,
                        letter,
                        prefix="drafter",
                        target=str(assigned_to),
                        message=msg,
                        send=email_service._send,
                        on_success={"last_notified_drafter": assigned_to},
                        now=now,
                    )
    except Exception as e:
        logger.error(f"Error in scan_and_alert_assignments Phase 1 (drafters): {e}")

    # Phase 2: Scan for reviewer assignments in 'letter_draft_assignments' collection
    try:
        cursor = db.letter_draft_assignments.find(
            {
                "status": "assigned",
                "$or": [
                    {"notified": {"$ne": True}},
                    {"due_at": {"$ne": None}, "overdue_notified": {"$ne": True}},
                ],
            }
        )
        assignments = await cursor.to_list(length=None)
        for assignment in assignments:
            reviewer_id = assignment.get("reviewer_user_id")
            target = str(reviewer_id)

            # Scenario 2a: Send reviewer assignment alert
            if not assignment.get("notified") and not _alert_on_hold(assignment, "reviewer", target, now):
                user = await db.users.find_one({"_id": ObjectId(reviewer_id) if ObjectId.is_valid(reviewer_id) else reviewer_id})
                if user and user.get("email"):
                    msg = EmailMessage()
                    msg["Subject"] = f"Review Assignment: You have been assigned to review draft run"
                    msg["From"] = email_service.from_email
                    msg["To"] = user.get("email")

                    note_str = f"Note from assigner: {assignment.get('note')}\n\n" if assignment.get("note") else ""
                    due_str = f"Due Date: {assignment.get('due_at').strftime('%Y-%m-%d %H:%M')}\n\n" if assignment.get("due_at") else ""

                    body = (
                        f"Hello {user.get('first_name') or user.get('username') or 'there'},\n\n"
                        f"You have been assigned to review a generated draft run.\n\n"
                        f"Letter ID: {assignment.get('letter_id')}\n"
                        f"Run ID: {assignment.get('run_id')}\n"
                        f"{due_str}"
                        f"{note_str}"
                        f"Please log in to ContraClaim DMS to conduct the governance review.\n\n"
                        f"Best regards,\nContraClaim DMS"
                    )
                    msg.set_content(body)
                    await _deliver_alert(
                        db.letter_draft_assignments,
                        assignment,
                        prefix="reviewer",
                        target=target,
                        message=msg,
                        send=email_service._send,
                        on_success={"notified": True, "updated_at": now},
                        now=now,
                    )

            # Scenario 2b: Overdue assignments alert
            due_at = assignment.get("due_at")
            if due_at and not assignment.get("overdue_notified"):
                due_at = _as_aware(due_at)
                if now > due_at and not _alert_on_hold(assignment, "overdue", target, now):
                    user = await db.users.find_one({"_id": ObjectId(reviewer_id) if ObjectId.is_valid(reviewer_id) else reviewer_id})
                    if user and user.get("email"):
                        msg = EmailMessage()
                        msg["Subject"] = f"URGENT: Review Assignment OVERDUE"
                        msg["From"] = email_service.from_email
                        msg["To"] = user.get("email")

                        body = (
                            f"Hello {user.get('first_name') or user.get('username') or 'there'},\n\n"
                            f"Your review assignment is OVERDUE.\n\n"
                            f"Letter ID: {assignment.get('letter_id')}\n"
                            f"Run ID: {assignment.get('run_id')}\n"
                            f"Deadline: {due_at.strftime('%Y-%m-%d %H:%M')}\n\n"
                            f"Please complete this review immediately.\n\n"
                            f"Best regards,\nContraClaim DMS"
                        )
                        msg.set_content(body)
                        await _deliver_alert(
                            db.letter_draft_assignments,
                            assignment,
                            prefix="overdue",
                            target=target,
                            message=msg,
                            send=email_service._send,
                            on_success={"overdue_notified": True, "updated_at": now},
                            now=now,
                        )
    except Exception as e:
        logger.error(f"Error in scan_and_alert_assignments Phase 2 (reviewers): {e}")


async def start_background_services():
    """Start background services."""
    try:
        logger.info("Starting background services...")

        # Start the background job processor
        processor = get_background_processor()
        await processor.start()

        # Schedule periodic cleanup
        async def periodic_cleanup():
            while processor.running:
                try:
                    await asyncio.sleep(3600)  # Run every hour
                    processor.cleanup_old_jobs()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Error in periodic cleanup: {e}")

        # Schedule periodic assignment alerts
        async def periodic_assignment_alerts():
            from ..core.database import get_database
            while processor.running:
                try:
                    await asyncio.sleep(30)  # Run every 30 seconds
                    db = await get_database()
                    if db is not None:
                        await scan_and_alert_assignments(db)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Error in periodic assignment alerts: {e}")

        # Schedule periodic subscription lifecycle management
        async def periodic_subscription_lifecycle():
            from .subscription_lifecycle_service import SubscriptionLifecycleService
            from ..core.database import get_database
            while processor.running:
                try:
                    await asyncio.sleep(60)  # Run every 60 seconds
                    db = await get_database()
                    if db is not None:
                        lifecycle_service = SubscriptionLifecycleService(db)
                        # Process trial expirations
                        expired = await lifecycle_service.process_trial_expirations()
                        if expired:
                            logger.info(f"Subscription Lifecycle Job: Expired {len(expired)} trial subscriptions.")

                        # Execute auto-renewals
                        renewed = await lifecycle_service.execute_renewals()
                        if renewed:
                            logger.info(f"Subscription Lifecycle Job: Renewed {len(renewed)} subscriptions.")

                        # Reset monthly usage counters
                        archived = await lifecycle_service.reset_monthly_usage_counters()
                        if archived:
                            logger.info(f"Subscription Lifecycle Job: Archived {archived} monthly usage counters.")
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Error in periodic subscription lifecycle: {e}")

        # Start cleanup task
        asyncio.create_task(periodic_cleanup())
        # Start assignment alerts task
        asyncio.create_task(periodic_assignment_alerts())
        # Start subscription lifecycle task
        asyncio.create_task(periodic_subscription_lifecycle())
        # The durable document processing loop is NOT started here: it lives
        # behind START_DOCUMENT_EXTRACTION_WORKERS so heavy OCR can run in a
        # dedicated worker container. See start_document_extraction_workers.

        logger.info("Background services started successfully")

    except Exception as e:
        logger.error(f"Failed to start background services: {e}")
        raise

async def stop_background_services():
    """Stop background services."""
    try:
        logger.info("Stopping background services...")

        # Stop the background job processor
        processor = get_background_processor()
        await processor.stop()

        logger.info("Background services stopped successfully")

    except Exception as e:
        logger.error(f"Failed to stop background services: {e}")
        raise


# --- Document extraction workers -------------------------------------------
#
# Kept separate from start/stop_background_services so the durable document
# extraction loop can run in a dedicated worker container while the web tier
# keeps cleanup, assignment alerts, and subscription lifecycle running.
#
# The loop owns its own stop event rather than reading the background job
# processor's `running` flag: on the dedicated worker START_BACKGROUND_SERVICES
# is false, so that processor is never started and a `while processor.running`
# condition would exit immediately - a loop that looks started and silently
# processes nothing.

_document_extraction_task: Optional[asyncio.Task] = None
_document_extraction_stop: Optional[asyncio.Event] = None


async def periodic_document_processing_jobs(stop_event: asyncio.Event) -> None:
    """Poll durable Mongo-backed document processing jobs until stopped."""
    from .document_service import DocumentService

    from ..core.config import settings

    service = DocumentService()
    # An empty restriction claims every version - the single-worker default.
    # A canary sets this so a second worker cannot drain other tenants' jobs.
    pipeline_versions = settings.worker_pipeline_versions() or None
    if pipeline_versions:
        logger.info(
            "Document extraction worker restricted to pipeline versions: %s",
            sorted(pipeline_versions),
        )

    while not stop_event.is_set():
        try:
            processed = await service.process_next_processing_jobs(
                limit=3, pipeline_versions=pipeline_versions
            )
            await asyncio.sleep(1 if processed else 3)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in durable document processing loop: {e}")
            await asyncio.sleep(5)


async def start_document_extraction_workers() -> None:
    """Start the durable document extraction loop."""
    global _document_extraction_task, _document_extraction_stop

    if _document_extraction_task is not None and not _document_extraction_task.done():
        logger.info("Document extraction workers already running")
        return

    logger.info("Starting document extraction workers...")
    _document_extraction_stop = asyncio.Event()
    _document_extraction_task = asyncio.create_task(
        periodic_document_processing_jobs(_document_extraction_stop)
    )
    logger.info("Document extraction workers started")


async def stop_document_extraction_workers() -> None:
    """Stop the durable document extraction loop."""
    global _document_extraction_task, _document_extraction_stop

    task = _document_extraction_task
    stop_event = _document_extraction_stop
    _document_extraction_task = None
    _document_extraction_stop = None

    if stop_event is not None:
        stop_event.set()
    if task is None or task.done():
        return

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    logger.info("Document extraction workers stopped")


# Additional utility functions for job management

async def submit_background_job(
    name: str,
    func: Callable,
    *args,
    priority: int = 0,
    max_retries: int = 3,
    **kwargs
) -> str:
    """Submit a job to the background processor."""
    processor = get_background_processor()
    return await processor.submit_job(name, func, *args, priority=priority, max_retries=max_retries, **kwargs)

def get_job_status(job_id: str) -> Optional[JobStatus]:
    """Get the status of a job."""
    processor = get_background_processor()
    return processor.get_job_status(job_id)

def get_job_details(job_id: str) -> Optional[Job]:
    """Get detailed information about a job."""
    processor = get_background_processor()
    return processor.get_job(job_id)

def cancel_background_job(job_id: str) -> bool:
    """Cancel a pending job."""
    processor = get_background_processor()
    return processor.cancel_job(job_id)

def get_background_stats() -> Dict[str, Any]:
    """Get statistics about the background processor."""
    processor = get_background_processor()
    return processor.get_stats()

# Example background job functions

async def example_async_job(message: str, delay: int = 1):
    """Example asynchronous background job."""
    logger.info(f"Starting async job with message: {message}")
    await asyncio.sleep(delay)
    logger.info(f"Completed async job with message: {message}")
    return f"Processed: {message}"

def example_sync_job(message: str, multiplier: int = 2):
    """Example synchronous background job."""
    logger.info(f"Starting sync job with message: {message}")
    result = message * multiplier
    logger.info(f"Completed sync job with result: {result}")
    return result

# Health check functions

def is_background_services_healthy() -> bool:
    """Check if background services are running properly."""
    try:
        processor = get_background_processor()
        return processor.running and len(processor.workers) > 0
    except Exception:
        return False

def get_background_services_info() -> Dict[str, Any]:
    """Get information about background services."""
    try:
        processor = get_background_processor()
        stats = processor.get_stats()

        return {
            "status": "running" if processor.running else "stopped",
            "workers_count": len(processor.workers),
            "max_workers": processor.max_workers,
            "stats": stats,
            "healthy": is_background_services_healthy()
        }
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
            "healthy": False
        }
