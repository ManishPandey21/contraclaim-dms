"""Assignment alerts: drafter, reviewer and overdue emails, delivered at least once.

The background scanner (``background_jobs.periodic_assignment_alerts``) calls
``scan_and_alert_assignments`` every 30 seconds in each process that runs
background services. This module makes that safe to run in several processes at
once and safe across SMTP outages:

* **Selection in MongoDB.** Each query returns only records that still need an
  alert, whose retry time has come, that are not exhausted and not leased by
  another scanner, in bounded batches.
* **Lease.** A record is claimed with a compare-and-set (``find_one_and_update``)
  that writes a random lease token and an expiry. Only the holder of the token
  may record the outcome; every outcome write is conditional on the token, so a
  stale scanner (lease expired and re-claimed) cannot overwrite newer state. A
  process that crashes mid-delivery leaves a lease that expires after
  LEASE_DURATION, after which the record is claimable again.
* **Delivery result.** A circuit-open, configuration-unavailable or
  authentication failure defers the alert without charging an attempt; only
  transient and permanent failures are charged. Transient failures back off
  (1, 2, 4 ... minutes, capped) and the alert is marked ``exhausted`` after
  ALERT_MAX_ATTEMPTS. A permanent failure (recipient rejected, no recipient) is
  marked ``permanent_failure``.
* **Reassignment.** The alert is for one target (the assignee or reviewer). A
  success is recorded only if the record still names that target, so a
  reassignment during delivery still alerts the new target. Alert state for an
  earlier target is ignored: a new target starts afresh.
* **Backlog.** An alert that was never attempted and whose record is older than
  ALERT_MAX_PENDING_AGE is marked ``expired`` instead of being sent, so a
  restored mail credential does not flush a stale backlog. Exhausted, failed and
  expired alerts stay on the record, are counted on /metrics, and can be
  re-queued by an operator with ``scripts/assignment_alert_recovery.py``.

Delivery is at least once, not exactly once. If the SMTP server accepts a
message and the process dies before the outcome is written, the lease expires
and the alert is sent again. SMTP has no idempotency key that would let the
application detect this, so the duplicate window is bounded only by
LEASE_DURATION and is accepted.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Callable, Dict, List, Optional

from bson import ObjectId
from pymongo import ReturnDocument

from .observability import observability_registry
from .smtp_settings_service import DeliveryResult

logger = logging.getLogger(__name__)

ALERT_MAX_ATTEMPTS = 8
ALERT_BASE_BACKOFF = timedelta(minutes=1)
ALERT_MAX_BACKOFF = timedelta(hours=6)
ALERT_DEFER = timedelta(minutes=2)
ALERT_MAX_PENDING_AGE = timedelta(hours=72)
LEASE_DURATION = timedelta(minutes=5)
SCAN_BATCH_SIZE = 50
MAX_SENDS_PER_PASS = 20
# The drafter backlog count is a collection scan (see scan_and_alert_assignments),
# so it is measured every BACKLOG_EVERY_N_PASSES passes (5 minutes at 30 s).
BACKLOG_EVERY_N_PASSES = 10

PENDING = "pending"
EXHAUSTED = "exhausted"
PERMANENT_FAILURE = "permanent_failure"
EXPIRED = "expired"
TERMINAL_STATES = (EXHAUSTED, PERMANENT_FAILURE, EXPIRED)
TERMINAL_LETTER_STATUSES = ("issued", "completed", "archived", "cancelled", "canceled", "closed", "withdrawn")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _as_aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def backoff_for(failures: int) -> timedelta:
    return min(ALERT_BASE_BACKOFF * (2 ** max(0, failures - 1)), ALERT_MAX_BACKOFF)


@dataclass(frozen=True)
class AlertKind:
    name: str
    collection: str
    target_field: str
    success_field: str
    timestamp_fields: tuple

    def f(self, suffix: str) -> str:
        return f"{self.name}_alert_{suffix}"

    def base_match(self, now: datetime) -> Dict[str, Any]:
        """Plain-field conditions: the record still needs this alert."""
        if self.name == "drafter":
            return {"assigned_to": {"$nin": [None, ""]}}
        match: Dict[str, Any] = {
            "status": "assigned",
            "reviewer_user_id": {"$nin": [None, ""]},
            self.success_field: {"$ne": True},
        }
        if self.name == "overdue":
            match["due_at"] = {"$ne": None, "$lte": now}
        return match

    def still_needed_expr(self) -> List[Dict[str, Any]]:
        if self.name == "drafter":
            return [
                {"$ne": ["$assigned_to", "$last_notified_drafter"]},
                # $toLower only on strings, so a malformed status cannot fail the whole query.
                {"$not": [{"$in": [
                    {"$cond": [{"$eq": [{"$type": "$status"}, "string"]}, {"$toLower": "$status"}, ""]},
                    list(TERMINAL_LETTER_STATUSES),
                ]}]},
            ]
        return []

    def needs_alert_filter(self, now: datetime) -> Dict[str, Any]:
        """The record still needs this alert, whatever its retry state."""
        query = dict(self.base_match(now))
        exprs = self.still_needed_expr()
        if exprs:
            query["$expr"] = {"$and": exprs}
        return query

    def eligible_filter(self, now: datetime) -> Dict[str, Any]:
        """Needs the alert, is due, is not terminal, and is not leased."""
        fresh = {"$ne": [f"${self.f('for')}", f"${self.target_field}"]}
        retryable = {
            "$and": [
                {"$not": [{"$in": [{"$ifNull": [f"${self.f('state')}", PENDING]}, list(TERMINAL_STATES)]}]},
                {"$lte": [{"$ifNull": [f"${self.f('retry_at')}", _EPOCH]}, now]},
            ]
        }
        lease_free = {"$lte": [{"$ifNull": [f"${self.f('lease_until')}", _EPOCH]}, now]}
        query = dict(self.base_match(now))
        query["$expr"] = {"$and": [*self.still_needed_expr(), {"$or": [fresh, retryable]}, lease_free]}
        return query

    def success_set(self, target: str, now: datetime) -> Dict[str, Any]:
        if self.name == "drafter":
            return {"last_notified_drafter": target}
        return {self.success_field: True, "updated_at": now}

    def state_fields(self) -> List[str]:
        return [self.f(s) for s in (
            "for", "state", "failures", "retry_at", "first_seen_at", "last_result",
            "lease_token", "lease_until", "requeued_at", "requeued_by",
        )]


DRAFTER = AlertKind("drafter", "letters", "assigned_to", "last_notified_drafter",
                    ("updated_at", "updatedAt", "created_at", "createdAt"))
REVIEWER = AlertKind("reviewer", "letter_draft_assignments", "reviewer_user_id", "notified",
                     ("assigned_at", "updated_at", "created_at"))
OVERDUE = AlertKind("overdue", "letter_draft_assignments", "reviewer_user_id", "overdue_notified",
                    ("due_at",))
KINDS: Dict[str, AlertKind] = {k.name: k for k in (DRAFTER, REVIEWER, OVERDUE)}


def _record_age_reference(kind: AlertKind, doc: Dict[str, Any]) -> Optional[datetime]:
    values: List[datetime] = []
    for field in kind.timestamp_fields:
        value = _as_aware(doc.get(field))
        if isinstance(value, datetime):
            values.append(value)
    return max(values) if values else None


def _user_lookup(value: Any) -> Any:
    return ObjectId(value) if ObjectId.is_valid(str(value)) else value


def _build_message(kind: AlertKind, doc: Dict[str, Any], user: Dict[str, Any], from_email: str) -> EmailMessage:
    name = user.get("first_name") or user.get("username") or "there"
    msg = EmailMessage()
    msg["From"] = from_email
    msg["To"] = user.get("email")
    if kind is DRAFTER:
        msg["Subject"] = f"Assignment Alert: You have been assigned to draft letter: {doc.get('title') or doc.get('subject')}"
        body = (
            f"Hello {name},\n\n"
            f"You have been assigned to draft a contractual reply letter.\n\n"
            f"Letter ID: {doc.get('_id')}\n"
            f"Subject: {doc.get('subject')}\n"
            f"Recipient: {doc.get('recipient')}\n\n"
            f"Please log in to ContraClaim DMS to begin drafting.\n\n"
            f"Best regards,\nContraClaim DMS"
        )
    elif kind is REVIEWER:
        msg["Subject"] = "Review Assignment: You have been assigned to review draft run"
        note_str = f"Note from assigner: {doc.get('note')}\n\n" if doc.get("note") else ""
        due = doc.get("due_at")
        due_str = f"Due Date: {due.strftime('%Y-%m-%d %H:%M')}\n\n" if isinstance(due, datetime) else ""
        body = (
            f"Hello {name},\n\n"
            f"You have been assigned to review a generated draft run.\n\n"
            f"Letter ID: {doc.get('letter_id')}\n"
            f"Run ID: {doc.get('run_id')}\n"
            f"{due_str}"
            f"{note_str}"
            f"Please log in to ContraClaim DMS to conduct the governance review.\n\n"
            f"Best regards,\nContraClaim DMS"
        )
    else:
        msg["Subject"] = "URGENT: Review Assignment OVERDUE"
        due = _as_aware(doc.get("due_at"))
        body = (
            f"Hello {name},\n\n"
            f"Your review assignment is OVERDUE.\n\n"
            f"Letter ID: {doc.get('letter_id')}\n"
            f"Run ID: {doc.get('run_id')}\n"
            f"Deadline: {due.strftime('%Y-%m-%d %H:%M') if due else ''}\n\n"
            f"Please complete this review immediately.\n\n"
            f"Best regards,\nContraClaim DMS"
        )
    msg.set_content(body)
    return msg


async def _deliver(email_service: Any, message: EmailMessage) -> DeliveryResult:
    deliver = getattr(email_service, "_deliver", None)
    if deliver is not None:
        result = await deliver(message)
        return result if isinstance(result, DeliveryResult) else DeliveryResult(str(result))
    return DeliveryResult.SENT if await email_service._send(message) else DeliveryResult.TRANSIENT_FAILURE


async def _event(kind: AlertKind, event: str) -> None:
    await observability_registry.record_assignment_alert(kind=kind.name, event=event)


class AssignmentAlertProcessor:
    def __init__(self, db: Any, email_service: Any, *, clock: Callable[[], datetime] | None = None) -> None:
        self.db = db
        self.email_service = email_service
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sends_this_pass = 0

    # ------------------------------------------------------------------ #
    async def scan(self, *, measure_backlog: bool = True) -> None:
        started = time.monotonic()
        for kind in (DRAFTER, REVIEWER, OVERDUE):
            try:
                await self._scan_kind(kind)
            except Exception as exc:  # noqa: BLE001
                logger.error("Assignment alert scan failed for kind=%s: %s", kind.name, type(exc).__name__)
            if not measure_backlog:
                continue
            try:
                await self._record_backlog(kind)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Assignment alert backlog not measured for kind=%s: %s", kind.name, type(exc).__name__)
        await observability_registry.record_assignment_alert_scan(
            duration_ms=(time.monotonic() - started) * 1000.0, completed_at=time.time()
        )

    async def _scan_kind(self, kind: AlertKind) -> None:
        collection = self.db[kind.collection]
        now = self.clock()
        cursor = collection.find(kind.eligible_filter(now), {"_id": 1, kind.target_field: 1}).limit(SCAN_BATCH_SIZE)
        candidates = await cursor.to_list(length=SCAN_BATCH_SIZE)
        for candidate in candidates:
            if self.sends_this_pass >= MAX_SENDS_PER_PASS:
                await _event(kind, "rate_limited")
                return
            try:
                await self._process(kind, candidate)
            except Exception as exc:  # noqa: BLE001
                # One malformed record must not stop the rest of the batch.
                logger.error(
                    "Assignment alert record skipped: kind=%s record=%s error=%s",
                    kind.name,
                    candidate.get("_id"),
                    type(exc).__name__,
                )
                await _event(kind, "record_error")

    async def _process(self, kind: AlertKind, candidate: Dict[str, Any]) -> None:
        collection = self.db[kind.collection]
        target = candidate.get(kind.target_field)
        if not target:
            return
        target = str(target)
        now = self.clock()
        token = uuid.uuid4().hex
        claim_filter = kind.eligible_filter(now)
        claim_filter["_id"] = candidate["_id"]
        claim_filter[kind.target_field] = candidate.get(kind.target_field)
        doc = await collection.find_one_and_update(
            claim_filter,
            {"$set": {kind.f("lease_token"): token, kind.f("lease_until"): now + LEASE_DURATION}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            await _event(kind, "duplicate_prevented")  # claimed or changed by another scanner
            return

        fresh = doc.get(kind.f("for")) != target
        failures = 0 if fresh else int(doc.get(kind.f("failures")) or 0)
        first_seen = now if fresh else (_as_aware(doc.get(kind.f("first_seen_at"))) or now)

        if fresh:
            reference = _record_age_reference(kind, doc)
            if reference is not None and now - reference > ALERT_MAX_PENDING_AGE:
                await self._finish(kind, doc, token, target, state=EXPIRED, failures=0, first_seen=first_seen,
                                   last_result="expired_before_first_attempt", retry_at=None)
                await _event(kind, "expired")
                return

        user = await self.db.users.find_one({"_id": _user_lookup(target)})
        if not user or not user.get("email") or user.get("is_active") is False:
            await self._finish(kind, doc, token, target, state=PERMANENT_FAILURE, failures=failures,
                               first_seen=first_seen, last_result="missing_recipient", retry_at=None)
            await _event(kind, "permanent_failure")
            return

        message = _build_message(kind, doc, user, self.email_service.from_email)
        self.sends_this_pass += 1
        result = await _deliver(self.email_service, message)

        if result is DeliveryResult.SENT:
            await self._succeed(kind, doc, token, target)
            return
        if not result.consumes_attempt:
            await self._finish(kind, doc, token, target, state=PENDING, failures=failures, first_seen=first_seen,
                               last_result=result.value, retry_at=now + ALERT_DEFER)
            await _event(kind, "deferred")
            return
        if result is DeliveryResult.PERMANENT_FAILURE:
            await self._finish(kind, doc, token, target, state=PERMANENT_FAILURE, failures=failures + 1,
                               first_seen=first_seen, last_result=result.value, retry_at=None)
            await _event(kind, "permanent_failure")
            return
        failures += 1
        if failures >= ALERT_MAX_ATTEMPTS:
            await self._finish(kind, doc, token, target, state=EXHAUSTED, failures=failures, first_seen=first_seen,
                               last_result=result.value, retry_at=None)
            logger.error(
                "Assignment alert exhausted after %s failed sends: kind=%s record=%s",
                failures,
                kind.name,
                doc.get("_id"),
            )
            await _event(kind, "exhausted")
            return
        await self._finish(kind, doc, token, target, state=PENDING, failures=failures, first_seen=first_seen,
                           last_result=result.value, retry_at=now + backoff_for(failures))
        await _event(kind, "failed")

    async def _succeed(self, kind: AlertKind, doc: Dict[str, Any], token: str, target: str) -> None:
        collection = self.db[kind.collection]
        now = self.clock()
        result = await collection.update_one(
            {"_id": doc["_id"], kind.f("lease_token"): token, kind.target_field: doc.get(kind.target_field)},
            {"$set": kind.success_set(str(doc.get(kind.target_field)), now),
             "$unset": {field: "" for field in kind.state_fields()}},
        )
        if getattr(result, "matched_count", 0):
            await _event(kind, "sent")
            return
        # Reassigned during delivery, or our lease expired and was re-claimed.
        # The email went to the earlier target; do not mark the new target
        # notified. Release our lease if we still hold it.
        await collection.update_one(
            {"_id": doc["_id"], kind.f("lease_token"): token},
            {"$unset": {kind.f("lease_token"): "", kind.f("lease_until"): ""}},
        )
        await _event(kind, "sent_stale")

    async def _finish(
        self,
        kind: AlertKind,
        doc: Dict[str, Any],
        token: str,
        target: str,
        *,
        state: str,
        failures: int,
        first_seen: datetime,
        last_result: str,
        retry_at: Optional[datetime],
    ) -> None:
        collection = self.db[kind.collection]
        result = await collection.update_one(
            {"_id": doc["_id"], kind.f("lease_token"): token},
            {
                "$set": {
                    kind.f("for"): target,
                    kind.f("state"): state,
                    kind.f("failures"): failures,
                    kind.f("retry_at"): retry_at,
                    kind.f("first_seen_at"): first_seen,
                    kind.f("last_result"): last_result,
                },
                "$unset": {kind.f("lease_token"): "", kind.f("lease_until"): ""},
            },
        )
        if not getattr(result, "matched_count", 0):
            await _event(kind, "lease_lost")

    async def _record_backlog(self, kind: AlertKind) -> None:
        collection = self.db[kind.collection]
        now = self.clock()
        needed = kind.needs_alert_filter(now)
        live = {f"{kind.f('state')}": {"$nin": list(TERMINAL_STATES)}}
        terminal = {f"{kind.f('state')}": {"$in": list(TERMINAL_STATES)}}
        pending = await collection.count_documents({"$and": [needed, live]})
        exhausted = await collection.count_documents({"$and": [needed, terminal]})
        oldest = await collection.find_one(
            {"$and": [needed, live, {kind.f("first_seen_at"): {"$ne": None}}]},
            {kind.f("first_seen_at"): 1},
            sort=[(kind.f("first_seen_at"), 1)],
        )
        first_seen = _as_aware((oldest or {}).get(kind.f("first_seen_at")))
        age = (now - first_seen).total_seconds() if first_seen else 0.0
        await observability_registry.record_assignment_alert_backlog(
            kind=kind.name, pending=pending, exhausted=exhausted, oldest_pending_age_seconds=age
        )


_passes = 0


async def scan_and_alert_assignments(db: Any, email_service: Any = None) -> None:
    """One scanner pass.

    Cost: the reviewer and overdue selections use the ``status, due_at`` index.
    The drafter selection compares two fields of the same letter
    (``assigned_to`` against ``last_notified_drafter``), which no index can
    serve, so it reads every letter (65 ms for 50,000 letters on MongoDB 8.0;
    production holds 1 letter on 2026-12-01). If letters grow past roughly
    500,000, replace it with a flag maintained by the writers of ``assigned_to``.
    """
    global _passes
    if email_service is None:
        from .email_service import EmailService

        email_service = EmailService(db)
    if not email_service._smtp_enabled:
        return
    measure = _passes % BACKLOG_EVERY_N_PASSES == 0
    _passes += 1
    await AssignmentAlertProcessor(db, email_service).scan(measure_backlog=measure)


# ---------------------------------------------------------------------- #
# Recovery (used by scripts/assignment_alert_recovery.py)
# ---------------------------------------------------------------------- #
REQUEUE_MAX_PER_RUN = 20
REQUEUE_STAGGER = timedelta(seconds=30)


async def inventory(db: Any, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Read-only view of every record that still needs an alert. No emails, no names."""
    now = now or datetime.now(timezone.utc)
    report: Dict[str, Any] = {"generated_at": now.isoformat(), "kinds": {}}
    for kind in KINDS.values():
        rows = []
        cursor = db[kind.collection].find(kind.needs_alert_filter(now))
        async for doc in cursor:
            state = doc.get(kind.f("state"))
            target = str(doc.get(kind.target_field) or "")
            stale_state = doc.get(kind.f("for")) not in (None, target)
            reference = _record_age_reference(kind, doc)
            if state is None or stale_state:
                would = "expire" if reference and now - reference > ALERT_MAX_PENDING_AGE else "send"
                state_label = "never_attempted"
            else:
                would = "hold" if state in TERMINAL_STATES else "retry"
                state_label = state
            user = await db.users.find_one({"_id": _user_lookup(target)}, {"email": 1, "is_active": 1})
            rows.append({
                "record_id": str(doc.get("_id")),
                "record_status": doc.get("status"),
                "state": state_label,
                "failures": int(doc.get(kind.f("failures")) or 0),
                "last_result": doc.get(kind.f("last_result")),
                "record_age_hours": round((now - reference).total_seconds() / 3600, 1) if reference else None,
                "recipient_valid": bool(user and user.get("email") and user.get("is_active") is not False),
                "next_scanner_action": would,
            })
        report["kinds"][kind.name] = rows
    return report


async def requeue(
    db: Any,
    *,
    kind_name: str,
    record_ids: List[str],
    actor_id: str,
    reason: str,
    apply: bool,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Return held alerts (exhausted, permanent_failure, expired) to the scanner.

    Only records that still need the alert, whose recipient is valid, and whose
    alert state is terminal for the current target are requeued. Each requeue
    is a compare-and-set on that state and writes an audit event. Requeued
    alerts are staggered REQUEUE_STAGGER apart and capped at REQUEUE_MAX_PER_RUN
    per run; the scanner adds its own per-pass send cap.
    """
    from .audit_event_service import AuditEventService

    kind = KINDS[kind_name]
    now = now or datetime.now(timezone.utc)
    if len(record_ids) > REQUEUE_MAX_PER_RUN:
        raise ValueError(f"At most {REQUEUE_MAX_PER_RUN} records per run")
    outcomes: List[Dict[str, Any]] = []
    collection = db[kind.collection]
    for index, record_id in enumerate(record_ids):
        lookup = ObjectId(record_id) if ObjectId.is_valid(record_id) else record_id
        query = kind.needs_alert_filter(now)
        query["_id"] = lookup
        doc = await collection.find_one(query)
        if not doc:
            outcomes.append({"record_id": record_id, "outcome": "refused", "reason": "no longer needs this alert"})
            continue
        target = str(doc.get(kind.target_field))
        state = doc.get(kind.f("state"))
        if doc.get(kind.f("for")) != target or state not in TERMINAL_STATES:
            outcomes.append({"record_id": record_id, "outcome": "refused",
                             "reason": f"alert is not held for the current recipient (state={state})"})
            continue
        user = await db.users.find_one({"_id": _user_lookup(target)}, {"email": 1, "is_active": 1})
        if not user or not user.get("email") or user.get("is_active") is False:
            outcomes.append({"record_id": record_id, "outcome": "refused", "reason": "recipient is not valid"})
            continue
        if not apply:
            outcomes.append({"record_id": record_id, "outcome": "would_requeue", "previous_state": state})
            continue
        result = await collection.update_one(
            {"_id": lookup, kind.target_field: doc.get(kind.target_field), kind.f("for"): target,
             kind.f("state"): state},
            {"$set": {
                kind.f("state"): PENDING,
                kind.f("failures"): 0,
                kind.f("retry_at"): now + REQUEUE_STAGGER * index,
                kind.f("first_seen_at"): now,
                kind.f("requeued_at"): now,
                kind.f("requeued_by"): actor_id,
            }},
        )
        if not getattr(result, "modified_count", 0):
            outcomes.append({"record_id": record_id, "outcome": "refused", "reason": "changed concurrently"})
            continue
        await AuditEventService(db).emit(
            action="assignment_alert.requeue",
            actor_id=actor_id,
            resource_type=kind.collection,
            resource_id=record_id,
            organization_id=doc.get("organization_id"),
            project_id=doc.get("project_id"),
            reason=reason,
            before={"state": state, "failures": int(doc.get(kind.f("failures")) or 0)},
            after={"state": PENDING, "failures": 0},
            metadata={"kind": kind.name},
        )
        await _event(kind, "requeued")
        outcomes.append({"record_id": record_id, "outcome": "requeued", "previous_state": state})
    return outcomes
