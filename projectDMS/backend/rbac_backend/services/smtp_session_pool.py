"""Reuse one authenticated SMTP connection per server and credential.

Before this module every email opened its own connection and logged in. A
scheduled burst (the 08:15 UTC key-date scan sends 31 notifications to four
recipients each, fanned out concurrently) therefore made over a hundred logins
in about a minute. On 2026-12-02 the provider dropped four logins in a row
(``SMTPServerDisconnected`` during AUTH, no reply code); the shared circuit then
opened and deferred the rest (finding F1).

Rules:

* One session per key. The key is the circuit key (an HMAC of source, host,
  port, username and password), so two tenants, two SMTP settings documents or
  a replaced credential never share a connection.
* Sends on one key are serialised by a lock: concurrent callers queue for the
  connection instead of opening their own.
* A session is closed and replaced after ``max_messages`` messages or
  ``max_lifetime_seconds``, and closed after ``idle_seconds`` without use.
* ``send_interval_seconds`` paces consecutive sends on one key.
* Any failure closes the session; the next send connects again. A send that
  fails with a dropped connection on a session that had already sent a message
  (the server closed an idle or exhausted connection) is retried once on a new
  connection, because nothing was accepted.
* Once the server has accepted a message, a failure while closing the
  connection does not change the outcome.

None of the limits is a provider quota. They are deployment settings with
conservative defaults; the provider's own limits are not assumed.

Sessions are per event loop: each loop gets its own pool, because a connection
cannot be used from a loop other than the one that opened it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import weakref
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


def _env_number(name: str, default: float, minimum: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r; using %s", name, raw, default)
        return default
    return max(minimum, value)


@dataclass(frozen=True)
class SmtpReusePolicy:
    max_messages: int = 50
    max_lifetime_seconds: float = 300.0
    idle_seconds: float = 30.0
    send_interval_seconds: float = 0.25

    @classmethod
    def from_env(cls) -> "SmtpReusePolicy":
        return cls(
            max_messages=int(_env_number("SMTP_REUSE_MAX_MESSAGES", 50, 1)),
            max_lifetime_seconds=_env_number("SMTP_REUSE_MAX_LIFETIME_SECONDS", 300.0, 1.0),
            idle_seconds=_env_number("SMTP_REUSE_IDLE_SECONDS", 30.0, 1.0),
            send_interval_seconds=_env_number("SMTP_SEND_INTERVAL_SECONDS", 0.25, 0.0),
        )


@dataclass
class SendOutcome:
    """What happened to one message. ``stage`` is where it stopped: connect, login or send."""

    accepted: bool
    stage: str
    error: Optional[BaseException] = None
    reused: bool = False
    reconnected: bool = False


@dataclass
class _Session:
    smtp: Any
    opened_at: float
    last_used: float
    sent: int = 0


@dataclass
class _Slot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    session: Optional[_Session] = None
    last_send_at: float = 0.0
    idle_handle: Optional[asyncio.TimerHandle] = None


Connector = Callable[[], Any]


def _is_dropped_connection(exc: BaseException) -> bool:
    try:
        import aiosmtplib
    except ImportError:  # pragma: no cover
        aiosmtplib = None  # type: ignore[assignment]
    disconnected = getattr(aiosmtplib, "SMTPServerDisconnected", None) if aiosmtplib else None
    if isinstance(disconnected, type) and isinstance(exc, disconnected):
        return True
    return isinstance(exc, (ConnectionError, asyncio.IncompleteReadError))


class SmtpSessionPool:
    def __init__(
        self, policy: Optional[SmtpReusePolicy] = None, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.policy = policy or SmtpReusePolicy.from_env()
        self.clock = clock
        self._slots: Dict[str, _Slot] = {}
        self.logins = 0

    def _slot(self, key: str) -> _Slot:
        slot = self._slots.get(key)
        if slot is None:
            slot = self._slots[key] = _Slot()
        return slot

    async def send(
        self,
        key: str,
        message: EmailMessage,
        connect: Connector,
        login: Optional[Tuple[str, str]],
        admit: Optional[Callable[[], Awaitable[bool]]] = None,
        settle: Optional[Callable[[SendOutcome], Awaitable[None]]] = None,
    ) -> SendOutcome:
        """Send ``message`` on the key's session, opening one if needed.

        ``connect`` returns an unconnected ``aiosmtplib.SMTP``; ``login`` is the
        (username, password) pair or None when the server needs no login.
        ``admit`` runs once this caller holds the key's lock; when it returns
        False nothing is sent and the outcome's stage is ``circuit``. Callers
        that queued behind a failing send therefore see a circuit that opened
        while they waited. ``settle`` also runs under the lock, after the send,
        so the outcome is recorded (for example in the circuit) before the next
        queued caller is admitted.
        """
        slot = self._slot(key)
        async with slot.lock:
            self._cancel_idle(slot)
            if admit is not None and not await admit():
                if slot.session is not None:
                    self._schedule_idle(key, slot)
                return SendOutcome(accepted=False, stage="circuit")
            await self._pace(slot)
            outcome = await self._send_locked(slot, message, connect, login)
            slot.last_send_at = self.clock()
            if settle is not None:
                await settle(outcome)
            if slot.session is not None:
                self._schedule_idle(key, slot)
            return outcome

    async def _send_locked(self, slot: _Slot, message: EmailMessage, connect: Connector, login) -> SendOutcome:
        now = self.clock()
        session = slot.session
        if session is not None and (
            session.sent >= self.policy.max_messages
            or now - session.opened_at >= self.policy.max_lifetime_seconds
            or now - session.last_used >= self.policy.idle_seconds
        ):
            await self._close(slot)
            session = None

        reused = session is not None
        if session is None:
            opened = await self._open(slot, connect, login)
            if isinstance(opened, SendOutcome):
                return opened
            session = opened

        try:
            await session.smtp.send_message(message)
        except Exception as exc:  # noqa: BLE001
            await self._close(slot)
            if not (reused and _is_dropped_connection(exc)):
                return SendOutcome(accepted=False, stage="send", error=exc, reused=reused)
            # The server closed a connection we were holding open. Nothing was
            # accepted, so send once more on a fresh connection.
            opened = await self._open(slot, connect, login)
            if isinstance(opened, SendOutcome):
                opened.reconnected = True
                return opened
            session = opened
            try:
                await session.smtp.send_message(message)
            except Exception as retry_exc:  # noqa: BLE001
                await self._close(slot)
                return SendOutcome(accepted=False, stage="send", error=retry_exc, reconnected=True)
            session.sent += 1
            session.last_used = self.clock()
            return SendOutcome(accepted=True, stage="send", reconnected=True)

        session.sent += 1
        session.last_used = self.clock()
        return SendOutcome(accepted=True, stage="send", reused=reused)

    async def _open(self, slot: _Slot, connect: Connector, login) -> "_Session | SendOutcome":
        smtp = connect()
        stage = "connect"
        try:
            await smtp.connect()
            stage = "login"
            if login is not None:
                self.logins += 1
                await smtp.login(*login)
        except Exception as exc:  # noqa: BLE001
            await _quit_quietly(smtp)
            return SendOutcome(accepted=False, stage=stage, error=exc)
        now = self.clock()
        slot.session = _Session(smtp=smtp, opened_at=now, last_used=now)
        return slot.session

    async def _pace(self, slot: _Slot) -> None:
        interval = self.policy.send_interval_seconds
        if interval <= 0 or not slot.last_send_at:
            return
        wait = slot.last_send_at + interval - self.clock()
        if wait > 0:
            await asyncio.sleep(wait)

    async def _close(self, slot: _Slot) -> None:
        session, slot.session = slot.session, None
        if session is not None:
            await _quit_quietly(session.smtp)

    def _cancel_idle(self, slot: _Slot) -> None:
        if slot.idle_handle is not None:
            slot.idle_handle.cancel()
            slot.idle_handle = None

    def _schedule_idle(self, key: str, slot: _Slot) -> None:
        loop = asyncio.get_running_loop()
        slot.idle_handle = loop.call_later(self.policy.idle_seconds, lambda: loop.create_task(self._close_if_idle(key)))

    async def _close_if_idle(self, key: str) -> None:
        slot = self._slots.get(key)
        if slot is None or slot.lock.locked():
            return
        async with slot.lock:
            session = slot.session
            if session is not None and self.clock() - session.last_used >= self.policy.idle_seconds:
                await self._close(slot)

    async def close_all(self) -> None:
        for slot in list(self._slots.values()):
            self._cancel_idle(slot)
            async with slot.lock:
                await self._close(slot)

    def open_sessions(self) -> int:
        return sum(1 for slot in self._slots.values() if slot.session is not None)


async def _quit_quietly(smtp: Any) -> None:
    try:
        if getattr(smtp, "is_connected", False):
            await smtp.quit()
    except Exception as exc:  # noqa: BLE001
        logger.debug("SMTP QUIT failed: %s", type(exc).__name__)
        try:
            smtp.close()
        except Exception:  # noqa: BLE001
            pass


_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, SmtpSessionPool]" = weakref.WeakKeyDictionary()


def get_session_pool() -> SmtpSessionPool:
    loop = asyncio.get_running_loop()
    pool = _pools.get(loop)
    if pool is None:
        pool = _pools[loop] = SmtpSessionPool()
    return pool


def reset_session_pools() -> None:
    """Forget every pool (tests; a changed policy takes effect on the next send)."""
    _pools.clear()
