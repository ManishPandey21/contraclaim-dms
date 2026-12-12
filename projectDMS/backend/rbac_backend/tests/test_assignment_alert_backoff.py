"""SMTP delivery results, circuit breaker (process-local fallback) and metrics.

Production evidence (2026-11-29): with the mail credential rejected, the
30-second assignment scanner retried one alert on every pass, about 2,880
failed SMTP logins a day for months, logged only as warnings. The scanner and
the shared (MongoDB) circuit are exercised against a real database in
``integration/test_assignment_alerts_mongo.py``; these tests pin the delivery
layer without one.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from rbac_backend.services import smtp_circuit, smtp_settings_service
from rbac_backend.services.observability import observability_registry
from rbac_backend.services.smtp_settings_service import (
    DeliveryResult,
    SmtpRuntimeConfig,
    SmtpSettingsService,
    classify_smtp_error,
)

PASSWORD = "app-password-must-never-appear"


class _SMTPAuthenticationError(Exception):
    pass


class _SMTPRecipientsRefused(Exception):
    def __init__(self, codes):
        super().__init__("refused")
        self.recipients = [type("R", (), {"code": c})() for c in codes]


class _SMTPResponseException(Exception):
    def __init__(self, code):
        super().__init__("response")
        self.code = code


def _smtp_module(*, login_error=None, send_error=None, quit_error=None):
    class FakeSMTP:
        connects = 0
        sent = 0

        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

        async def connect(self):
            type(self).connects += 1

        async def login(self, username, password):
            if login_error is not None:
                raise login_error

        async def send_message(self, message):
            if send_error is not None:
                raise send_error
            type(self).sent += 1

        async def quit(self):
            if quit_error is not None:
                raise quit_error

    return type("aiosmtplib", (), {"SMTP": FakeSMTP, "SMTPAuthenticationError": _SMTPAuthenticationError})


def _config(username: str = "sender@example.test", password: str = PASSWORD) -> SmtpRuntimeConfig:
    return SmtpRuntimeConfig(source="env", host="smtp.example.test", port=587, username=username,
                             password=password, sender_email=username, sender_name=None, encryption="starttls")


def _message() -> EmailMessage:
    message = EmailMessage()
    message["To"] = "someone@example.com"
    message.set_content("x")
    return message


@pytest.fixture(autouse=True)
def _fresh_circuits(monkeypatch):
    monkeypatch.setattr(smtp_circuit, "_local", {})


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
def test_results_that_consume_a_retry_attempt() -> None:
    consuming = {r for r in DeliveryResult if r.consumes_attempt}
    # UNCERTAIN (review A1): the connection dropped after the body may have
    # been accepted; a resend risks a duplicate, so it is charged.
    assert consuming == {DeliveryResult.TRANSIENT_FAILURE, DeliveryResult.PERMANENT_FAILURE, DeliveryResult.UNCERTAIN}
    assert not DeliveryResult.CIRCUIT_OPEN.attempted and not DeliveryResult.CONFIGURATION_UNAVAILABLE.attempted


def test_classification(monkeypatch) -> None:
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", _smtp_module())
    assert classify_smtp_error(_SMTPAuthenticationError(), "login") is DeliveryResult.AUTHENTICATION_FAILURE
    # Gmail drops the connection at AUTH instead of answering 535
    assert classify_smtp_error(ConnectionError("Unexpected EOF received"), "login") is DeliveryResult.AUTHENTICATION_FAILURE
    assert classify_smtp_error(ConnectionError("reset"), "connect") is DeliveryResult.TRANSIENT_FAILURE
    assert classify_smtp_error(_SMTPRecipientsRefused([550, 553]), "send") is DeliveryResult.PERMANENT_FAILURE
    assert classify_smtp_error(_SMTPRecipientsRefused([550, 451]), "send") is DeliveryResult.TRANSIENT_FAILURE
    assert classify_smtp_error(_SMTPResponseException(452), "send") is DeliveryResult.TRANSIENT_FAILURE
    assert classify_smtp_error(_SMTPResponseException(554), "send") is DeliveryResult.PERMANENT_FAILURE


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #
async def test_a_quit_failure_after_acceptance_is_still_a_delivery(monkeypatch) -> None:
    module = _smtp_module(quit_error=ConnectionError("connection reset during QUIT"))
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", module)
    service = SmtpSettingsService(None)
    assert await service.deliver(_message(), _config()) is DeliveryResult.SENT
    assert await service.send_message(_message(), _config()) is True  # compatibility wrapper
    assert module.SMTP.sent == 2


async def test_no_configuration_is_reported_without_a_connection(monkeypatch) -> None:
    module = _smtp_module()
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", module)
    assert await SmtpSettingsService(None).deliver(_message(), None) is DeliveryResult.CONFIGURATION_UNAVAILABLE
    assert module.SMTP.connects == 0


async def test_rejected_credentials_open_the_circuit_and_stop_connecting(monkeypatch) -> None:
    module = _smtp_module(login_error=ConnectionError("Unexpected EOF received"))
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", module)
    service = SmtpSettingsService(None)
    threshold = smtp_circuit.CIRCUIT_FAILURE_THRESHOLD
    results = [await service.deliver(_message(), _config()) for _ in range(threshold + 4)]
    assert results[:threshold] == [DeliveryResult.AUTHENTICATION_FAILURE] * threshold
    assert results[threshold:] == [DeliveryResult.CIRCUIT_OPEN] * 4
    assert module.SMTP.connects == threshold


async def test_after_the_cool_down_one_probe_connects(monkeypatch) -> None:
    module = _smtp_module(login_error=ConnectionError("Unexpected EOF received"))
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", module)
    service = SmtpSettingsService(None)
    for _ in range(smtp_circuit.CIRCUIT_FAILURE_THRESHOLD):
        await service.deliver(_message(), _config())
    for state in smtp_circuit._local.values():
        state["open_until"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await service.deliver(_message(), _config()) is DeliveryResult.AUTHENTICATION_FAILURE  # the probe
    assert await service.deliver(_message(), _config()) is DeliveryResult.CIRCUIT_OPEN  # re-opened
    assert module.SMTP.connects == smtp_circuit.CIRCUIT_FAILURE_THRESHOLD + 1


async def test_a_changed_credential_is_tried_at_once(monkeypatch) -> None:
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", _smtp_module(login_error=ConnectionError("EOF")))
    service = SmtpSettingsService(None)
    for _ in range(smtp_circuit.CIRCUIT_FAILURE_THRESHOLD + 1):
        await service.deliver(_message(), _config())
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", _smtp_module())
    assert await service.deliver(_message(), _config(password="new-password")) is DeliveryResult.SENT
    assert await service.deliver(_message(), _config()) is DeliveryResult.CIRCUIT_OPEN  # old credential still held


async def test_a_rejected_recipient_does_not_open_the_circuit(monkeypatch) -> None:
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", _smtp_module(send_error=_SMTPRecipientsRefused([550])))
    service = SmtpSettingsService(None)
    results = [await service.deliver(_message(), _config()) for _ in range(5)]
    assert results == [DeliveryResult.PERMANENT_FAILURE] * 5


def test_local_state_is_bounded(monkeypatch) -> None:
    circuit = smtp_circuit.SmtpCircuit(None)
    now = datetime.now(timezone.utc)
    for i in range(smtp_circuit.LOCAL_MAX_ENTRIES + 50):
        circuit._record_failure_local(f"k{i}", now + timedelta(seconds=i))
    assert len(smtp_circuit._local) <= smtp_circuit.LOCAL_MAX_ENTRIES
    circuit._record_failure_local("late", now + smtp_circuit.STATE_TTL + timedelta(days=1))
    assert len(smtp_circuit._local) == 1  # everything older than the TTL was pruned


# --------------------------------------------------------------------------- #
# Metrics and logs carry no credential material
# --------------------------------------------------------------------------- #
async def test_metrics_and_logs_never_carry_credentials(monkeypatch, caplog) -> None:
    monkeypatch.setattr(smtp_settings_service, "aiosmtplib", _smtp_module(login_error=ConnectionError("EOF")))
    caplog.set_level(logging.INFO)
    service = SmtpSettingsService(None)
    config = _config()
    for _ in range(smtp_circuit.CIRCUIT_FAILURE_THRESHOLD + 1):
        await service.deliver(_message(), config)
    key = smtp_circuit.circuit_key(config.source, config.host, config.port, config.username, config.password)
    metrics = observability_registry.render_prometheus()
    assert 'contractdms_email_deliveries_total{source="env",result="authentication_failure"}' in metrics
    assert 'contractdms_email_deliveries_total{source="env",result="circuit_open"}' in metrics
    assert 'contractdms_email_smtp_attempts_total{source="env"}' in metrics
    for secret in (PASSWORD, key, config.username):
        assert secret not in metrics
        assert secret not in caplog.text
    assert "SMTP circuit open" in caplog.text
