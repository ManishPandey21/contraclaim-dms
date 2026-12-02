"""Durable notification email retry against real MongoDB and a real SMTP socket.

Finding F1 (2026-12-02): the 08:15 UTC key-date scan sent 31 notifications to
four recipients each; the provider dropped four logins, the shared circuit
opened, and 12 notification emails were marked failed with no retry.

These tests drive the production ``EmailService.send_immediate_notification``
and ``NotificationEmailRecovery`` on a disposable replica set, with aiosmtplib
talking to an in-process SMTP server (``fake_smtp_server``):

* the 124-message burst is delivered with three logins;
* a throttled provider defers the rest; circuit-open deferrals make no
  attempt, and recovery delivers every deferred email exactly once;
* transient failures back off with jitter and stop at the attempt limit;
* a process that stopped mid-send (stale ``pending`` row) is recovered;
* concurrent recovery workers deliver each row once;
* an expired lease is reclaimed, a live one is not, and a stale worker cannot
  overwrite a newer outcome;
* rows past the retry window expire instead of being sent late, and rows that
  predate the mechanism are never touched;
* a replaced credential delivers deferred rows without waiting for the old
  credential's circuit;
* acceptance followed by a QUIT failure is recorded as sent, not retried;
* a deleted notification or a recipient who opted out is skipped.

Opt-in: set ``NOTIFICATION_EMAIL_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List

import pytest
from bson import ObjectId

from rbac_backend.models.notification import Notification
from rbac_backend.services import notification_email_retry as retry
from rbac_backend.services import smtp_circuit
from rbac_backend.services import smtp_session_pool as pool_mod
from rbac_backend.services.email_service import EmailService
from rbac_backend.tests.fake_smtp_server import FakeSmtpServer

MONGODB_URI_ENV = "NOTIFICATION_EMAIL_MONGODB_URI"

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _require_mongo(monkeypatch) -> None:
    if not os.getenv(MONGODB_URI_ENV):
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    smtp_circuit._local.clear()
    pool_mod.reset_session_pools()
    monkeypatch.setenv("SMTP_ENCRYPTION", "none")
    monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("SMTP_USER", "mailer")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "noreply@example.test")
    monkeypatch.setenv("SMTP_SEND_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "50")
    for name in (
        "NOTIFICATION_EMAIL_MAX_ATTEMPTS",
        "NOTIFICATION_EMAIL_RETRY_WINDOW_HOURS",
        "NOTIFICATION_EMAIL_RECOVERY_BATCH",
    ):
        monkeypatch.delenv(name, raising=False)


class _Env:
    """A fresh database per test, dropped afterwards (each test has its own loop)."""

    def __init__(self, server: FakeSmtpServer, monkeypatch) -> None:
        self.server = server
        monkeypatch.setenv("SMTP_PORT", str(server.port))

    async def __aenter__(self) -> "_Env":
        from motor.motor_asyncio import AsyncIOMotorClient

        self.client = AsyncIOMotorClient(os.environ[MONGODB_URI_ENV], tz_aware=False)
        self.name = f"notification_email_{uuid.uuid4().hex[:12]}"
        self.db = self.client[self.name]
        await self.db.smtp_circuit_breakers.create_index("expires_at", expireAfterSeconds=0)
        self.mail = EmailService(self.db)
        return self

    async def __aexit__(self, *exc) -> None:
        await pool_mod.get_session_pool().close_all()
        await self.client.drop_database(self.name)
        self.client.close()


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.utcnow()

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


async def _user(db, email: str, **extra) -> str:
    uid = ObjectId()
    await db.users.insert_one(
        {"_id": uid, "email": email, "first_name": email.split("@")[0], "is_active": True, **extra}
    )
    return str(uid)


async def _notification(db, title: str = "Key date due in 7 days") -> Notification:
    now = datetime.utcnow()
    notification = Notification(
        type="keydate_due",
        category="reminders",
        title=title,
        resource_id=str(ObjectId()),
        resource_type="key_date_milestones",
        context="project",
        message="A contract key date is approaching.",
        priority="high",
        created_at=now,
    )
    # Stored the way NotificationService.emit stores it: Mongo assigns an ObjectId _id.
    doc = notification.model_dump(by_alias=True, exclude_none=True, exclude={"id"})
    notification.id = str((await db.notifications.insert_one(doc)).inserted_id)  # type: ignore[assignment]
    return notification


async def _burst(env: _Env, notifications: int, per: int) -> List[bool]:
    sent: List[bool] = []
    for n in range(notifications):
        notification = await _notification(env.db, f"Key date {n}")
        users = [await _user(env.db, f"n{n}-r{r}@example.test") for r in range(per)]
        sent += await asyncio.gather(*[env.mail.send_immediate_notification(u, notification) for u in users])
    return sent


async def _logs(db, **query) -> List[Dict[str, Any]]:
    return await db.notification_delivery_logs.find({"channel": "email", **query}).to_list(None)


def _recovery(env: _Env, clock: _Clock) -> retry.NotificationEmailRecovery:
    return retry.NotificationEmailRecovery(env.db, env.mail, clock=clock, rng=lambda: 0.5)


async def test_the_124_message_scheduled_burst_is_sent_with_three_logins(monkeypatch) -> None:
    async with FakeSmtpServer(drop_login_after=112) as server:
        async with _Env(server, monkeypatch) as env:
            sent = await _burst(env, 31, 4)
            logs = await _logs(env.db)
    assert sent == [True] * 124
    assert {log["status"] for log in logs} == {"sent"} and len(logs) == 124
    assert all(log["attempt_count"] == 1 and log["charged_attempts"] == 0 for log in logs)
    assert server.logins == 3
    assert len(set(server.recipients())) == 124


async def test_a_throttled_burst_is_deferred_without_spending_attempts_and_recovered_once(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "4")  # one login per notification, as before the fix
    monkeypatch.setattr(smtp_circuit, "CIRCUIT_COOL_DOWN", timedelta(seconds=1))
    async with FakeSmtpServer(drop_login_after=28) as server:
        async with _Env(server, monkeypatch) as env:
            sent = await _burst(env, 31, 4)
            deferred = await _logs(env.db, status="deferred")
            assert sent.count(True) == 112
            assert len(deferred) == 12
            assert not await _logs(env.db, status="failed")
            assert all(log["charged_attempts"] == 0 for log in deferred)
            by_result: Dict[str, List[int]] = {}
            for log in deferred:
                by_result.setdefault(log["last_result"], []).append(log["attempt_count"])
            assert set(by_result) <= {"authentication_failure", "circuit_open"}
            assert all(count == 0 for count in by_result.get("circuit_open", []))
            assert all(count == 1 for count in by_result.get("authentication_failure", []))

            server.drop_login_after = None  # the provider recovers
            await asyncio.sleep(1.1)  # circuit cool-down
            clock = _Clock()
            clock.advance(timedelta(minutes=10))
            counts = await _recovery(env, clock).run_once()
            logs = await _logs(env.db)
    assert counts.get("sent") == 12
    assert {log["status"] for log in logs} == {"sent"}
    assert len(server.recipients()) == 124 and len(set(server.recipients())) == 124
    recovered = [log for log in logs if any(a["path"] == "recovery" for a in log.get("attempts", []))]
    assert len(recovered) == 12
    assert all(log.get("lease_token") is None for log in logs)


async def test_transient_failures_back_off_with_jitter_and_stop_at_the_limit(monkeypatch) -> None:
    monkeypatch.setenv("NOTIFICATION_EMAIL_MAX_ATTEMPTS", "3")
    async with FakeSmtpServer(defer_rcpt={"busy@example.test"}) as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            uid = await _user(env.db, "busy@example.test")
            assert await env.mail.send_immediate_notification(uid, notification) is False
            clock = _Clock()
            delays = []
            for _ in range(4):
                row = (await _logs(env.db))[0]
                if row["status"] != "deferred":
                    break
                delays.append(row["next_retry_at"] - clock.now)
                clock.now = row["next_retry_at"] + timedelta(seconds=1)
                await _recovery(env, clock).run_once()
            row = (await _logs(env.db))[0]
    assert row["status"] == "failed"
    assert row["charged_attempts"] == 3 and row["attempt_count"] == 3
    assert [a["result"] for a in row["attempts"]] == ["transient_failure"] * 3
    assert delays[1] > delays[0]  # exponential backoff
    assert len(delays) == 2


async def test_backoff_jitter_stays_within_bounds() -> None:
    low = retry.backoff_for(1, rng=lambda: 0.0)
    high = retry.backoff_for(1, rng=lambda: 1.0)
    assert low == timedelta(seconds=96) and high == timedelta(seconds=144)
    assert retry.backoff_for(30, rng=lambda: 0.5) == retry.MAX_BACKOFF


async def test_a_send_interrupted_by_a_restart_is_recovered(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            uid = await _user(env.db, "restart@example.test")
            stale = datetime.utcnow() - timedelta(minutes=15)
            await env.db.notification_delivery_logs.insert_one(
                {
                    "notification_id": str(notification.id),
                    "user_id": uid,
                    "channel": "email",
                    "status": "pending",
                    "provider": "smtp",
                    "attempt_count": 0,
                    "charged_attempts": 0,
                    "created_at": stale,
                    "updated_at": stale,
                }
            )
            counts = await _recovery(env, _Clock()).run_once()
            row = (await _logs(env.db))[0]
    assert counts.get("sent") == 1
    assert row["status"] == "sent" and row["attempt_count"] == 1
    assert server.recipients() == ["restart@example.test"]


async def test_pending_rows_that_predate_the_retry_window_are_left_alone(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            uid = await _user(env.db, "old@example.test")
            old = datetime.utcnow() - timedelta(days=3)
            await env.db.notification_delivery_logs.insert_one(
                {
                    "notification_id": str(notification.id),
                    "user_id": uid,
                    "channel": "email",
                    "status": "pending",
                    "attempt_count": 0,
                    "created_at": old,
                    "updated_at": old,
                }
            )
            await env.db.notification_delivery_logs.insert_one(
                {
                    "notification_id": str(notification.id),
                    "user_id": uid,
                    "channel": "email",
                    "status": "failed",
                    "error_code": "circuit_open",
                    "attempt_count": 1,
                    "created_at": datetime.utcnow(),
                    "updated_at": datetime.utcnow(),
                }
            )
            counts = await _recovery(env, _Clock()).run_once()
            statuses = sorted(log["status"] for log in await _logs(env.db))
    assert counts == {}
    assert statuses == ["failed", "pending"]  # historical rows are not replayed
    assert server.messages == []


async def test_concurrent_recovery_workers_deliver_each_row_once(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            now = datetime.utcnow()
            for i in range(30):
                uid = await _user(env.db, f"c{i}@example.test")
                await env.db.notification_delivery_logs.insert_one(
                    {
                        "notification_id": str(notification.id),
                        "user_id": uid,
                        "channel": "email",
                        "status": "deferred",
                        "next_retry_at": now - timedelta(seconds=1),
                        "attempt_count": 0,
                        "charged_attempts": 0,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            # Separate service instances stand in for the backend and the worker.
            workers = [retry.NotificationEmailRecovery(env.db, EmailService(env.db), clock=_Clock()) for _ in range(3)]
            results = await asyncio.gather(*[w.run_once() for w in workers])
            logs = await _logs(env.db)
    assert sum(r.get("sent", 0) for r in results) == 30
    assert len(server.recipients()) == 30 and len(set(server.recipients())) == 30
    assert all(log["status"] == "sent" for log in logs)


async def test_an_expired_lease_is_reclaimed_and_a_live_one_is_not(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            now = datetime.utcnow()
            base = {
                "notification_id": str(notification.id),
                "channel": "email",
                "status": "deferred",
                "next_retry_at": now - timedelta(minutes=1),
                "attempt_count": 0,
                "charged_attempts": 0,
                "created_at": now,
                "updated_at": now,
            }
            await env.db.notification_delivery_logs.insert_one(
                {
                    **base,
                    "user_id": await _user(env.db, "stale@example.test"),
                    "lease_token": "dead-worker",
                    "lease_until": now - timedelta(seconds=1),
                }
            )
            await env.db.notification_delivery_logs.insert_one(
                {
                    **base,
                    "user_id": await _user(env.db, "held@example.test"),
                    "lease_token": "live-worker",
                    "lease_until": now + timedelta(minutes=4),
                }
            )
            await _recovery(env, _Clock()).run_once()
            held = await env.db.notification_delivery_logs.find_one({"lease_token": "live-worker"})
    assert server.recipients() == ["stale@example.test"]
    assert held is not None and held["status"] == "deferred"


async def test_a_stale_worker_cannot_overwrite_a_newer_outcome(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            now = datetime.utcnow()
            uid = await _user(env.db, "race@example.test")
            log_id = (
                await env.db.notification_delivery_logs.insert_one(
                    {
                        "notification_id": str(notification.id),
                        "user_id": uid,
                        "channel": "email",
                        "status": "deferred",
                        "next_retry_at": now - timedelta(minutes=1),
                        "attempt_count": 0,
                        "charged_attempts": 0,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            ).inserted_id
            slow = _recovery(env, _Clock())
            row = await env.db.notification_delivery_logs.find_one({"_id": log_id})
            # The slow worker's lease was taken over and the row sent by another worker.
            await env.db.notification_delivery_logs.update_one(
                {"_id": log_id}, {"$set": {"status": "sent", "lease_token": "newer"}}
            )
            await slow._terminal(row, "older", "expired", "expired", "late")
            final = await env.db.notification_delivery_logs.find_one({"_id": log_id})
    assert final["status"] == "sent"
    assert slow.counts.get("lease_lost") == 1


async def test_rows_past_the_retry_window_expire_instead_of_being_sent(monkeypatch) -> None:
    monkeypatch.setenv("NOTIFICATION_EMAIL_RETRY_WINDOW_HOURS", "12")
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            created = datetime.utcnow() - timedelta(hours=13)
            await env.db.notification_delivery_logs.insert_one(
                {
                    "notification_id": str(notification.id),
                    "user_id": await _user(env.db, "late@example.test"),
                    "channel": "email",
                    "status": "deferred",
                    "next_retry_at": created + timedelta(hours=1),
                    "attempt_count": 0,
                    "charged_attempts": 0,
                    "created_at": created,
                    "updated_at": created,
                }
            )
            counts = await _recovery(env, _Clock()).run_once()
            row = (await _logs(env.db))[0]
    assert counts.get("expired") == 1
    assert row["status"] == "expired" and server.messages == []


async def test_a_replaced_credential_delivers_deferred_rows(monkeypatch) -> None:
    async with FakeSmtpServer(accounts={"mailer": "rotated"}) as server:
        async with _Env(server, monkeypatch) as env:
            sent = await _burst(env, 2, 4)  # old password: rejected, then circuit open
            deferred = await _logs(env.db, status="deferred")
            assert sent == [False] * 8 and len(deferred) == 8
            monkeypatch.setenv("SMTP_PASSWORD", "rotated")  # the credential is replaced
            clock = _Clock()
            clock.advance(timedelta(minutes=10))
            counts = await _recovery(env, clock).run_once()
            logs = await _logs(env.db)
    assert counts.get("sent") == 8
    assert {log["status"] for log in logs} == {"sent"}
    assert {m.user for m in server.messages} == {"mailer"} and len(server.messages) == 8


async def test_acceptance_then_a_quit_failure_is_sent_and_not_retried(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "1")
    async with FakeSmtpServer(drop_quit=True) as server:
        async with _Env(server, monkeypatch) as env:
            sent = await _burst(env, 1, 3)
            clock = _Clock()
            clock.advance(timedelta(hours=1))
            counts = await _recovery(env, clock).run_once()
            logs = await _logs(env.db)
    assert sent == [True] * 3
    assert counts == {}
    assert {log["status"] for log in logs} == {"sent"} and len(server.messages) == 3


async def test_a_deleted_notification_or_an_opted_out_recipient_is_skipped(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            notification = await _notification(env.db)
            now = datetime.utcnow()
            opted_out = await _user(env.db, "quiet@example.test")
            await env.db.notification_preferences.insert_one(
                {"user_id": opted_out, "email_notifications_enabled": False}
            )
            rows = [
                {"notification_id": str(ObjectId()), "user_id": await _user(env.db, "gone@example.test")},
                {"notification_id": str(notification.id), "user_id": opted_out},
            ]
            for row in rows:
                await env.db.notification_delivery_logs.insert_one(
                    {
                        **row,
                        "channel": "email",
                        "status": "deferred",
                        "next_retry_at": now - timedelta(minutes=1),
                        "attempt_count": 0,
                        "charged_attempts": 0,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            await _recovery(env, _Clock()).run_once()
            codes = sorted(log["error_code"] for log in await _logs(env.db))
            statuses = {log["status"] for log in await _logs(env.db)}
    assert statuses == {"skipped"}
    assert codes == ["notification_missing", "preference_disabled"]
    assert server.messages == []
