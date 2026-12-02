"""Durable retry for notification emails (finding F1, 2026-12-02).

Every notification email already has a row in ``notification_delivery_logs``
(one per notification, recipient and channel), written before the send. Before
this module a failed send marked that row ``failed`` and nothing tried again,
so a burst that tripped the SMTP circuit lost the remaining reminders.

Now the row carries the retry state:

* ``status``: ``pending`` (first attempt in flight), ``deferred`` (waiting for
  ``next_retry_at``), then ``sent``, ``failed``, ``skipped`` or ``expired``.
* ``attempt_count``: SMTP attempts actually made. A circuit-open or
  configuration-unavailable deferral made no connection and is not counted.
* ``charged_attempts``: attempts charged to the retry allowance (transient and
  permanent failures). An authentication failure is a property of the
  credential, not of the message, so it is counted as an attempt but not
  charged; the circuit breaker and the retry window bound it instead.
* ``lease_token`` / ``lease_until``: the recovery pass claims a row with a
  compare-and-set before sending and writes its outcome only while it still
  holds the lease, so two workers never send the same row twice, and a worker
  that died mid-send releases the row when the lease expires.
* ``attempts``: the last 20 outcomes (time, result, path), the audit trail.

The recovery pass (``recover_notification_emails``) runs in the existing
30-second background loop of every process. It also picks up a ``pending``
row whose first attempt never finished (the process restarted mid-send).

A row older than the retry window is expired rather than sent late. Delivery is
at least once: if a process dies after the server accepted a message and before
the row was written, the message is sent again after the lease expires. Once
the server has accepted a message, a failure while closing the connection does
not turn it into a failure (see ``smtp_session_pool``).

This is the minimum durable retry for notification emails. The general outbox
design is tracked in issues #126-#128.
"""

from __future__ import annotations

import logging
import os
import random
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional

from bson import ObjectId
from pymongo import ReturnDocument

from .smtp_settings_service import DeliveryResult

logger = logging.getLogger(__name__)

PENDING = "pending"
DEFERRED = "deferred"
SENT = "sent"
FAILED = "failed"
SKIPPED = "skipped"
EXPIRED = "expired"

LEASE_DURATION = timedelta(minutes=5)
# A first attempt runs inline and is bounded by the SMTP timeout (30 s per
# step); a pending row this old belongs to a process that stopped mid-send.
STALE_PENDING_AFTER = timedelta(minutes=10)
DEFER_DELAY = timedelta(minutes=5)
BASE_BACKOFF = timedelta(minutes=2)
MAX_BACKOFF = timedelta(hours=1)
JITTER_FRACTION = 0.2
HISTORY_LIMIT = 20


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.getenv(name) or default))
    except ValueError:
        return default


def max_charged_attempts() -> int:
    return _env_int("NOTIFICATION_EMAIL_MAX_ATTEMPTS", 5, 1)


def retry_window() -> timedelta:
    return timedelta(hours=_env_int("NOTIFICATION_EMAIL_RETRY_WINDOW_HOURS", 12, 1))


def batch_size() -> int:
    return _env_int("NOTIFICATION_EMAIL_RECOVERY_BATCH", 50, 1)


def _jittered(delay: timedelta, rng: Callable[[], float] = random.random) -> timedelta:
    factor = 1.0 + JITTER_FRACTION * (2.0 * rng() - 1.0)
    return timedelta(seconds=max(1.0, delay.total_seconds() * factor))


def backoff_for(charged: int, rng: Callable[[], float] = random.random) -> timedelta:
    base = min(BASE_BACKOFF * (2 ** max(0, charged - 1)), MAX_BACKOFF)
    return _jittered(base, rng)


def outcome_update(
    result: DeliveryResult,
    *,
    charged_before: int,
    created_at: Optional[datetime],
    now: datetime,
    path: str,
    rng: Callable[[], float] = random.random,
) -> Dict[str, Any]:
    """The update that records ``result`` on a delivery log row."""
    charged = charged_before + (1 if result.consumes_attempt else 0)
    fields: Dict[str, Any] = {
        "last_attempt_at": now,
        "updated_at": now,
        "charged_attempts": charged,
        "last_result": result.value,
    }
    if result is DeliveryResult.SENT:
        fields.update(status=SENT, next_retry_at=None, error_code=None, error_message=None)
    elif result is DeliveryResult.PERMANENT_FAILURE:
        fields.update(
            status=FAILED, next_retry_at=None, error_code=result.value, error_message="The server refused the message"
        )
    elif result.consumes_attempt and charged >= max_charged_attempts():
        fields.update(
            status=FAILED,
            next_retry_at=None,
            error_code=result.value,
            error_message=f"Gave up after {charged} failed attempts",
        )
    else:
        delay = backoff_for(charged, rng) if result.consumes_attempt else _jittered(DEFER_DELAY, rng)
        retry_at = now + delay
        deadline = (created_at or now) + retry_window()
        if retry_at > deadline:
            fields.update(
                status=EXPIRED,
                next_retry_at=None,
                error_code=result.value,
                error_message="Retry window ended before the email could be sent",
            )
        else:
            fields.update(
                status=DEFERRED, next_retry_at=retry_at, error_code=result.value, error_message="Deferred; will retry"
            )
    update: Dict[str, Any] = {
        "$set": fields,
        "$push": {"attempts": {"$each": [{"at": now, "result": result.value, "path": path}], "$slice": -HISTORY_LIMIT}},
    }
    if result.attempted:
        update["$inc"] = {"attempt_count": 1}
    return update


def _coerce_id(value: Any) -> Any:
    if isinstance(value, str) and ObjectId.is_valid(value):
        return ObjectId(value)
    return value


class NotificationEmailRecovery:
    def __init__(
        self,
        db: Any,
        email_service: Any,
        *,
        clock: Callable[[], datetime] = datetime.utcnow,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.db = db
        self.email_service = email_service
        self.clock = clock
        self.rng = rng
        self.counts: Dict[str, int] = {}

    def _count(self, name: str) -> None:
        self.counts[name] = self.counts.get(name, 0) + 1

    def _due_filter(self, now: datetime) -> Dict[str, Any]:
        return {
            "channel": "email",
            "$and": [
                {
                    "$or": [
                        {"status": DEFERRED, "next_retry_at": {"$lte": now}},
                        # Only rows inside the retry window: older pending rows predate
                        # this mechanism and are left as they are, not replayed.
                        {
                            "status": PENDING,
                            "updated_at": {"$lte": now - STALE_PENDING_AFTER},
                            "created_at": {"$gte": now - retry_window()},
                        },
                    ]
                },
                {"$or": [{"lease_until": None}, {"lease_until": {"$lte": now}}]},
            ],
        }

    async def run_once(self) -> Dict[str, int]:
        logs = self.db.notification_delivery_logs
        for _ in range(batch_size()):
            now = self.clock()
            token = uuid.uuid4().hex
            row = await logs.find_one_and_update(
                self._due_filter(now),
                {"$set": {"lease_token": token, "lease_until": now + LEASE_DURATION}},
                sort=[("next_retry_at", 1), ("created_at", 1)],
                return_document=ReturnDocument.AFTER,
            )
            if row is None:
                break
            self._count("claimed")
            try:
                await self._process(row, token)
            except Exception as exc:  # noqa: BLE001
                # Leave the lease to expire: the row is retried, not lost.
                logger.warning("Notification email recovery failed for %s: %s", row.get("_id"), type(exc).__name__)
                self._count("error")
        if self.counts:
            logger.info("Notification email recovery pass: %s", self.counts)
        return self.counts

    async def _finish(self, row: Dict[str, Any], token: str, update: Dict[str, Any], outcome: str) -> None:
        update.setdefault("$unset", {}).update({"lease_token": "", "lease_until": ""})
        result = await self.db.notification_delivery_logs.update_one({"_id": row["_id"], "lease_token": token}, update)
        if getattr(result, "matched_count", 0):
            self._count(outcome)
        else:
            logger.warning("Notification email lease lost for %s (outcome %s not recorded)", row["_id"], outcome)
            self._count("lease_lost")

    async def _terminal(self, row: Dict[str, Any], token: str, status: str, code: str, message: str) -> None:
        now = self.clock()
        await self._finish(
            row,
            token,
            {
                "$set": {
                    "status": status,
                    "next_retry_at": None,
                    "error_code": code,
                    "error_message": message,
                    "updated_at": now,
                },
                "$push": {
                    "attempts": {"$each": [{"at": now, "result": code, "path": "recovery"}], "$slice": -HISTORY_LIMIT}
                },
            },
            status,
        )

    async def _process(self, row: Dict[str, Any], token: str) -> None:
        now = self.clock()
        created_at = row.get("created_at") or now
        if now - created_at > retry_window():
            await self._terminal(row, token, EXPIRED, "expired", "Retry window ended before the email could be sent")
            return
        notification_doc = None
        if row.get("notification_id"):
            notification_doc = await self.db.notifications.find_one({"_id": _coerce_id(row["notification_id"])})
        if notification_doc is None:
            await self._terminal(row, token, SKIPPED, "notification_missing", "The notification no longer exists")
            return

        prepared = await self.email_service.prepare_notification_email(str(row["user_id"]), notification_doc)
        if prepared.skip_code:
            await self._terminal(row, token, SKIPPED, prepared.skip_code, prepared.skip_message or "")
            return

        result = await self.email_service._deliver(prepared.message)
        update = outcome_update(
            result,
            charged_before=int(row.get("charged_attempts") or 0),
            created_at=created_at,
            now=self.clock(),
            path="recovery",
            rng=self.rng,
        )
        await self._finish(row, token, update, update["$set"]["status"])


async def recover_notification_emails(db: Any, email_service: Any = None) -> Dict[str, int]:
    if email_service is None:
        from ..dependencies import get_email_service

        email_service = await get_email_service()
    return await NotificationEmailRecovery(db, email_service).run_once()
