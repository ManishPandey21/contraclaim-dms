"""SMTP connection reuse against a real socket (finding F1, 2026-12-02).

Every test drives the production ``SmtpSettingsService.deliver`` path through
aiosmtplib to an in-process server (``fake_smtp_server``), so connection reuse,
reconnection and per-message outcomes are exercised over the real protocol.
No external mail service is contacted.
"""

from __future__ import annotations

import asyncio
import time
from email.message import EmailMessage

import pytest

from rbac_backend.services import smtp_circuit
from rbac_backend.services import smtp_session_pool as pool_mod
from rbac_backend.services.smtp_settings_service import (
    DeliveryResult,
    SmtpRuntimeConfig,
    SmtpSettingsService,
)
from rbac_backend.tests.fake_smtp_server import FakeSmtpServer


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    smtp_circuit._local.clear()
    pool_mod.reset_session_pools()
    for name in (
        "SMTP_REUSE_MAX_MESSAGES",
        "SMTP_REUSE_MAX_LIFETIME_SECONDS",
        "SMTP_REUSE_IDLE_SECONDS",
        "SMTP_SEND_INTERVAL_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SMTP_SEND_INTERVAL_SECONDS", "0")
    yield
    smtp_circuit._local.clear()
    pool_mod.reset_session_pools()


def _config(
    port: int,
    *,
    username: str = "mailer",
    password: str = "secret",
    source: str = "env",
) -> SmtpRuntimeConfig:
    return SmtpRuntimeConfig(
        source=source,
        host="127.0.0.1",
        port=port,
        username=username,
        password=password,
        sender_email="noreply@example.test",
        sender_name=None,
        encryption="none",
    )


def _message(to: str, subject: str = "Key date reminder") -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "noreply@example.test"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content("body")
    return msg


async def _deliver(config: SmtpRuntimeConfig, to: str) -> DeliveryResult:
    return await SmtpSettingsService(None).deliver(_message(to), config)


async def _close_pool() -> None:
    await pool_mod.get_session_pool().close_all()


async def test_a_124_message_burst_logs_in_once_per_bounded_batch(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "50")
    async with FakeSmtpServer() as server:
        config = _config(server.port)
        results = []
        # 31 notifications, four recipients each, fanned out concurrently as
        # NotificationService._fanout_emails does.
        for n in range(31):
            results += await asyncio.gather(
                *[_deliver(config, f"user{n}-{r}@example.test") for r in range(4)]
            )
        await _close_pool()

    assert results == [DeliveryResult.SENT] * 124
    assert len(server.messages) == 124
    assert len(set(server.recipients())) == 124
    assert server.logins == 3  # 50 + 50 + 24
    assert server.max_concurrent == 1  # concurrent callers queue for one connection


async def test_the_burst_that_failed_on_2026_12_02_now_needs_three_logins_not_124(
    monkeypatch,
) -> None:
    # The provider dropped every login after the 112th. With reuse the burst
    # needs three, so the same provider behaviour no longer fails it.
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "50")
    async with FakeSmtpServer(drop_login_after=112) as server:
        config = _config(server.port)
        results = []
        for n in range(31):
            results += await asyncio.gather(
                *[_deliver(config, f"u{n}-{r}@example.test") for r in range(4)]
            )
        await _close_pool()
    assert results.count(DeliveryResult.SENT) == 124


async def test_a_dropped_login_is_an_authentication_failure_and_is_not_cached() -> None:
    async with FakeSmtpServer(drop_login_after=0) as server:
        config = _config(server.port)
        first = await _deliver(config, "a@example.test")
        second = await _deliver(config, "b@example.test")
        assert pool_mod.get_session_pool().open_sessions() == 0
        await _close_pool()
    assert first is DeliveryResult.AUTHENTICATION_FAILURE
    assert second is DeliveryResult.AUTHENTICATION_FAILURE
    assert (
        server.login_attempts == 2
    )  # each send tried a fresh login; nothing was reused
    assert server.messages == []


async def test_a_rejected_password_opens_the_shared_circuit_and_defers_without_connecting() -> (
    None
):
    async with FakeSmtpServer() as server:
        config = _config(server.port, password="wrong")
        results = [await _deliver(config, f"r{i}@example.test") for i in range(5)]
        await _close_pool()
    assert results[:3] == [DeliveryResult.AUTHENTICATION_FAILURE] * 3
    assert results[3:] == [DeliveryResult.CIRCUIT_OPEN] * 2
    assert server.connections == 3


async def test_credentials_never_share_a_connection_and_a_replaced_password_logs_in_afresh() -> (
    None
):
    async with FakeSmtpServer(
        accounts={"tenant-a": "pa", "tenant-b": "pb", "tenant-a2": "pa2"}
    ) as server:
        a = _config(
            server.port, username="tenant-a", password="pa", source="organization"
        )
        b = _config(server.port, username="tenant-b", password="pb", source="project")
        await asyncio.gather(
            _deliver(a, "a1@example.test"),
            _deliver(b, "b1@example.test"),
            _deliver(a, "a2@example.test"),
            _deliver(b, "b2@example.test"),
        )
        replaced = _config(
            server.port, username="tenant-a2", password="pa2", source="organization"
        )
        assert await _deliver(replaced, "a3@example.test") is DeliveryResult.SENT
        await _close_pool()
    by_user = {}
    for accepted in server.messages:
        by_user.setdefault(accepted.user, []).extend(accepted.recipients)
    assert sorted(by_user["tenant-a"]) == ["a1@example.test", "a2@example.test"]
    assert sorted(by_user["tenant-b"]) == ["b1@example.test", "b2@example.test"]
    assert by_user["tenant-a2"] == ["a3@example.test"]
    assert server.logins == 3


async def test_a_connection_the_server_closed_is_replaced_once_without_losing_the_message() -> (
    None
):
    async with FakeSmtpServer(drop_after_messages=1) as server:
        config = _config(server.port)
        results = [await _deliver(config, f"m{i}@example.test") for i in range(3)]
        await _close_pool()
    assert results == [DeliveryResult.SENT] * 3
    assert sorted(server.recipients()) == [
        "m0@example.test",
        "m1@example.test",
        "m2@example.test",
    ]
    assert len(server.messages) == 3  # no duplicate


async def test_a_partial_batch_reports_each_message_and_keeps_sending() -> None:
    async with FakeSmtpServer(
        reject_rcpt={"gone@example.test"}, defer_rcpt={"busy@example.test"}
    ) as server:
        config = _config(server.port)
        targets = [
            "ok1@example.test",
            "gone@example.test",
            "ok2@example.test",
            "busy@example.test",
            "ok3@example.test",
        ]
        results = [await _deliver(config, t) for t in targets]
        await _close_pool()
    assert results == [
        DeliveryResult.SENT,
        DeliveryResult.PERMANENT_FAILURE,
        DeliveryResult.SENT,
        DeliveryResult.TRANSIENT_FAILURE,
        DeliveryResult.SENT,
    ]
    assert sorted(server.recipients()) == [
        "ok1@example.test",
        "ok2@example.test",
        "ok3@example.test",
    ]


async def test_a_quit_failure_after_acceptance_is_still_sent(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "1")
    async with FakeSmtpServer(drop_quit=True) as server:
        config = _config(server.port)
        results = [await _deliver(config, f"q{i}@example.test") for i in range(3)]
        await _close_pool()
    assert results == [DeliveryResult.SENT] * 3
    assert len(server.messages) == 3
    assert server.logins == 3


async def test_an_idle_session_is_closed_and_the_next_send_reconnects(
    monkeypatch,
) -> None:
    monkeypatch.setenv("SMTP_REUSE_IDLE_SECONDS", "1")
    async with FakeSmtpServer() as server:
        config = _config(server.port)
        assert await _deliver(config, "i1@example.test") is DeliveryResult.SENT
        await asyncio.sleep(1.4)
        assert server.open_connections == 0
        assert server.quits == 1
        assert await _deliver(config, "i2@example.test") is DeliveryResult.SENT
        await _close_pool()
    assert server.logins == 2


async def test_a_session_is_replaced_after_its_lifetime(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_REUSE_MAX_LIFETIME_SECONDS", "1")
    async with FakeSmtpServer() as server:
        config = _config(server.port)
        assert await _deliver(config, "l1@example.test") is DeliveryResult.SENT
        await asyncio.sleep(1.1)
        assert await _deliver(config, "l2@example.test") is DeliveryResult.SENT
        await _close_pool()
    assert server.logins == 2


async def test_sends_on_one_credential_are_paced(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_SEND_INTERVAL_SECONDS", "0.2")
    async with FakeSmtpServer() as server:
        config = _config(server.port)
        started = time.monotonic()
        await asyncio.gather(
            *[_deliver(config, f"p{i}@example.test") for i in range(4)]
        )
        elapsed = time.monotonic() - started
        await _close_pool()
    assert len(server.messages) == 4
    assert elapsed >= 0.6  # three gaps of 0.2 s


def test_invalid_policy_values_fall_back_to_defaults(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_REUSE_MAX_MESSAGES", "lots")
    monkeypatch.setenv("SMTP_SEND_INTERVAL_SECONDS", "-3")
    policy = pool_mod.SmtpReusePolicy.from_env()
    assert policy.max_messages == 50
    assert policy.send_interval_seconds == 0.0


async def test_senders_queued_behind_failing_logins_see_the_circuit_open() -> None:
    # Concurrent sends wait for the credential's connection; the circuit is
    # checked and updated while holding it, so the fourth and later callers are
    # deferred without connecting even though they all started together.
    async with FakeSmtpServer() as server:
        config = _config(server.port, password="wrong")
        results = await asyncio.gather(
            *[_deliver(config, f"g{i}@example.test") for i in range(8)]
        )
        await _close_pool()
    assert results.count(DeliveryResult.AUTHENTICATION_FAILURE) == 3
    assert results.count(DeliveryResult.CIRCUIT_OPEN) == 5
    assert server.connections == 3


# --- Review A1: acceptance uncertainty -------------------------------------


async def test_a_message_the_server_kept_but_never_acknowledged_is_uncertain_and_not_resent() -> (
    None
):
    async with FakeSmtpServer() as server:
        config = _config(server.port)
        assert await _deliver(config, "first@example.test") is DeliveryResult.SENT
        server.drop_data_reply = 1  # keep the next message, drop before the 250
        result = await _deliver(config, "unsure@example.test")
        assert pool_mod.get_session_pool().open_sessions() == 0
        after = await _deliver(config, "after@example.test")
        await _close_pool()
    assert result is DeliveryResult.UNCERTAIN
    assert after is DeliveryResult.SENT
    # The reused connection was not retried on a new one: no duplicate.
    assert server.recipients() == [
        "first@example.test",
        "unsure@example.test",
        "after@example.test",
    ]
    assert result.attempted and result.consumes_attempt


async def test_a_connection_dropped_before_data_is_resent_but_one_dropped_after_is_not() -> (
    None
):
    # drop_after_messages=1: the server closes each connection after one
    # message, so the reused connection fails at MAIL (nothing submitted).
    async with FakeSmtpServer(drop_after_messages=1) as server:
        config = _config(server.port)
        assert await _deliver(config, "a@example.test") is DeliveryResult.SENT
        assert (
            await _deliver(config, "b@example.test") is DeliveryResult.SENT
        )  # resent once, safely
        await _close_pool()
    assert server.recipients() == ["a@example.test", "b@example.test"]


async def test_a_refusal_after_the_body_is_a_definite_failure_not_uncertain() -> None:
    async with FakeSmtpServer(reject_body_rcpt={"spam@example.test"}) as server:
        config = _config(server.port)
        result = await _deliver(config, "spam@example.test")
        await _close_pool()
    assert result is DeliveryResult.PERMANENT_FAILURE
    assert server.messages == []


# --- Review A2: the guard runs immediately before transmission ---------------


async def test_a_guard_that_refuses_sends_nothing_and_does_not_touch_the_circuit() -> (
    None
):
    async def refuse() -> bool:
        return False

    async with FakeSmtpServer() as server:
        config = _config(server.port)
        results = [
            await SmtpSettingsService(None).deliver(
                _message(f"x{i}@example.test"), config, guard=refuse
            )
            for i in range(4)
        ]
        assert await _deliver(config, "ok@example.test") is DeliveryResult.SENT
        await _close_pool()
    assert (
        results == [DeliveryResult.LEASE_LOST] * 4
    )  # four refusals never opened the circuit
    assert server.recipients() == ["ok@example.test"]
    assert not DeliveryResult.LEASE_LOST.attempted


async def test_the_guard_is_checked_after_waiting_for_the_connection() -> None:
    seen = []
    async with FakeSmtpServer(stall_data_reply=0.4) as server:
        config = _config(server.port)

        async def guard() -> bool:
            seen.append(len(server.messages))
            return True

        await asyncio.gather(
            SmtpSettingsService(None).deliver(
                _message("one@example.test"), config, guard=guard
            ),
            SmtpSettingsService(None).deliver(
                _message("two@example.test"), config, guard=guard
            ),
        )
        await _close_pool()
    # The second guard ran only once the first message was on the server.
    assert seen == [0, 1]


# --- Review A5: lifecycle -----------------------------------------------------


async def test_cancelling_a_send_closes_its_connection_and_frees_the_slot() -> None:
    async with FakeSmtpServer(stall_data_reply=5) as server:
        config = _config(server.port)
        task = asyncio.create_task(_deliver(config, "slow@example.test"))
        for _ in range(100):  # cancel while the body is sent and the reply is awaited
            if server.messages:
                break
            await asyncio.sleep(0.05)
        assert server.messages
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        pool = pool_mod.get_session_pool()
        assert pool.open_sessions() == 0 and pool.slot_count() == 0
        server.stall_data_reply = 0
        assert await _deliver(config, "next@example.test") is DeliveryResult.SENT
        await _close_pool()
    assert server.logins == 2


async def test_state_for_a_replaced_or_idle_credential_is_released(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_REUSE_IDLE_SECONDS", "1")
    async with FakeSmtpServer(accounts={"old": "p1", "new": "p2"}) as server:
        pool = pool_mod.get_session_pool()
        assert (
            await _deliver(
                _config(server.port, username="old", password="p1"), "a@example.test"
            )
            is DeliveryResult.SENT
        )
        assert (
            await _deliver(
                _config(server.port, username="new", password="p2"), "b@example.test"
            )
            is DeliveryResult.SENT
        )
        assert pool.slot_count() == 2 and pool.open_sessions() == 2
        await asyncio.sleep(1.4)
        assert pool.slot_count() == 0 and pool.open_sessions() == 0
        assert server.open_connections == 0
    assert server.quits == 2


async def test_failed_sends_leave_no_slot_behind() -> None:
    async with FakeSmtpServer() as server:
        config = _config(server.port, password="wrong")
        await _deliver(config, "a@example.test")
        assert pool_mod.get_session_pool().slot_count() == 0


async def test_shutdown_closes_pooled_connections() -> None:
    async with FakeSmtpServer() as server:
        config = _config(server.port)
        assert await _deliver(config, "a@example.test") is DeliveryResult.SENT
        assert server.open_connections == 1
        await pool_mod.close_session_pool()
        await asyncio.sleep(0.05)
        assert server.open_connections == 0
    assert server.quits == 1
