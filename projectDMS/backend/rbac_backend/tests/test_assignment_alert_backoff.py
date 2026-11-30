"""Assignment alerts must not retry a failing send every 30 seconds forever.

Production evidence (2026-11-29): with the mail credential rejected, the
30-second assignment scanner retried one drafter alert on every pass, about
2,880 failed SMTP logins a day for months, logged only as warnings. These tests
pin the fix: each alert backs off after a failure and gives up after a capped
number of attempts, the scanner reads only letters that still need an alert,
repeated SMTP failures open a circuit so no connection is attempted for a
while, and every outcome is counted on /metrics.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Dict, List

from bson import ObjectId

from rbac_backend.services import background_jobs, smtp_settings_service
from rbac_backend.services import email_service as email_service_module
from rbac_backend.services.observability import observability_registry
from rbac_backend.services.smtp_settings_service import SmtpRuntimeConfig, SmtpSettingsService

USER_ID = ObjectId()


class _Cursor:
    def __init__(self, docs: List[Dict[str, Any]]) -> None:
        self._docs = docs

    async def to_list(self, length=None):
        return list(self._docs)


class _Collection:
    def __init__(self, docs: List[Dict[str, Any]] | None = None) -> None:
        self.docs = docs or []
        self.filters: List[Dict[str, Any]] = []

    def find(self, filter=None, *args, **kwargs):
        self.filters.append(filter or {})
        return _Cursor(self.docs)

    async def find_one(self, filter, *args, **kwargs):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in filter.items()):
                return doc
        return None

    async def update_one(self, filter, update, *args, **kwargs):
        for doc in self.docs:
            if doc.get("_id") == filter.get("_id"):
                for key, value in update.get("$set", {}).items():
                    doc[key] = value
                for key in update.get("$unset", {}):
                    doc.pop(key, None)


class _DB:
    def __init__(self, letters: List[Dict[str, Any]], assignments: List[Dict[str, Any]] | None = None) -> None:
        self.letters = _Collection(letters)
        self.letter_draft_assignments = _Collection(assignments or [])
        self.users = _Collection([{"_id": USER_ID, "email": "drafter@example.com", "first_name": "Dee"}])


class _FakeEmailService:
    sends: List[EmailMessage] = []
    result = False

    def __init__(self, db) -> None:
        self._smtp_enabled = True
        self.from_email = "noreply@example.com"

    async def _send(self, message, config=None):
        type(self).sends.append(message)
        return type(self).result


def _letter(**extra: Any) -> Dict[str, Any]:
    return {"_id": ObjectId(), "title": "Notice", "subject": "Notice", "assigned_to": str(USER_ID), **extra}


def _use_fake_email(monkeypatch, *, result: bool) -> type:
    fake = type("FakeEmail", (_FakeEmailService,), {"sends": [], "result": result})
    monkeypatch.setattr(email_service_module, "EmailService", fake)
    return fake


# --------------------------------------------------------------------------- #
# Scanner: backoff, cap, bounded query
# --------------------------------------------------------------------------- #
async def test_a_failed_drafter_alert_is_not_retried_on_the_next_pass(monkeypatch) -> None:
    fake = _use_fake_email(monkeypatch, result=False)
    letter = _letter()
    db = _DB([letter])
    await background_jobs.scan_and_alert_assignments(db)
    await background_jobs.scan_and_alert_assignments(db)  # 30 s later in production
    assert len(fake.sends) == 1
    assert letter["drafter_alert_failures"] == 1
    assert letter["drafter_alert_for"] == str(USER_ID)
    assert letter["drafter_alert_retry_at"] > datetime.now(timezone.utc)


async def test_the_alert_is_retried_once_its_backoff_has_passed(monkeypatch) -> None:
    fake = _use_fake_email(monkeypatch, result=False)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    letter = _letter(drafter_alert_for=str(USER_ID), drafter_alert_failures=2, drafter_alert_retry_at=past)
    await background_jobs.scan_and_alert_assignments(_DB([letter]))
    assert len(fake.sends) == 1 and letter["drafter_alert_failures"] == 3
    # the wait doubles with each failure
    wait = letter["drafter_alert_retry_at"] - datetime.now(timezone.utc)
    assert timedelta(minutes=3) < wait <= timedelta(minutes=4)


async def test_the_alert_gives_up_after_the_attempt_cap(monkeypatch) -> None:
    fake = _use_fake_email(monkeypatch, result=False)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    cap = background_jobs.ALERT_MAX_ATTEMPTS
    letter = _letter(drafter_alert_for=str(USER_ID), drafter_alert_failures=cap, drafter_alert_retry_at=past)
    await background_jobs.scan_and_alert_assignments(_DB([letter]))
    assert fake.sends == []


async def test_a_reassignment_starts_a_fresh_alert(monkeypatch) -> None:
    fake = _use_fake_email(monkeypatch, result=True)
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    cap = background_jobs.ALERT_MAX_ATTEMPTS
    # the earlier assignee exhausted its attempts; the new assignee is alerted at once
    letter = _letter(drafter_alert_for="someone-else", drafter_alert_failures=cap, drafter_alert_retry_at=later)
    await background_jobs.scan_and_alert_assignments(_DB([letter]))
    assert len(fake.sends) == 1
    assert letter["last_notified_drafter"] == str(USER_ID)
    assert "drafter_alert_failures" not in letter and "drafter_alert_retry_at" not in letter


async def test_the_scanner_reads_only_letters_that_still_need_an_alert(monkeypatch) -> None:
    _use_fake_email(monkeypatch, result=True)
    db = _DB([])
    await background_jobs.scan_and_alert_assignments(db)
    query = db.letters.filters[0]
    assert query, "the scanner must not read every letter on each pass"
    assert query["assigned_to"] == {"$nin": [None, ""]}
    assert query["$expr"] == {"$ne": ["$assigned_to", "$last_notified_drafter"]}


async def test_a_failed_reviewer_alert_backs_off_too(monkeypatch) -> None:
    fake = _use_fake_email(monkeypatch, result=False)
    assignment = {"_id": ObjectId(), "status": "assigned", "reviewer_user_id": str(USER_ID), "letter_id": "L1", "run_id": "R1"}
    db = _DB([], [assignment])
    await background_jobs.scan_and_alert_assignments(db)
    await background_jobs.scan_and_alert_assignments(db)
    assert len(fake.sends) == 1 and assignment["reviewer_alert_failures"] == 1


# --------------------------------------------------------------------------- #
# SMTP circuit breaker and metrics
# --------------------------------------------------------------------------- #
class _RejectingSMTP:
    connects = 0

    def __init__(self, **kwargs) -> None:
        pass

    async def connect(self):
        type(self).connects += 1

    async def login(self, username, password):
        raise ConnectionError("Unexpected EOF received")

    async def quit(self):
        pass


def _config() -> SmtpRuntimeConfig:
    return SmtpRuntimeConfig(source="env", host="smtp.example.test", port=587, username="u@example.test",
                             password="pw", sender_email="u@example.test", sender_name=None, encryption="starttls")


def _message() -> EmailMessage:
    message = EmailMessage()
    message["To"] = "someone@example.com"
    message.set_content("x")
    return message


async def test_repeated_failures_open_the_circuit_and_stop_connecting(monkeypatch) -> None:
    smtp = type("RejectingSMTP", (_RejectingSMTP,), {"connects": 0})
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", type("M", (), {"SMTP": smtp}))
    monkeypatch.setattr(smtp_settings_service, "_circuits", {})
    service = SmtpSettingsService(None)
    threshold = smtp_settings_service.CIRCUIT_FAILURE_THRESHOLD
    for _ in range(threshold + 3):
        assert await service.send_message(_message(), _config()) is False
    assert smtp.connects == threshold  # no connection while the circuit is open
    metrics = observability_registry.render_prometheus()
    assert 'contractdms_email_sends_total{source="env",outcome="failed"}' in metrics
    assert 'contractdms_email_sends_total{source="env",outcome="circuit_open"}' in metrics


async def test_the_circuit_closes_after_its_cool_down(monkeypatch) -> None:
    smtp = type("RejectingSMTP", (_RejectingSMTP,), {"connects": 0})
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", type("M", (), {"SMTP": smtp}))
    monkeypatch.setattr(smtp_settings_service, "_circuits", {})
    service = SmtpSettingsService(None)
    for _ in range(smtp_settings_service.CIRCUIT_FAILURE_THRESHOLD):
        await service.send_message(_message(), _config())
    for circuit in smtp_settings_service._circuits.values():
        circuit.open_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    await service.send_message(_message(), _config())
    assert smtp.connects == smtp_settings_service.CIRCUIT_FAILURE_THRESHOLD + 1  # one probe after the cool-down
