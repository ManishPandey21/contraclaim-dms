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
* an inline send whose process stopped (pending row, lease expired) is
  recovered; a worker that died mid-transmission counts as uncertain;
* a message the server kept but never acknowledged is resent at most once,
  and the audit trail says so (review A1);
* a sender whose lease expired while it queued for the SMTP connection does
  not send once recovery has taken the row over (review A2);
* recovery workers in one process and in separate event loops (separate
  pools, as in the backend and the contract worker) deliver each row once;
* an expired lease is reclaimed, a live one is not, and a stale worker cannot
  overwrite a newer outcome;
* rows without the retry marker (written before the hotfix) are never
  recovered, whatever their status or age, and recovery never creates
  notifications (review A3);
* a recipient who was deactivated, left the project, was removed from the
  notification or opted out, and a reminder whose record no longer warrants
  it, are skipped (review A4);
* rows past the retry window expire instead of being sent late;
* a replaced credential delivers deferred rows;
* acceptance followed by a QUIT failure is recorded as sent, not retried.

Opt-in: set ``NOTIFICATION_EMAIL_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import pytest
from bson import ObjectId

from rbac_backend.models.notification import Notification
from rbac_backend.services import notification_email_retry as retry
from rbac_backend.services import smtp_circuit
from rbac_backend.services import smtp_session_pool as pool_mod
from rbac_backend.services.email_service import EmailService
from rbac_backend.tests.fake_smtp_server import FakeSmtpServer

MONGODB_URI_ENV = "NOTIFICATION_EMAIL_MONGODB_URI"
ORG = "org-f1"
PROJECT = "project-f1"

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
    monkeypatch.setenv("SMTP_FROM_EMAIL", "noreply@example.com")
    monkeypatch.setenv("SMTP_SEND_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "50")
    for name in (
        "NOTIFICATION_EMAIL_MAX_ATTEMPTS",
        "NOTIFICATION_EMAIL_MAX_UNCERTAIN_RESENDS",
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
        await self.db.smtp_circuit_breakers.create_index(
            "expires_at", expireAfterSeconds=0
        )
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
    doc = {
        "_id": uid,
        "email": email,
        "username": email.split("@")[0],
        "first_name": email.split("@")[0],
        "is_active": True,
        "organization_id": ORG,
        "projects": [PROJECT],
        "roles": ["projectuser"],
        **extra,
    }
    await db.users.insert_one(doc)
    return str(uid)


async def _notification(
    db, recipients: List[str], title: str = "Key date overdue"
) -> Notification:
    """An overdue key-date reminder, stored the way the key-date scan emits it."""
    now = datetime.utcnow()
    key_date = now - timedelta(days=15)
    milestone = ObjectId()
    await db.key_date_milestones.insert_one(
        {
            "_id": milestone,
            "title": title,
            "organization_id": ORG,
            "project_id": PROJECT,
            "current_approved_key_date": key_date,
            "actual_achievement_date": None,
        }
    )
    notification = Notification(
        type="keydate_overdue",
        category="reminders",
        title=title,
        resource_id=str(milestone),
        resource_type="key_date_milestones",
        organization_id=ORG,
        project_id=PROJECT,
        context="project",
        recipients=recipients,
        message="A contract key date has passed and is not achieved.",
        priority="urgent",
        dedupe_key=f"keydate:{milestone}:T+15:{key_date.date().isoformat()}",
        created_at=now,
    )
    # Stored the way NotificationService.emit stores it: Mongo assigns an ObjectId _id.
    doc = notification.model_dump(by_alias=True, exclude_none=True, exclude={"id"})
    notification.id = str((await db.notifications.insert_one(doc)).inserted_id)  # type: ignore[assignment]
    return notification


async def _row(db, notification: Notification, uid: str, **fields: Any) -> Any:
    """A delivery log row written by the hotfix (eligible for recovery)."""
    now = datetime.utcnow()
    doc = {
        "notification_id": str(notification.id),
        "user_id": uid,
        "channel": "email",
        "status": "deferred",
        "next_retry_at": now - timedelta(seconds=1),
        "provider": "smtp",
        "attempt_count": 0,
        "charged_attempts": 0,
        "retry_schema": retry.RETRY_SCHEMA,
        "created_at": now,
        "updated_at": now,
        **fields,
    }
    return (await db.notification_delivery_logs.insert_one(doc)).inserted_id


async def _burst(env: _Env, notifications: int, per: int) -> List[bool]:
    sent: List[bool] = []
    for n in range(notifications):
        users = [await _user(env.db, f"n{n}-r{r}@example.com") for r in range(per)]
        notification = await _notification(env.db, users, f"Key date {n}")
        sent += await asyncio.gather(
            *[env.mail.send_immediate_notification(u, notification) for u in users]
        )
    return sent


async def _logs(db, **query) -> List[Dict[str, Any]]:
    return await db.notification_delivery_logs.find(
        {"channel": "email", **query}
    ).to_list(None)


def _recovery(env: _Env, clock: _Clock) -> retry.NotificationEmailRecovery:
    return retry.NotificationEmailRecovery(
        env.db, env.mail, clock=clock, rng=lambda: 0.5
    )


async def test_the_124_message_scheduled_burst_is_sent_with_three_logins(
    monkeypatch,
) -> None:
    async with FakeSmtpServer(drop_login_after=112) as server:
        async with _Env(server, monkeypatch) as env:
            sent = await _burst(env, 31, 4)
            logs = await _logs(env.db)
    assert sent == [True] * 124
    assert {log["status"] for log in logs} == {"sent"} and len(logs) == 124
    assert all(
        log["attempt_count"] == 1 and log["charged_attempts"] == 0 for log in logs
    )
    assert all(log["retry_schema"] == retry.RETRY_SCHEMA for log in logs)
    assert all("lease_token" not in log and "in_flight_at" not in log for log in logs)
    assert server.logins == 3
    assert len(set(server.recipients())) == 124


async def test_a_throttled_burst_is_deferred_without_spending_attempts_and_recovered_once(
    monkeypatch,
) -> None:
    monkeypatch.setenv(
        "SMTP_REUSE_MAX_MESSAGES", "4"
    )  # one login per notification, as before the fix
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
                by_result.setdefault(log["last_result"], []).append(
                    log["attempt_count"]
                )
            assert set(by_result) <= {"authentication_failure", "circuit_open"}
            assert all(count == 0 for count in by_result.get("circuit_open", []))
            assert all(
                count == 1 for count in by_result.get("authentication_failure", [])
            )

            server.drop_login_after = None  # the provider recovers
            await asyncio.sleep(1.1)  # circuit cool-down
            clock = _Clock()
            clock.advance(timedelta(minutes=10))
            counts = await _recovery(env, clock).run_once()
            logs = await _logs(env.db)
    assert counts.get("sent") == 12
    assert {log["status"] for log in logs} == {"sent"}
    assert len(server.recipients()) == 124 and len(set(server.recipients())) == 124
    recovered = [
        log
        for log in logs
        if any(a["path"] == "recovery" for a in log.get("attempts", []))
    ]
    assert len(recovered) == 12
    assert all(log.get("lease_token") is None for log in logs)


async def test_transient_failures_back_off_with_jitter_and_stop_at_the_limit(
    monkeypatch,
) -> None:
    monkeypatch.setenv("NOTIFICATION_EMAIL_MAX_ATTEMPTS", "3")
    async with FakeSmtpServer(defer_rcpt={"busy@example.com"}) as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "busy@example.com")
            notification = await _notification(env.db, [uid])
            assert (
                await env.mail.send_immediate_notification(uid, notification) is False
            )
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


async def test_an_inline_send_whose_process_stopped_is_recovered_after_its_lease(
    monkeypatch,
) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "restart@example.com")
            notification = await _notification(env.db, [uid])
            now = datetime.utcnow()
            # The inline sender created the row and stopped before connecting.
            await _row(
                env.db,
                notification,
                uid,
                status="pending",
                next_retry_at=None,
                lease_token="inline-of-a-dead-process",
                lease_until=now + timedelta(minutes=2),
            )
            assert (
                await _recovery(env, _Clock()).run_once() == {}
            )  # lease still live: not taken
            clock = _Clock()
            clock.advance(timedelta(minutes=3))
            counts = await _recovery(env, clock).run_once()
            row = (await _logs(env.db))[0]
    assert counts.get("sent") == 1
    assert row["status"] == "sent" and row["attempt_count"] == 1
    assert server.recipients() == ["restart@example.com"]


async def test_an_unacknowledged_message_is_resent_at_most_once_and_audited(
    monkeypatch,
) -> None:
    # The server keeps the message and drops the connection before its 250,
    # twice: the inline send and the one permitted resend.
    async with FakeSmtpServer(drop_data_reply=2) as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "unsure@example.com")
            notification = await _notification(env.db, [uid])
            assert (
                await env.mail.send_immediate_notification(uid, notification) is False
            )
            first = (await _logs(env.db))[0]
            assert first["status"] == "deferred" and first["uncertain_count"] == 1
            assert first["last_result"] == "delivery_uncertain"
            clock = _Clock()
            clock.now = first["next_retry_at"] + timedelta(seconds=1)
            await _recovery(env, clock).run_once()
            clock.advance(timedelta(hours=2))
            await _recovery(env, clock).run_once()  # nothing left to send
            row = (await _logs(env.db))[0]
    assert row["status"] == "failed" and row["error_code"] == "delivery_uncertain"
    assert row["uncertain_count"] == 2
    assert [(a["result"], a["path"]) for a in row["attempts"]] == [
        ("delivery_uncertain", "inline"),
        ("delivery_uncertain", "recovery"),
    ]
    assert len(server.messages) == 2  # one original, at most one duplicate


async def test_with_no_uncertain_resends_an_unacknowledged_message_is_not_resent(
    monkeypatch,
) -> None:
    monkeypatch.setenv("NOTIFICATION_EMAIL_MAX_UNCERTAIN_RESENDS", "0")
    async with FakeSmtpServer(drop_data_reply=1) as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "unsure@example.com")
            notification = await _notification(env.db, [uid])
            await env.mail.send_immediate_notification(uid, notification)
            clock = _Clock()
            clock.advance(timedelta(hours=1))
            assert await _recovery(env, clock).run_once() == {}
            row = (await _logs(env.db))[0]
    assert row["status"] == "failed" and row["error_code"] == "delivery_uncertain"
    assert len(server.messages) == 1


async def test_a_worker_that_died_mid_transmission_is_resent_once_then_never_again(
    monkeypatch,
) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            once = await _user(env.db, "crash-once@example.com")
            twice = await _user(env.db, "crash-twice@example.com")
            notification = await _notification(env.db, [once, twice])
            past = datetime.utcnow() - timedelta(minutes=1)
            dead = {
                "status": "pending",
                "next_retry_at": None,
                "lease_token": "dead",
                "lease_until": past,
            }
            await _row(env.db, notification, once, in_flight_at=past, **dead)
            await _row(
                env.db,
                notification,
                twice,
                in_flight_at=past,
                uncertain_count=1,
                **dead,
            )
            counts = await _recovery(env, _Clock()).run_once()
            rows = {log["user_id"]: log for log in await _logs(env.db)}
    assert counts.get("uncertain_crash") == 2
    assert server.recipients() == ["crash-once@example.com"]
    assert rows[once]["status"] == "sent" and rows[once]["uncertain_count"] == 1
    assert [a["path"] for a in rows[once]["attempts"]] == ["recovery-crash", "recovery"]
    assert (
        rows[twice]["status"] == "failed"
        and rows[twice]["error_code"] == "delivery_uncertain"
    )
    assert "in_flight_at" not in rows[once] and "in_flight_at" not in rows[twice]


async def test_a_sender_whose_lease_expired_while_queued_does_not_send_after_takeover(
    monkeypatch,
) -> None:
    # A holds the credential's connection for 1.5 s; B queues behind it. While
    # B waits its lease expires and a recovery worker claims B's row. B must
    # not send: the row is delivered once, by the worker that holds it.
    async with FakeSmtpServer(stall_data_reply=1.5) as server:
        async with _Env(server, monkeypatch) as env:
            a = await _user(env.db, "holder@example.com")
            b = await _user(env.db, "queued@example.com")
            notification = await _notification(env.db, [a, b])
            first = asyncio.create_task(
                env.mail.send_immediate_notification(a, notification)
            )
            async with asyncio.timeout(10):
                while server.recipients() != ["holder@example.com"]:
                    await asyncio.sleep(0.01)
            # A is transmitting and holds the connection. Started together, B
            # could reach it first, and the case under test would not arise.
            inline = asyncio.gather(
                first, env.mail.send_immediate_notification(b, notification)
            )
            await asyncio.sleep(0.5)  # B is waiting for the connection
            await env.db.notification_delivery_logs.update_one(
                {"user_id": b},
                {"$set": {"lease_until": datetime.utcnow() - timedelta(seconds=1)}},
            )
            worker = retry.NotificationEmailRecovery(env.db, EmailService(env.db))
            counts, (sent_a, sent_b) = await asyncio.gather(worker.run_once(), inline)
            rows = {log["user_id"]: log for log in await _logs(env.db)}
    assert sent_a is True and sent_b is False  # B stood down
    assert counts.get("sent") == 1
    assert sorted(server.recipients()) == ["holder@example.com", "queued@example.com"]
    assert rows[b]["status"] == "sent" and [x["path"] for x in rows[b]["attempts"]] == [
        "recovery"
    ]


async def test_concurrent_recovery_workers_deliver_each_row_once(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            users = [await _user(env.db, f"c{i}@example.com") for i in range(30)]
            notification = await _notification(env.db, users)
            for uid in users:
                await _row(env.db, notification, uid)
            # Separate service instances stand in for the backend and the worker.
            workers = [
                retry.NotificationEmailRecovery(
                    env.db, EmailService(env.db), clock=_Clock()
                )
                for _ in range(3)
            ]
            results = await asyncio.gather(*[w.run_once() for w in workers])
            logs = await _logs(env.db)
    assert sum(r.get("sent", 0) for r in results) == 30
    assert len(server.recipients()) == 30 and len(set(server.recipients())) == 30
    assert all(log["status"] == "sent" for log in logs)


async def test_workers_in_separate_event_loops_deliver_each_row_once(
    monkeypatch,
) -> None:
    # Each thread has its own loop, Mongo client and SMTP pool, like the
    # backend and the contract worker processes.
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            users = [await _user(env.db, f"p{i}@example.com") for i in range(40)]
            notification = await _notification(env.db, users)
            for uid in users:
                await _row(env.db, notification, uid)

            results: List[Optional[Dict[str, int]]] = [None, None]

            def run_worker(index: int) -> None:
                async def work() -> None:
                    from motor.motor_asyncio import AsyncIOMotorClient

                    client = AsyncIOMotorClient(
                        os.environ[MONGODB_URI_ENV], tz_aware=False
                    )
                    try:
                        db = client[env.name]
                        results[index] = await retry.NotificationEmailRecovery(
                            db, EmailService(db)
                        ).run_once()
                        await pool_mod.close_session_pool()
                    finally:
                        client.close()

                asyncio.run(work())

            threads = [threading.Thread(target=run_worker, args=(i,)) for i in range(2)]
            for thread in threads:
                thread.start()
            local = await retry.NotificationEmailRecovery(
                env.db, EmailService(env.db)
            ).run_once()
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: [t.join(60) for t in threads]
            )
            logs = await _logs(env.db)
    total = local.get("sent", 0) + sum((r or {}).get("sent", 0) for r in results)
    assert total == 40
    assert len(server.recipients()) == 40 and len(set(server.recipients())) == 40
    assert all(log["status"] == "sent" for log in logs)


async def test_an_expired_lease_is_reclaimed_and_a_live_one_is_not(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            stale = await _user(env.db, "stale@example.com")
            held = await _user(env.db, "held@example.com")
            notification = await _notification(env.db, [stale, held])
            now = datetime.utcnow()
            await _row(
                env.db,
                notification,
                stale,
                lease_token="dead-worker",
                lease_until=now - timedelta(seconds=1),
            )
            await _row(
                env.db,
                notification,
                held,
                lease_token="live-worker",
                lease_until=now + timedelta(minutes=4),
            )
            await _recovery(env, _Clock()).run_once()
            held_row = await env.db.notification_delivery_logs.find_one(
                {"lease_token": "live-worker"}
            )
    assert server.recipients() == ["stale@example.com"]
    assert held_row is not None and held_row["status"] == "deferred"


async def test_a_stale_worker_cannot_overwrite_a_newer_outcome(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "race@example.com")
            notification = await _notification(env.db, [uid])
            log_id = await _row(env.db, notification, uid)
            slow = _recovery(env, _Clock())
            row = await env.db.notification_delivery_logs.find_one({"_id": log_id})
            # The slow worker's lease was taken over and the row sent by another worker.
            await env.db.notification_delivery_logs.update_one(
                {"_id": log_id}, {"$set": {"status": "sent", "lease_token": "newer"}}
            )
            await slow._terminal(row, "older", "expired", "expired", "late")
            assert (
                await retry.renew_lease(
                    env.db.notification_delivery_logs,
                    log_id,
                    "older",
                    datetime.utcnow(),
                )
                is False
            )
            final = await env.db.notification_delivery_logs.find_one({"_id": log_id})
    assert final["status"] == "sent"
    assert slow.counts.get("lease_lost") == 1


async def test_rows_without_the_retry_marker_are_never_recovered(monkeypatch) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "old@example.com")
            notification = await _notification(env.db, [uid])
            now = datetime.utcnow()
            legacy = {
                "notification_id": str(notification.id),
                "user_id": uid,
                "channel": "email",
                "attempt_count": 0,
            }
            # Written before the hotfix: inside the retry window, unleased.
            await env.db.notification_delivery_logs.insert_many(
                [
                    {
                        **legacy,
                        "status": "pending",
                        "created_at": now - timedelta(hours=1),
                        "updated_at": now,
                    },
                    {
                        **legacy,
                        "status": "failed",
                        "error_code": "circuit_open",
                        "created_at": now,
                        "updated_at": now,
                    },
                    {
                        **legacy,
                        "status": "deferred",
                        "next_retry_at": now - timedelta(minutes=1),
                        "created_at": now,
                        "updated_at": now,
                    },
                ]
            )
            before = await env.db.notifications.count_documents({})
            clock = _Clock()
            clock.advance(timedelta(minutes=30))
            counts = await _recovery(env, clock).run_once()
            statuses = sorted(log["status"] for log in await _logs(env.db))
            after = await env.db.notifications.count_documents({})
    assert counts == {}
    assert statuses == ["deferred", "failed", "pending"]  # untouched
    assert server.messages == []
    assert before == after == 1  # recovery never creates notifications


async def test_recovery_sends_an_eligible_row_and_creates_no_notification(
    monkeypatch,
) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "new@example.com")
            notification = await _notification(env.db, [uid])
            await _row(env.db, notification, uid)
            counts = await _recovery(env, _Clock()).run_once()
            total = await env.db.notifications.count_documents({})
    assert counts.get("sent") == 1 and total == 1
    assert server.recipients() == ["new@example.com"]


async def _make_ineligible(db, case: str, uid: str, notification: Notification) -> None:
    milestone = ObjectId(notification.resource_id)
    if case == "deactivated":
        await db.users.update_one(
            {"_id": ObjectId(uid)}, {"$set": {"is_active": False}}
        )
    elif case == "disabled":
        await db.users.update_one({"_id": ObjectId(uid)}, {"$set": {"disabled": True}})
    elif case == "left_project":
        await db.users.update_one(
            {"_id": ObjectId(uid)},
            {
                "$set": {
                    "organization_id": "another-org",
                    "projects": ["another-project"],
                }
            },
        )
    elif case == "unassigned_from_project":
        # Still in the organisation, but a project-tier user no longer on the project.
        await db.users.update_one({"_id": ObjectId(uid)}, {"$set": {"projects": []}})
    elif case == "removed_from_notification":
        await db.notifications.update_one(
            {"_id": ObjectId(notification.id)}, {"$pull": {"recipients": uid}}
        )
    elif case == "unsubscribed_from_project":
        await db.project_notification_subscriptions.insert_one(
            {"project_id": PROJECT, "user_id": uid, "subscribed": False}
        )
    elif case == "opted_out":
        await db.notification_preferences.insert_one(
            {"user_id": uid, "email_notifications_enabled": False}
        )
    elif case == "key_date_achieved":
        await db.key_date_milestones.update_one(
            {"_id": milestone}, {"$set": {"actual_achievement_date": datetime.utcnow()}}
        )
    elif case == "key_date_extended":
        await db.key_date_milestones.update_one(
            {"_id": milestone},
            {
                "$set": {
                    "current_approved_key_date": datetime.utcnow() + timedelta(days=20)
                }
            },
        )
    elif case == "record_deleted":
        await db.key_date_milestones.delete_one({"_id": milestone})
    elif case == "notification_deleted":
        await db.notifications.delete_one({"_id": ObjectId(notification.id)})
    else:  # pragma: no cover
        raise AssertionError(case)


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("deactivated", "recipient_inactive"),
        ("disabled", "recipient_inactive"),
        ("left_project", "recipient_out_of_scope"),
        ("unassigned_from_project", "recipient_out_of_scope"),
        ("removed_from_notification", "recipient_removed"),
        ("unsubscribed_from_project", "preference_disabled"),
        ("opted_out", "preference_disabled"),
        ("key_date_achieved", "reminder_obsolete"),
        ("key_date_extended", "reminder_obsolete"),
        ("record_deleted", "resource_missing"),
        ("notification_deleted", "notification_missing"),
    ],
)
async def test_a_retry_is_skipped_when_it_is_no_longer_appropriate(
    monkeypatch, case: str, code: str
) -> None:
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "changed@example.com")
            notification = await _notification(env.db, [uid])
            await _row(env.db, notification, uid)
            await _make_ineligible(env.db, case, uid, notification)
            counts = await _recovery(env, _Clock()).run_once()
            row = (await _logs(env.db))[0]
            in_app = await env.db.notifications.count_documents({})
    assert counts.get("skipped") == 1
    assert row["status"] == "skipped" and row["error_code"] == code
    assert server.messages == []
    assert in_app == (
        0 if case == "notification_deleted" else 1
    )  # the in-app notification is untouched


async def test_rows_past_the_retry_window_expire_instead_of_being_sent(
    monkeypatch,
) -> None:
    monkeypatch.setenv("NOTIFICATION_EMAIL_RETRY_WINDOW_HOURS", "12")
    async with FakeSmtpServer() as server:
        async with _Env(server, monkeypatch) as env:
            uid = await _user(env.db, "late@example.com")
            notification = await _notification(env.db, [uid])
            created = datetime.utcnow() - timedelta(hours=13)
            await _row(
                env.db,
                notification,
                uid,
                next_retry_at=created + timedelta(hours=1),
                created_at=created,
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


async def test_acceptance_then_a_quit_failure_is_sent_and_not_retried(
    monkeypatch,
) -> None:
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
