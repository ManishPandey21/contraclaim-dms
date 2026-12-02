"""Assignment alerts and the shared SMTP circuit against a real MongoDB.

The scanner's selection, lease and outcome writes are MongoDB queries
(``$expr``, compare-and-set ``find_one_and_update``); an in-memory fake cannot
prove them. These tests run them on a disposable replica set:

* alerts are sent once and their flags set (drafter, reviewer, overdue);
* circuit-open, configuration-unavailable and authentication failures defer an
  alert without spending its attempts; transient failures back off and exhaust;
* concurrent scanners deliver each alert once and count the lost claims;
* a reassignment during delivery does not mark the new assignee notified;
* a crashed delivery's lease expires and the alert is retried (at least once);
* a stale scanner cannot overwrite a newer outcome;
* a stale never-attempted alert expires instead of being sent, and an audited,
  validated requeue returns it to the scanner;
* malformed and terminal records are isolated or excluded, batches are bounded;
* the circuit breaker is shared across processes, with one half-open probe.

Opt-in: set ``ASSIGNMENT_ALERTS_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest
from bson import ObjectId

from rbac_backend.services import assignment_alerts as alerts
from rbac_backend.services import smtp_circuit
from rbac_backend.services.observability import observability_registry
from rbac_backend.services.smtp_settings_service import DeliveryResult

MONGODB_URI_ENV = "ASSIGNMENT_ALERTS_MONGODB_URI"

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _require_mongo() -> None:
    if not os.getenv(MONGODB_URI_ENV):
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")


class _Env:
    """A fresh database per test, closed afterwards (each test has its own loop)."""

    async def __aenter__(self):
        from motor.motor_asyncio import AsyncIOMotorClient

        self.client = AsyncIOMotorClient(os.environ[MONGODB_URI_ENV], tz_aware=False)
        self.name = f"assignment_alerts_{uuid.uuid4().hex[:12]}"
        self.db = self.client[self.name]
        await self.db.smtp_circuit_breakers.create_index("expires_at", expireAfterSeconds=0)
        return self

    async def __aexit__(self, *exc):
        await self.client.drop_database(self.name)
        self.client.close()


class _Mail:
    """Stands in for EmailService: returns scripted results, records recipients."""

    from_email = "noreply@example.test"
    _smtp_enabled = True

    def __init__(self, results: List[DeliveryResult] | None = None, *, delay: float = 0.0, on_send=None) -> None:
        self.results = list(results or [])
        self.delay = delay
        self.on_send = on_send
        self.sent: List[str] = []

    async def _deliver(self, message, config=None) -> DeliveryResult:
        if self.on_send is not None:
            await self.on_send(message)
        if self.delay:
            await asyncio.sleep(self.delay)
        result = self.results.pop(0) if self.results else DeliveryResult.SENT
        if result is DeliveryResult.SENT:
            self.sent.append(message["To"])
        return result


class _Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


async def _user(db, email: str, **extra) -> str:
    uid = ObjectId()
    await db.users.insert_one({"_id": uid, "email": email, "first_name": email.split("@")[0], **extra})
    return str(uid)


async def _letter(db, assignee: str, **extra) -> ObjectId:
    lid = ObjectId()
    doc = {"_id": lid, "subject": "Delay notice", "status": "Draft", "assigned_to": assignee,
           "updated_at": NOW.replace(tzinfo=None) - timedelta(hours=1), **extra}
    await db.letters.insert_one(doc)
    return lid


def _processor(db, mail, clock=None) -> alerts.AssignmentAlertProcessor:
    return alerts.AssignmentAlertProcessor(db, mail, clock=clock or _Clock())


async def _state(db, lid, kind="drafter") -> Dict[str, Any]:
    doc = await db.letters.find_one({"_id": lid})
    return {k[len(kind) + 7:]: v for k, v in doc.items() if k.startswith(f"{kind}_alert_")} | {
        "last_notified_drafter": doc.get("last_notified_drafter")}


# --------------------------------------------------------------------------- #
# Delivery, once
# --------------------------------------------------------------------------- #
async def test_drafter_reviewer_and_overdue_alerts_are_sent_once() -> None:
    async with _Env() as env:
        db = env.db
        drafter = await _user(db, "drafter@example.test")
        reviewer = await _user(db, "reviewer@example.test")
        lid = await _letter(db, drafter, last_notified_drafter=None)
        await db.letter_draft_assignments.insert_one({
            "_id": ObjectId(), "letter_id": "letter-1", "run_id": "run-1", "reviewer_user_id": reviewer,
            "status": "assigned", "due_at": NOW.replace(tzinfo=None) - timedelta(hours=1),
            "notified": False, "overdue_notified": False, "created_at": NOW.replace(tzinfo=None) - timedelta(hours=2),
        })
        mail = _Mail()
        await _processor(db, mail).scan()
        await _processor(db, mail).scan()  # second pass sends nothing
        assert sorted(mail.sent) == ["drafter@example.test", "reviewer@example.test", "reviewer@example.test"]
        letter = await db.letters.find_one({"_id": lid})
        assert letter["last_notified_drafter"] == drafter
        assert not [k for k in letter if k.startswith("drafter_alert_")]  # state cleared on success
        assignment = await db.letter_draft_assignments.find_one({})
        assert assignment["notified"] is True and assignment["overdue_notified"] is True


# --------------------------------------------------------------------------- #
# Deferral versus attempts
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("result", [
    DeliveryResult.CIRCUIT_OPEN, DeliveryResult.CONFIGURATION_UNAVAILABLE, DeliveryResult.AUTHENTICATION_FAILURE,
])
async def test_a_deferral_does_not_spend_attempts(result) -> None:
    async with _Env() as env:
        db = env.db
        lid = await _letter(db, await _user(db, "d@example.test"))
        clock = _Clock()
        mail = _Mail([result] * 30)
        for _ in range(30):
            await _processor(db, mail, clock).scan()
            clock.advance(alerts.ALERT_DEFER)
        state = await _state(db, lid)
        assert state["state"] == alerts.PENDING and state["failures"] == 0
        assert state["last_result"] == result.value and mail.sent == []
        mail.results = []  # the credential is fixed
        await _processor(db, mail, clock).scan()
        assert mail.sent == ["d@example.test"]


async def test_transient_failures_back_off_and_exhaust() -> None:
    async with _Env() as env:
        db = env.db
        lid = await _letter(db, await _user(db, "d@example.test"))
        clock = _Clock()
        mail = _Mail([DeliveryResult.TRANSIENT_FAILURE] * 50)
        await _processor(db, mail, clock).scan()
        assert (await _state(db, lid))["failures"] == 1
        await _processor(db, mail, clock).scan()  # not due yet
        assert (await _state(db, lid))["failures"] == 1
        for _ in range(40):
            clock.advance(alerts.ALERT_MAX_BACKOFF)
            await _processor(db, mail, clock).scan()
        state = await _state(db, lid)
        assert state["state"] == alerts.EXHAUSTED and state["failures"] == alerts.ALERT_MAX_ATTEMPTS
        assert len(mail.results) == 50 - alerts.ALERT_MAX_ATTEMPTS  # nothing tried after exhaustion


async def test_a_permanent_failure_is_held_not_retried() -> None:
    async with _Env() as env:
        db = env.db
        lid = await _letter(db, await _user(db, "d@example.test"))
        clock = _Clock()
        mail = _Mail([DeliveryResult.PERMANENT_FAILURE] * 5)
        for _ in range(3):
            await _processor(db, mail, clock).scan()
            clock.advance(alerts.ALERT_MAX_BACKOFF)
        assert (await _state(db, lid))["state"] == alerts.PERMANENT_FAILURE and len(mail.results) == 4


# --------------------------------------------------------------------------- #
# Concurrency
# --------------------------------------------------------------------------- #
async def test_concurrent_scanners_deliver_each_alert_once() -> None:
    async with _Env() as env:
        db = env.db
        letters = [await _letter(db, await _user(db, f"u{i}@example.test")) for i in range(15)]
        mail = _Mail(delay=0.02)
        before = observability_registry._assignment_alert_events_total.get(("drafter", "duplicate_prevented"), 0)
        await asyncio.gather(*[_processor(db, mail).scan() for _ in range(8)])
        assert sorted(mail.sent) == sorted(f"u{i}@example.test" for i in range(15))
        after = observability_registry._assignment_alert_events_total.get(("drafter", "duplicate_prevented"), 0)
        assert after > before  # other scanners lost the claim and said so
        for lid in letters:
            assert (await db.letters.find_one({"_id": lid}))["last_notified_drafter"]


async def test_reassignment_during_delivery_still_alerts_the_new_assignee() -> None:
    async with _Env() as env:
        db = env.db
        first = await _user(db, "first@example.test")
        second = await _user(db, "second@example.test")
        lid = await _letter(db, first)

        async def reassign(message):
            if message["To"] == "first@example.test":
                await db.letters.update_one({"_id": lid}, {"$set": {"assigned_to": second}})

        mail = _Mail(on_send=reassign)
        await _processor(db, mail).scan()
        letter = await db.letters.find_one({"_id": lid})
        assert letter.get("last_notified_drafter") is None  # the second assignee was not marked notified
        await _processor(db, mail).scan()
        assert mail.sent == ["first@example.test", "second@example.test"]
        assert (await db.letters.find_one({"_id": lid}))["last_notified_drafter"] == second


async def test_a_crashed_delivery_is_retried_after_its_lease_expires() -> None:
    async with _Env() as env:
        db = env.db
        lid = await _letter(db, await _user(db, "d@example.test"))
        clock = _Clock()
        # A scanner claims the record and dies before writing an outcome.
        claim = alerts.DRAFTER.eligible_filter(clock())
        claim["_id"] = lid
        await db.letters.update_one(claim, {"$set": {"drafter_alert_lease_token": "dead",
                                                     "drafter_alert_lease_until": clock() + alerts.LEASE_DURATION}})
        mail = _Mail()
        await _processor(db, mail, clock).scan()
        assert mail.sent == []  # leased: not claimable
        clock.advance(alerts.LEASE_DURATION + timedelta(seconds=1))
        await _processor(db, mail, clock).scan()
        # At least once: had the dead scanner's message been accepted, this is a duplicate.
        assert mail.sent == ["d@example.test"]


async def test_a_stale_scanner_cannot_overwrite_a_newer_outcome() -> None:
    async with _Env() as env:
        db = env.db
        lid = await _letter(db, await _user(db, "d@example.test"))
        clock = _Clock()
        slow = _processor(db, None, clock)
        doc = await db.letters.find_one_and_update(
            {"_id": lid}, {"$set": {"drafter_alert_lease_token": "slow",
                                    "drafter_alert_lease_until": clock() + alerts.LEASE_DURATION}},
            return_document=True,
        )
        # The lease expires; another scanner claims and delivers.
        clock.advance(alerts.LEASE_DURATION + timedelta(seconds=1))
        mail = _Mail()
        await _processor(db, mail, clock).scan()
        assert mail.sent == ["d@example.test"]
        before = observability_registry._assignment_alert_events_total.get(("drafter", "lease_lost"), 0)
        # The slow scanner now reports a failure: it must not land.
        await slow._finish(alerts.DRAFTER, doc, "slow", doc["assigned_to"], state=alerts.EXHAUSTED, failures=8,
                           first_seen=clock(), last_result="transient_failure", retry_at=None)
        letter = await db.letters.find_one({"_id": lid})
        assert letter["last_notified_drafter"] == doc["assigned_to"] and "drafter_alert_state" not in letter
        assert observability_registry._assignment_alert_events_total[("drafter", "lease_lost")] == before + 1


# --------------------------------------------------------------------------- #
# Backlog: expiry and audited requeue
# --------------------------------------------------------------------------- #
async def test_a_stale_alert_expires_and_an_audited_requeue_sends_it_once() -> None:
    async with _Env() as env:
        db = env.db
        lid = await _letter(db, await _user(db, "d@example.test"),
                            updated_at=NOW.replace(tzinfo=None) - timedelta(days=19))
        clock = _Clock()
        mail = _Mail()
        await _processor(db, mail, clock).scan()
        assert mail.sent == [] and (await _state(db, lid))["state"] == alerts.EXPIRED
        report = await alerts.inventory(db, clock())
        assert report["kinds"]["drafter"][0]["state"] == alerts.EXPIRED
        dry = await alerts.requeue(db, kind_name="drafter", record_ids=[str(lid)], actor_id="admin-1",
                                   reason="credential restored", apply=False, now=clock())
        assert dry[0]["outcome"] == "would_requeue" and (await _state(db, lid))["state"] == alerts.EXPIRED
        done = await alerts.requeue(db, kind_name="drafter", record_ids=[str(lid)], actor_id="admin-1",
                                    reason="credential restored", apply=True, now=clock())
        assert done[0]["outcome"] == "requeued"
        audit = await db.audit_events.find_one({"action": "assignment_alert.requeue"})
        assert audit["actor_id"] == "admin-1" and audit["resource_id"] == str(lid)
        assert audit["before"]["state"] == alerts.EXPIRED
        await _processor(db, mail, clock).scan()
        await _processor(db, mail, clock).scan()
        assert mail.sent == ["d@example.test"]


async def test_requeue_refuses_obsolete_reassigned_and_invalid_alerts() -> None:
    async with _Env() as env:
        db = env.db
        old = timedelta(days=10)
        valid = await _user(db, "d@example.test")
        inactive = await _user(db, "gone@example.test", is_active=False)
        completed = await _letter(db, valid, status="Completed", updated_at=NOW.replace(tzinfo=None) - old)
        notified = await _letter(db, valid, last_notified_drafter=valid, updated_at=NOW.replace(tzinfo=None) - old)
        reassigned = await _letter(db, valid, updated_at=NOW.replace(tzinfo=None) - old)
        bad_recipient = await _letter(db, inactive, updated_at=NOW.replace(tzinfo=None) - old)
        pending = await _letter(db, valid)  # never held
        await _processor(db, _Mail(), _Clock()).scan()  # expires the stale ones
        await db.letters.update_one({"_id": reassigned}, {"$set": {"assigned_to": await _user(db, "n@example.test")}})
        outcomes = await alerts.requeue(
            db, kind_name="drafter", actor_id="admin", reason="test", apply=True, now=NOW,
            record_ids=[str(x) for x in (completed, notified, reassigned, bad_recipient, pending)],
        )
        assert [o["outcome"] for o in outcomes] == ["refused"] * 5
        assert await db.audit_events.count_documents({}) == 0
        with pytest.raises(ValueError):
            await alerts.requeue(db, kind_name="drafter", record_ids=["x"] * 21, actor_id="a", reason="r",
                                 apply=False)


# --------------------------------------------------------------------------- #
# Selection, isolation, batches, metrics
# --------------------------------------------------------------------------- #
async def test_terminal_and_malformed_records_do_not_stop_the_scan() -> None:
    async with _Env() as env:
        db = env.db
        good = await _user(db, "good@example.test")
        await _letter(db, good, status="Issued")
        await _letter(db, good, status={"weird": True})  # malformed status
        await _letter(db, "not-an-id")  # recipient that does not exist
        await db.letters.insert_one({"_id": ObjectId(), "assigned_to": ""})
        target = await _letter(db, good)
        mail = _Mail()
        await _processor(db, mail).scan()
        assert mail.sent.count("good@example.test") == 2  # the Draft and the malformed-status letter
        assert (await db.letters.find_one({"_id": target}))["last_notified_drafter"] == good
        missing = await db.letters.find_one({"assigned_to": "not-an-id"})
        assert missing["drafter_alert_state"] == alerts.PERMANENT_FAILURE
        assert missing["drafter_alert_last_result"] == "missing_recipient"


async def test_each_pass_is_bounded_and_the_backlog_is_measured() -> None:
    async with _Env() as env:
        db = env.db
        uid = await _user(db, "d@example.test")
        for _ in range(alerts.MAX_SENDS_PER_PASS + 15):
            await _letter(db, uid)
        mail = _Mail()
        await _processor(db, mail).scan()
        assert len(mail.sent) == alerts.MAX_SENDS_PER_PASS
        backlog = observability_registry._assignment_alert_backlog
        assert backlog[("drafter", "pending")] == 15
        await _processor(db, mail).scan()
        assert len(mail.sent) == alerts.MAX_SENDS_PER_PASS + 15
        assert "contractdms_assignment_alert_scan" in observability_registry.render_prometheus()


# --------------------------------------------------------------------------- #
# Shared circuit breaker
# --------------------------------------------------------------------------- #
async def test_the_circuit_is_shared_across_processes_with_one_half_open_probe() -> None:
    async with _Env() as env:
        backend, worker = smtp_circuit.SmtpCircuit(env.db), smtp_circuit.SmtpCircuit(env.db)
        key = smtp_circuit.circuit_key("env", "smtp.example.test", 587, "u", "p")
        now = NOW
        # failures from two processes add up
        assert not await backend.record_failure(key, now)
        assert not await worker.record_failure(key, now)
        assert await backend.record_failure(key, now)  # opens
        assert await worker.acquire(key, now) is not None  # the worker is held too
        doc = await env.db.smtp_circuit_breakers.find_one({"_id": key})
        assert doc["expires_at"] > now.replace(tzinfo=None)  # bounded by the TTL index
        # after the cool-down exactly one of many concurrent senders probes
        later = now + smtp_circuit.CIRCUIT_COOL_DOWN + timedelta(seconds=1)
        circuits = [smtp_circuit.SmtpCircuit(env.db) for _ in range(10)]
        grants = await asyncio.gather(*[c.acquire(key, later) for c in circuits])
        assert sum(1 for g in grants if g is None) == 1
        # a failed probe re-opens; a later success closes
        assert await worker.record_failure(key, later)
        assert await backend.acquire(key, later) is not None
        await backend.record_success(key)
        assert await worker.acquire(key, later) is None
        # a different credential is a different circuit
        other = smtp_circuit.circuit_key("env", "smtp.example.test", 587, "u", "new")
        assert other != key and await backend.acquire(other, now) is None


# --------------------------------------------------------------------------- #
# Health check (reads shared state, so it sees every sending process)
# --------------------------------------------------------------------------- #
async def test_the_email_health_check_reports_from_shared_state() -> None:
    from rbac_backend.scripts.email_health_check import check

    async with _Env() as env:
        db = env.db
        recent = datetime.utcnow() - timedelta(hours=1)
        assert (await check(db, window_hours=24, max_pending_age_hours=2))["status"] == "ok"
        await db.notification_delivery_logs.insert_many([
            {"channel": "email", "status": "failed", "error_code": "transient_failure", "created_at": recent}
            for _ in range(3)
        ])
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "failing" and report["notification_emails"] == {"transient_failure": 3}
        # Deliveries resume below the 20% failure-rate limit; the three lost
        # emails still ask for attention rather than reporting ok.
        await db.notification_delivery_logs.insert_many(
            [{"channel": "email", "status": "sent", "created_at": recent} for _ in range(12)])
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "attention" and report["problems"] == []
        await db.notification_delivery_logs.delete_many({"status": "failed"})
        assert (await check(db, window_hours=24, max_pending_age_hours=2))["status"] == "ok"
        lid = await _letter(db, await _user(db, "d@example.test"), updated_at=datetime.utcnow() - timedelta(days=9))
        await _processor(db, _Mail(), _Clock(datetime.now(timezone.utc))).scan()
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "attention" and report["assignment_alerts"]["drafter"]["held"] == 1
        assert "d@example.test" not in json.dumps(report) and str(lid) not in json.dumps(report)


async def test_the_email_health_check_reports_a_partial_scheduled_run_and_deferred_emails() -> None:
    from rbac_backend.scripts.email_health_check import check

    async with _Env() as env:
        db = env.db
        recent = datetime.utcnow() - timedelta(hours=1)
        # 2026-12-02 08:15 UTC: 112 sent, 4 logins dropped, 8 deferred by the circuit.
        await db.notification_delivery_logs.insert_many(
            [{"channel": "email", "status": "sent", "created_at": recent} for _ in range(112)]
            + [{"channel": "email", "status": "failed", "error_code": "authentication_failure", "created_at": recent}
               for _ in range(4)]
            + [{"channel": "email", "status": "failed", "error_code": "circuit_open", "created_at": recent}
               for _ in range(8)])
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "failing"
        assert any("authentication failure" in p for p in report["problems"])
        assert any("12 of 124" in a for a in report["attention"])

        # Without the credential trouble, a partial run still asks for attention.
        await db.notification_delivery_logs.update_many(
            {"error_code": "authentication_failure"}, {"$set": {"error_code": "transient_failure"}})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "attention" and any("12 of 124" in a for a in report["attention"])

        # The F1 fix leaves such emails deferred for retry instead of failed.
        await db.notification_delivery_logs.update_many({"status": "failed"}, {"$set": {
            "status": "deferred", "next_retry_at": datetime.utcnow() + timedelta(minutes=5)}})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "attention" and any("12 notification email(s) deferred" in a
                                                       for a in report["attention"])

        # Retried and sent: nothing left to report.
        await db.notification_delivery_logs.update_many({"status": "deferred"}, {"$set": {
            "status": "sent", "error_code": None, "next_retry_at": None}})
        assert (await check(db, window_hours=24, max_pending_age_hours=2))["status"] == "ok"

        # A deferred email long past its retry time: the retry pass is not running.
        await db.notification_delivery_logs.insert_one({
            "channel": "email", "status": "deferred", "error_code": "circuit_open", "created_at": recent,
            "next_retry_at": datetime.utcnow() - timedelta(hours=1)})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "failing" and any("overdue for retry" in p for p in report["problems"])

        # An email that expired before it could be sent was lost.
        await db.notification_delivery_logs.insert_one(
            {"channel": "email", "status": "expired", "error_code": "expired", "created_at": recent})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert any("expired before" in p for p in report["problems"])


async def test_the_email_health_check_reports_notification_email_retry_trouble() -> None:
    from rbac_backend.scripts.email_health_check import check

    async with _Env() as env:
        db = env.db
        now = datetime.utcnow()
        sent = [{"channel": "email", "status": "sent", "created_at": now, "updated_at": now} for _ in range(20)]
        await db.notification_delivery_logs.insert_many(sent)
        assert (await check(db, window_hours=24, max_pending_age_hours=2))["status"] == "ok"

        # Sent, but one earlier send of it could not be confirmed: a possible duplicate.
        await db.notification_delivery_logs.update_one({"status": "sent"}, {"$set": {"uncertain_count": 1}})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "attention" and report["notification_email_retry"]["uncertain"] == 1

        # A pending email whose sender died long ago and was never reclaimed.
        await db.notification_delivery_logs.insert_one({
            "channel": "email", "status": "pending", "created_at": now, "updated_at": now,
            "lease_token": "dead", "lease_until": now - 3 * alerts.LEASE_DURATION})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "failing" and report["notification_email_retry"]["stale_leases"] == 1
        assert any("lease(s) expired and not reclaimed" in p for p in report["problems"])
        await db.notification_delivery_logs.delete_many({"status": "pending"})

        # Retries exhausted (attempt limit, or an unconfirmed send not resent).
        await db.notification_delivery_logs.insert_many([
            {"channel": "email", "status": "failed", "error_code": "transient_failure", "created_at": now,
             "updated_at": now, "error_message": "Gave up after 5 failed attempts"},
            {"channel": "email", "status": "failed", "error_code": "delivery_uncertain", "created_at": now,
             "updated_at": now, "error_message": "Delivery could not be confirmed"}])
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["notification_email_retry"]["exhausted"] == 2
        assert any("2 notification email(s) exhausted their retries" in p for p in report["problems"])


async def test_the_email_health_check_reports_retry_index_backlog_age_and_circuit_deferrals() -> None:
    from rbac_backend.scripts.email_health_check import check

    async with _Env() as env:
        db = env.db
        logs = db.notification_delivery_logs
        now = datetime.utcnow()
        # No marked email yet: the retry index is created on first use, so its
        # absence is normal and is not reported.
        await logs.insert_many(
            [{"channel": "email", "status": "sent", "created_at": now, "updated_at": now} for _ in range(20)])
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "ok"
        assert report["notification_email_retry"]["retry_index_present"] is False

        # A marked email exists but the index does not: recovery scans the collection.
        await logs.update_one({"status": "sent"}, {"$set": {"retry_schema": 1}})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "failing"
        assert any("retry index is missing" in p for p in report["problems"])
        await logs.create_index(
            [("retry_schema", 1), ("channel", 1), ("status", 1), ("next_retry_at", 1)], background=True)
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "ok" and report["notification_email_retry"]["retry_index_present"] is True

        # Deferred because the circuit was open: counted, and waiting is attention only.
        await logs.insert_one({
            "channel": "email", "status": "deferred", "retry_schema": 1, "error_code": "circuit_open",
            "created_at": now - timedelta(minutes=10), "updated_at": now, "next_retry_at": now + timedelta(minutes=5)})
        report = await check(db, window_hours=24, max_pending_age_hours=2, max_backlog_age_hours=4)
        retry = report["notification_email_retry"]
        assert report["status"] == "attention"
        assert retry["circuit_open_deferrals"] == 1 and retry["backlog"] == 1
        assert retry["oldest_backlog_hours"] < 1

        # The same backlog still owed after the age limit: retries are not draining it.
        await logs.update_one({"status": "deferred"}, {"$set": {"created_at": now - timedelta(hours=5)}})
        report = await check(db, window_hours=24, max_pending_age_hours=2, max_backlog_age_hours=4)
        assert report["status"] == "failing"
        assert any("owed for 5.0 h" in p for p in report["problems"])


async def test_the_email_health_check_reports_a_lease_that_was_never_reclaimed() -> None:
    from rbac_backend.scripts.email_health_check import check

    async with _Env() as env:
        db = env.db
        lid = await _letter(db, await _user(db, "d@example.test"))
        await db.letters.update_one({"_id": lid}, {"$set": {
            "drafter_alert_lease_token": "dead",
            "drafter_alert_lease_until": datetime.utcnow() - 3 * alerts.LEASE_DURATION}})
        report = await check(db, window_hours=24, max_pending_age_hours=2)
        assert report["status"] == "failing" and report["assignment_alerts"]["drafter"]["stale_leases"] == 1
        await db.letters.update_one({"_id": lid}, {"$set": {"drafter_alert_lease_until": datetime.utcnow()}})
        assert (await check(db, window_hours=24, max_pending_age_hours=2))["assignment_alerts"]["drafter"]["stale_leases"] == 0


async def test_authentication_failures_and_a_large_backlog_are_reported() -> None:
    from rbac_backend.scripts import email_health_check as health

    async with _Env() as env:
        db = env.db
        recent = datetime.utcnow() - timedelta(hours=1)
        await db.notification_delivery_logs.insert_many(
            [{"channel": "email", "status": "sent", "created_at": recent} for _ in range(9)]
            + [{"channel": "email", "status": "failed", "error_code": "authentication_failure", "created_at": recent}])
        report = await health.check(db, window_hours=24, max_pending_age_hours=2)
        # a rejected credential is a problem even while other mail is delivered
        assert report["status"] == "failing" and any("authentication failure" in p for p in report["problems"])
        uid = await _user(db, "d@example.test")
        for _ in range(health.MAX_PENDING_ALERTS + 1):
            await _letter(db, uid)
        report = await health.check(db, window_hours=24, max_pending_age_hours=2)
        assert report["assignment_alerts"]["drafter"]["pending"] == health.MAX_PENDING_ALERTS + 1
        assert any("drafter alerts pending" in a for a in report["attention"])
