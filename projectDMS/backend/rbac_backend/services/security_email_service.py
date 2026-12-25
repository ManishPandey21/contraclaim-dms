"""Emails that tell a person about a security event on their own account.

A password changed or reset, every session ended by an administrator, a
session ended because its token was presented twice. The person learns of it
even when someone else was at the keyboard.

Off unless ``AUTH_SECURITY_EMAILS_ENABLED`` is set. The message never carries
a token, a password, a link that signs anybody in, or the address the request
came from. Sending is best effort and happens after the event is complete: a
mail server that cannot be reached never fails or delays the change itself.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Dict, Optional, Set

from ..core.config import settings
from .smtp_settings_service import DeliveryResult

logger = logging.getLogger(__name__)

PASSWORD_CHANGED = "password_changed"
PASSWORD_RESET_BY_ADMINISTRATOR = "password_reset_by_administrator"
SIGNED_OUT_BY_ADMINISTRATOR = "signed_out_by_administrator"
SESSION_ENDED_FOR_SECURITY = "session_ended_for_security"

_ADVICE = (
    "If this was you, or you asked for it, there is nothing more to do. "
    "If you did not expect it, tell your ContraClaim administrator straight away."
)

#: event -> (subject, what happened)
_MESSAGES: Dict[str, tuple[str, str]] = {
    PASSWORD_CHANGED: (
        "Your ContraClaim password was changed",
        "The password of your ContraClaim account was changed. "
        "Every other browser that was signed in to the account has been signed out.",
    ),
    PASSWORD_RESET_BY_ADMINISTRATOR: (
        "Your ContraClaim password was reset",
        "An administrator set a new password for your ContraClaim account. "
        "You have been signed out everywhere and sign in again with the new password.",
    ),
    SIGNED_OUT_BY_ADMINISTRATOR: (
        "You were signed out of ContraClaim",
        "An administrator signed your ContraClaim account out of every browser. "
        "Your password has not changed; sign in again to carry on.",
    ),
    SESSION_ENDED_FOR_SECURITY: (
        "A ContraClaim session was ended for your security",
        "One of your ContraClaim sessions was ended because its sign-in was presented "
        "twice, which can mean that somebody else holds a copy of it. That session is "
        "signed out. Sign in again, and change your password if you did not expect this.",
    ),
}

EVENTS = frozenset(_MESSAGES)

_pending: Set["asyncio.Task[Any]"] = set()


def enabled() -> bool:
    return bool(getattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", False))


def build_message(event: str, *, to_email: str, display_name: Optional[str], at: datetime) -> EmailMessage:
    subject, happened = _MESSAGES[event]
    when = at.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    lines = [greeting, "", happened, "", f"When: {when}", "", _ADVICE, "", "ContraClaim"]
    message = EmailMessage()
    message["Subject"] = subject
    message["To"] = to_email
    message["From"] = settings.SMTP_FROM_EMAIL or "noreply@contraclaim.com"
    message.set_content("\n".join(lines))
    paragraphs = "".join(f"<p>{html.escape(line)}</p>" for line in lines if line)
    message.add_alternative(f"<html><body>{paragraphs}</body></html>", subtype="html")
    return message


async def send_security_email(db: Any, user_id: Any, event: str, *, at: Optional[datetime] = None) -> bool:
    """Send one notice to the account's own address. True only when the server accepted it."""
    if event not in _MESSAGES:
        raise ValueError(f"Unknown security event: {event}")
    if not enabled():
        return False
    try:
        from bson import ObjectId

        from .email_service import EmailService

        key: Any = user_id
        if not isinstance(user_id, ObjectId) and ObjectId.is_valid(str(user_id)):
            key = ObjectId(str(user_id))
        user = await db.users.find_one({"_id": key}, {"email": 1, "full_name": 1, "name": 1})
        to_email = str((user or {}).get("email") or "").strip()
        if not to_email:
            logger.warning("Security notice %s not sent: user %s has no address", event, user_id)
            return False
        message = build_message(
            event,
            to_email=to_email,
            display_name=(user or {}).get("full_name") or (user or {}).get("name"),
            at=at or datetime.now(timezone.utc),
        )
        result = await EmailService(db)._deliver(message)
        if result is DeliveryResult.SENT:
            logger.info("Security notice %s sent to user %s", event, user_id)
            return True
        logger.warning("Security notice %s for user %s was not sent: %s", event, user_id, result.value)
        return False
    except Exception:  # noqa: BLE001 - a notice must never undo the event it reports
        logger.exception("Security notice %s for user %s failed", event, user_id)
        return False


def notify(db: Any, user_id: Any, event: str) -> None:
    """Send the notice in the background; returns at once. Does nothing while switched off."""
    if event not in _MESSAGES:
        raise ValueError(f"Unknown security event: {event}")
    if not enabled():
        return
    try:
        task = asyncio.get_running_loop().create_task(send_security_email(db, user_id, event))
    except RuntimeError:
        logger.warning("Security notice %s for user %s not sent: no running loop", event, user_id)
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def wait_for_pending() -> None:
    """Let notices already started finish (shutdown, tests)."""
    if _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)
