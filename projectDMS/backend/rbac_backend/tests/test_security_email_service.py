"""Notices to a person about security events on their own account."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from bson import ObjectId

from rbac_backend.core.config import settings
from rbac_backend.services import security_email_service as notices
from rbac_backend.services.smtp_settings_service import DeliveryResult

USER_ID = ObjectId()
AT = datetime(2026, 12, 25, 6, 30, tzinfo=timezone.utc)


class _Users:
    def __init__(self, document):
        self.document = document

    async def find_one(self, query, projection=None):
        return self.document if self.document and query["_id"] == self.document["_id"] else None


class _Db:
    def __init__(self, document):
        self.users = _Users(document)


def _capture(monkeypatch, result=DeliveryResult.SENT):
    sent = []

    class _Mailer:
        def __init__(self, db):
            pass

        async def _deliver(self, message):
            sent.append(message)
            return result

    monkeypatch.setattr("rbac_backend.services.email_service.EmailService", _Mailer)
    return sent


def _db(email="person@example.com"):
    return _Db({"_id": USER_ID, "email": email, "full_name": "Asha Rao"})


@pytest.mark.parametrize("event", sorted(notices.EVENTS))
def test_each_notice_says_what_happened_and_carries_nothing_that_signs_anyone_in(event) -> None:
    message = notices.build_message(event, to_email="person@example.com", display_name="Asha Rao", at=AT)

    assert message["To"] == "person@example.com"
    assert "ContraClaim" in message["Subject"]
    text = message.get_body(preferencelist=("plain",)).get_content()
    assert "Hello Asha Rao," in text
    assert "25 Dec 2026, 06:30 UTC" in text
    assert "administrator" in text
    for forbidden in ("http://", "https://", "token", "cookie"):
        assert forbidden not in message.as_string().lower()


def test_a_name_cannot_inject_markup_into_the_html_part() -> None:
    message = notices.build_message(
        notices.PASSWORD_CHANGED, to_email="p@example.com", display_name="<b>x</b>", at=AT
    )
    assert "<b>x</b>" not in message.get_body(preferencelist=("html",)).get_content()


async def test_nothing_is_sent_while_the_switch_is_off(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", False)
    sent = _capture(monkeypatch)

    assert await notices.send_security_email(_db(), USER_ID, notices.PASSWORD_CHANGED) is False
    notices.notify(_db(), USER_ID, notices.PASSWORD_CHANGED)
    await notices.wait_for_pending()
    assert sent == []


async def test_the_notice_goes_to_the_accounts_own_address(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", True)
    sent = _capture(monkeypatch)

    assert await notices.send_security_email(_db(), str(USER_ID), notices.PASSWORD_RESET_BY_ADMINISTRATOR) is True
    assert [message["To"] for message in sent] == ["person@example.com"]
    assert sent[0]["Subject"] == "Your ContraClaim password was reset"


async def test_notify_returns_at_once_and_sends_in_the_background(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", True)
    sent = _capture(monkeypatch)

    notices.notify(_db(), USER_ID, notices.SIGNED_OUT_BY_ADMINISTRATOR)
    assert sent == []
    await notices.wait_for_pending()
    assert len(sent) == 1


async def test_a_mail_server_that_fails_is_reported_and_never_raises(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", True)
    _capture(monkeypatch, result=DeliveryResult.CONFIGURATION_UNAVAILABLE)
    assert await notices.send_security_email(_db(), USER_ID, notices.PASSWORD_CHANGED) is False

    class _Broken:
        def __init__(self, db):
            raise RuntimeError("mail is down")

    monkeypatch.setattr("rbac_backend.services.email_service.EmailService", _Broken)
    assert await notices.send_security_email(_db(), USER_ID, notices.PASSWORD_CHANGED) is False


async def test_an_account_without_an_address_gets_no_notice(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", True)
    sent = _capture(monkeypatch)
    assert await notices.send_security_email(_db(email=""), USER_ID, notices.PASSWORD_CHANGED) is False
    assert await notices.send_security_email(_Db(None), USER_ID, notices.PASSWORD_CHANGED) is False
    assert sent == []


async def test_an_unknown_event_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        await notices.send_security_email(_db(), USER_ID, "something_else")
    with pytest.raises(ValueError):
        notices.notify(_db(), USER_ID, "something_else")
