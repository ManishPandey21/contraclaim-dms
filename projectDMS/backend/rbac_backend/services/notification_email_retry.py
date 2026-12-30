"""Durable retry for notification emails (finding F1, 2026-12-02).

Every notification email already has a row in ``notification_delivery_logs``
(one per notification, recipient and channel), written before the send. Before
this module a failed send marked that row ``failed`` and nothing tried again,
so a burst that tripped the SMTP circuit lost the remaining reminders.

Now the row carries the retry state:

* ``retry_schema``: rows written by this mechanism carry ``RETRY_SCHEMA``.
  Recovery only ever touches rows that carry it, so rows written before the
  hotfix (pending, failed or otherwise) are never replayed, whatever their
  age. Historical failures, including the 2026-12-02 08:16 UTC batch, stay as
  they are unless an operator decides otherwise.
* ``status``: ``pending`` (first attempt in flight), ``deferred`` (waiting for
  ``next_retry_at``), then ``sent``, ``failed``, ``skipped`` or ``expired``.
* ``attempt_count``: SMTP attempts actually made. A circuit-open or
  configuration-unavailable deferral made no connection and is not counted.
* ``charged_attempts``: attempts charged to the retry allowance (transient,
  permanent and uncertain failures). An authentication failure is a property
  of the credential, not of the message, so it is counted as an attempt but
  not charged; the circuit breaker and the retry window bound it instead.
* ``uncertain_count``: sends whose outcome could not be confirmed (below).
* ``lease_token`` / ``lease_until``: whoever sends a row holds its lease. The
  inline first attempt takes it when the row is created; the recovery pass
  claims an expired one with a compare-and-set. Immediately before
  transmission the holder renews the lease with a compare-and-set on its
  token (``renew_lease``); if the token changed, someone else owns the row and
  the holder does not send (``DeliveryResult.LEASE_LOST``). Outcomes are
  written only while the token still matches, so a stale worker can neither
  send nor overwrite newer state. A renewed lease outlives one transmission
  (each SMTP step is bounded by a 30 s timeout).
* ``in_flight_at``: set by that renewal, cleared with the outcome. A row
  claimed with it still set belonged to a worker that died between starting
  a transmission and recording its outcome: the message may have gone.
* ``attempts``: the last 20 outcomes (time, result, path), the audit trail.

Uncertain delivery (review A1). When the connection is lost after the message
body may have reached the server, or a worker died mid-transmission, nobody
knows whether the email was delivered. Policy: such a row is resent at most
``NOTIFICATION_EMAIL_MAX_UNCERTAIN_RESENDS`` times (default 1), so the
recipient receives at most that many duplicates; past the limit it is marked
``failed`` with ``delivery_uncertain`` instead of being sent again. Setting the
limit to 0 trades the duplicate for a possible loss. Delivery is therefore at
least once within the limits, never exactly once.

Before every retry the row is revalidated (review A4,
``retry_block_reason``): the notification and the recipient still exist, the
recipient is still a recipient, still active, and still entitled to the
organisation and project the notification was raised for (re-resolved with
``resolve_stored_principal`` and checked with ``authorize_scope``, the rule
queued work uses, so a revoked project assignment is honoured), their
preferences still allow email for the event, the notification has not
expired, and for scheduled reminders the underlying record still warrants
that reminder today (same rule the scanner applies). Any failure skips the
email with a specific code; the in-app notification is not touched.

The recovery pass (``recover_notification_emails``) runs in the existing
30-second background loop of every process. Rows older than the retry window
are expired rather than sent late. It never creates notifications.

This is the minimum durable retry for notification emails. The general outbox
design is tracked in issues #126-#128.
"""

from __future__ import annotations

import logging
import os
import random
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from bson import ObjectId
from pymongo import ReturnDocument

from .smtp_settings_service import DeliveryResult

logger = logging.getLogger(__name__)

RETRY_SCHEMA = 1

PENDING = "pending"
DEFERRED = "deferred"
SENT = "sent"
FAILED = "failed"
SKIPPED = "skipped"
EXPIRED = "expired"

LEASE_DURATION = timedelta(minutes=5)
DEFER_DELAY = timedelta(minutes=5)
BASE_BACKOFF = timedelta(minutes=2)
MAX_BACKOFF = timedelta(hours=1)
JITTER_FRACTION = 0.2
HISTORY_LIMIT = 20
UNCERTAIN = DeliveryResult.UNCERTAIN.value


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.getenv(name) or default))
    except ValueError:
        return default


def max_charged_attempts() -> int:
    return _env_int("NOTIFICATION_EMAIL_MAX_ATTEMPTS", 5, 1)


def max_uncertain_resends() -> int:
    return _env_int("NOTIFICATION_EMAIL_MAX_UNCERTAIN_RESENDS", 1, 0)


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


def new_lease(now: datetime) -> Dict[str, Any]:
    """Fields for a freshly created row: eligible for recovery, leased to its creator."""
    return {
        "retry_schema": RETRY_SCHEMA,
        "lease_token": uuid.uuid4().hex,
        "lease_until": now + LEASE_DURATION,
    }


async def renew_lease(logs: Any, log_id: Any, token: str, now: datetime) -> bool:
    """Compare-and-set run immediately before transmission. False: do not send."""
    result = await logs.update_one(
        {"_id": log_id, "lease_token": token},
        {"$set": {"lease_until": now + LEASE_DURATION, "in_flight_at": now}},
    )
    return bool(getattr(result, "matched_count", 0))


def outcome_update(
    result: DeliveryResult,
    *,
    charged_before: int,
    created_at: Optional[datetime],
    now: datetime,
    path: str,
    uncertain_before: int = 0,
    rng: Callable[[], float] = random.random,
) -> Dict[str, Any]:
    """The update that records ``result`` on a delivery log row (never LEASE_LOST)."""
    charged = charged_before + (1 if result.consumes_attempt else 0)
    uncertain = uncertain_before + (1 if result is DeliveryResult.UNCERTAIN else 0)
    fields: Dict[str, Any] = {
        "last_attempt_at": now,
        "updated_at": now,
        "charged_attempts": charged,
        "uncertain_count": uncertain,
        "last_result": result.value,
    }
    if result is DeliveryResult.SENT:
        fields.update(
            status=SENT, next_retry_at=None, error_code=None, error_message=None
        )
    elif result is DeliveryResult.PERMANENT_FAILURE:
        fields.update(
            status=FAILED,
            next_retry_at=None,
            error_code=result.value,
            error_message="The server refused the message",
        )
    elif result is DeliveryResult.UNCERTAIN and uncertain > max_uncertain_resends():
        fields.update(
            status=FAILED,
            next_retry_at=None,
            error_code=UNCERTAIN,
            error_message="Delivery could not be confirmed; not sent again to avoid a duplicate",
        )
    elif result.consumes_attempt and charged >= max_charged_attempts():
        fields.update(
            status=FAILED,
            next_retry_at=None,
            error_code=result.value,
            error_message=f"Gave up after {charged} failed attempts",
        )
    else:
        delay = (
            backoff_for(charged, rng)
            if result.consumes_attempt
            else _jittered(DEFER_DELAY, rng)
        )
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
            message = "Deferred; will retry"
            if result is DeliveryResult.UNCERTAIN:
                message = "Delivery could not be confirmed; will resend once (possible duplicate)"
            fields.update(
                status=DEFERRED,
                next_retry_at=retry_at,
                error_code=result.value,
                error_message=message,
            )
    update: Dict[str, Any] = {
        "$set": fields,
        "$unset": {"in_flight_at": ""},
        "$push": {
            "attempts": {
                "$each": [{"at": now, "result": result.value, "path": path}],
                "$slice": -HISTORY_LIMIT,
            }
        },
    }
    if result.attempted:
        update["$inc"] = {"attempt_count": 1}
    return update


def _id_variants(value: Any) -> List[Any]:
    variants: List[Any] = [value]
    text = str(value)
    if text != value:
        variants.append(text)
    if ObjectId.is_valid(text) and not isinstance(value, ObjectId):
        variants.append(ObjectId(text))
    return variants


def _coerce_id(value: Any) -> Any:
    if isinstance(value, str) and ObjectId.is_valid(value):
        return ObjectId(value)
    return value


# Scheduled reminders: the collection that holds the record, and whether the
# record still warrants the reminder, given the parts of its dedupe key
# (``prefix:id:tag:last``). A reminder is obsolete when it does not: the date
# was achieved, extended, released, closed, etc.
#
# Key dates: ``last`` is the key date the reminder was written for, and a stage
# fires on one day only, so the check is on the record, not on today's date.
# Rows written by the retired daily ``overdue`` rule are obsolete.
def _key_date_warranted(record: Dict[str, Any], parts: List[str], now: datetime) -> bool:
    from .key_date_service import reminder_still_warranted

    return reminder_still_warranted(record, parts[-2], parts[-1])


# Bank guarantees and insurance: ``last`` is the scan day and the tag must
# still be one the scanner's own rule produces today.
def _bank_guarantee_warranted(record: Dict[str, Any], parts: List[str], now: datetime) -> bool:
    from .bank_guarantee_service import due_alert_types

    return parts[-2] in due_alert_types(record, now)


def _insurance_warranted(record: Dict[str, Any], parts: List[str], now: datetime) -> bool:
    from .insurance_service import due_alert_types

    return parts[-2] in due_alert_types(record, now)


_REMINDERS: Dict[
    str, Tuple[str, Callable[[Dict[str, Any], List[str], datetime], bool]]
] = {
    "key_date_milestones": ("key_date_milestones", _key_date_warranted),
    "bank_guarantees": ("bank_guarantees", _bank_guarantee_warranted),
    "insurance": ("insurance_policies", _insurance_warranted),
}


def _claim_closed(record: Dict[str, Any]) -> bool:
    from .sla_service import TERMINAL_STATUSES

    return record.get("status") in TERMINAL_STATUSES


async def retry_block_reason(
    db: Any, user_id: str, notification_doc: Dict[str, Any], now: datetime
) -> Optional[Tuple[str, str]]:
    """Why this notification email must not be retried now, or None to send it."""
    from fastapi import HTTPException

    from ..core.security import (
        StoredPrincipalUnavailableError,
        authorize_scope,
        resolve_stored_principal,
    )
    from ..models.notification import NotificationType
    from ..utils.notification_service import NotificationService

    if user_id not in {str(r) for r in notification_doc.get("recipients") or []}:
        return (
            "recipient_removed",
            "The user is no longer a recipient of this notification",
        )
    expires_at = notification_doc.get("expires_at")
    if isinstance(expires_at, datetime) and expires_at.replace(tzinfo=None) <= now:
        return "notification_expired", "The notification has expired"

    user = await db.users.find_one(
        {"_id": {"$in": _id_variants(user_id)}}, {"disabled": 1, "is_active": 1}
    )
    if not user or user.get("disabled") is True or user.get("is_active") is False:
        return "recipient_inactive", "The recipient account is missing or inactive"

    organization_id = notification_doc.get("organization_id")
    project_id = notification_doc.get("project_id")
    # The recipient's entitlement as it stands now, through the same principal
    # resolution and scope rule a request or queued job uses (docs/AUTHZ.md).
    try:
        principal = await resolve_stored_principal(db, user_id)
        authorize_scope(
            principal,
            organization_id=str(organization_id) if organization_id else None,
            project_id=str(project_id) if project_id else None,
        )
    except StoredPrincipalUnavailableError:
        return "recipient_inactive", "The recipient account is missing or inactive"
    except HTTPException:
        return (
            "recipient_out_of_scope",
            "The recipient no longer has access to the organisation or project",
        )

    resource_type = str(notification_doc.get("resource_type") or "")
    resource_id = notification_doc.get("resource_id")
    if resource_type in _REMINDERS:
        collection, warranted = _REMINDERS[resource_type]
        record = await db[collection].find_one(
            {"_id": {"$in": _id_variants(resource_id)}}
        )
        if record is None:
            return (
                "resource_missing",
                "The record this reminder is about no longer exists",
            )
        parts = str(notification_doc.get("dedupe_key") or "").split(":")
        if len(parts) >= 4 and not warranted(record, parts, now):
            return "reminder_obsolete", "The record no longer warrants this reminder"
    elif resource_type == "claims":
        record = await db.claims.find_one({"_id": {"$in": _id_variants(resource_id)}})
        if record is None:
            return (
                "resource_missing",
                "The record this reminder is about no longer exists",
            )
        if _claim_closed(record):
            return "reminder_obsolete", "The claim is closed"

    try:
        event_type = NotificationType(notification_doc.get("type"))
    except ValueError:
        return "notification_invalid", "Unknown notification type"
    kept, _ = await NotificationService(db)._apply_preferences(
        [user_id],
        event_type=event_type,
        organization_id=organization_id,
        project_id=project_id,
        requested_channels=["email"],
    )
    if user_id not in kept:
        return (
            "preference_disabled",
            "Email notifications are disabled for this user or event",
        )
    return None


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
            # Only rows written by this mechanism (see RETRY_SCHEMA).
            "retry_schema": RETRY_SCHEMA,
            "channel": "email",
            "$and": [
                {
                    "$or": [
                        {"status": DEFERRED, "next_retry_at": {"$lte": now}},
                        {"status": PENDING},
                    ]
                },
                # A pending row is leased to its inline sender; it is recovered
                # only once that lease has expired (the sender stopped).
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
                logger.warning(
                    "Notification email recovery failed for %s: %s",
                    row.get("_id"),
                    type(exc).__name__,
                )
                self._count("error")
        if self.counts:
            logger.info("Notification email recovery pass: %s", self.counts)
        return self.counts

    async def _finish(
        self, row: Dict[str, Any], token: str, update: Dict[str, Any], outcome: str
    ) -> None:
        update.setdefault("$unset", {}).update(
            {"lease_token": "", "lease_until": "", "in_flight_at": ""}
        )
        result = await self.db.notification_delivery_logs.update_one(
            {"_id": row["_id"], "lease_token": token}, update
        )
        if getattr(result, "matched_count", 0):
            self._count(outcome)
        else:
            logger.warning(
                "Notification email lease lost for %s (outcome %s not recorded)",
                row["_id"],
                outcome,
            )
            self._count("lease_lost")

    async def _terminal(
        self,
        row: Dict[str, Any],
        token: str,
        status: str,
        code: str,
        message: str,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        now = self.clock()
        entries = list(history or []) + [
            {"at": now, "result": code, "path": "recovery"}
        ]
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
                "$push": {"attempts": {"$each": entries, "$slice": -HISTORY_LIMIT}},
            },
            status,
        )

    async def _process(self, row: Dict[str, Any], token: str) -> None:
        now = self.clock()
        created_at = row.get("created_at") or now
        charged = int(row.get("charged_attempts") or 0)
        uncertain = int(row.get("uncertain_count") or 0)
        history: List[Dict[str, Any]] = []
        if row.get("in_flight_at") is not None:
            # The previous holder started a transmission and never recorded
            # its outcome: the email may have been delivered.
            charged += 1
            uncertain += 1
            history.append({"at": now, "result": UNCERTAIN, "path": "recovery-crash"})
            self._count("uncertain_crash")
            if uncertain > max_uncertain_resends():
                await self._terminal(
                    row,
                    token,
                    FAILED,
                    UNCERTAIN,
                    "Delivery could not be confirmed; not sent again to avoid a duplicate",
                    history,
                )
                return
        if now - created_at > retry_window():
            await self._terminal(
                row,
                token,
                EXPIRED,
                "expired",
                "Retry window ended before the email could be sent",
                history,
            )
            return
        notification_doc = None
        if row.get("notification_id"):
            notification_doc = await self.db.notifications.find_one(
                {"_id": _coerce_id(row["notification_id"])}
            )
        if notification_doc is None:
            await self._terminal(
                row,
                token,
                SKIPPED,
                "notification_missing",
                "The notification no longer exists",
                history,
            )
            return
        user_id = str(row["user_id"])
        blocked = await retry_block_reason(self.db, user_id, notification_doc, now)
        if blocked is not None:
            await self._terminal(row, token, SKIPPED, blocked[0], blocked[1], history)
            return

        prepared = await self.email_service.prepare_notification_email(
            user_id, notification_doc
        )
        if prepared.skip_code:
            await self._terminal(
                row,
                token,
                SKIPPED,
                prepared.skip_code,
                prepared.skip_message or "",
                history,
            )
            return

        logs = self.db.notification_delivery_logs

        async def guard() -> bool:
            return await renew_lease(logs, row["_id"], token, self.clock())

        result = await self.email_service._deliver(prepared.message, guard=guard)
        if result is DeliveryResult.LEASE_LOST:
            # Another worker owns the row now; it records the outcome.
            self._count("lease_lost")
            return
        update = outcome_update(
            result,
            charged_before=charged,
            uncertain_before=uncertain,
            created_at=created_at,
            now=self.clock(),
            path="recovery",
            rng=self.rng,
        )
        if history:
            update["$push"]["attempts"]["$each"] = (
                history + update["$push"]["attempts"]["$each"]
            )
            update.setdefault("$inc", {})
            update["$inc"]["attempt_count"] = update["$inc"].get("attempt_count", 0) + 1
        await self._finish(row, token, update, update["$set"]["status"])


async def recover_notification_emails(
    db: Any, email_service: Any = None
) -> Dict[str, int]:
    if email_service is None:
        from ..dependencies import get_email_service

        email_service = await get_email_service()
    return await NotificationEmailRecovery(db, email_service).run_once()
