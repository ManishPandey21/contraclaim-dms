"""A password re-check proves one thing: this person, in this session, for this action, just now.

Each test takes one of those four away and expects the gate to refuse.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException

from rbac_backend.core.config import Settings, settings
from rbac_backend.core.security import get_password_hash
from rbac_backend.services import step_up_service
from rbac_backend.services.step_up_service import StepUpService, require_step_up
from rbac_backend.utils.rate_limiter import RateLimiter

ACTION = "users.delete"
USER = SimpleNamespace(id="user-1", email="pat@example.com", credential_version=1)


def _forged(**claims) -> str:
    """A token signed with the real key, carrying claims the service would not mint."""
    now = int(time.time())
    payload = {"sub": USER.id, "typ": "step_up", "action": ACTION, "cred_v": 1, "iat": now, "exp": now + 300}
    payload.update(claims)
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def _gate(token: str, *, action: str = ACTION, session_id=None, user=USER) -> None:
    request = SimpleNamespace(
        headers={"x-step-up-token": token}, state=SimpleNamespace(auth_session_id=session_id)
    )
    asyncio.run(require_step_up(request, user, action=action))


def _refused(token: str, **kwargs) -> None:
    with pytest.raises(HTTPException) as exc:
        _gate(token, **kwargs)
    assert exc.value.status_code == 403


def _token(**kwargs) -> str:
    return StepUpService().create_token(user_id=USER.id, action=ACTION, credential_version=1, **kwargs)


# --- for this action -------------------------------------------------------
def test_a_token_opens_the_action_it_names_and_no_other() -> None:
    _gate(_token())
    _refused(_token(), action="organizations.delete")


@pytest.mark.parametrize("action", ["*", "", "  "])
def test_no_token_can_be_issued_for_any_action(action) -> None:
    with pytest.raises(HTTPException) as exc:
        StepUpService().create_token(user_id=USER.id, action=action, credential_version=1)
    assert exc.value.status_code == 422


def test_a_wildcard_token_is_refused_at_every_gate() -> None:
    wildcard = _forged(action="*")
    for action in (ACTION, "organizations.delete", "platform.role.manage", "*"):
        _refused(wildcard, action=action)


def test_the_request_must_name_its_action() -> None:
    from rbac_backend.routers.auth import StepUpRequest

    with pytest.raises(ValueError):
        StepUpRequest(password="secret")
    assert StepUpRequest(password="secret", action=ACTION).action == ACTION


# --- just now --------------------------------------------------------------
def test_a_token_lasts_five_minutes_by_default() -> None:
    assert Settings.model_fields["AUTH_STEP_UP_TTL_SECONDS"].default == 300
    claims = jwt.decode(_token(), settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    assert claims["exp"] - claims["iat"] == 300


def test_an_expired_token_is_refused() -> None:
    now = int(time.time())
    _refused(_forged(iat=now - 400, exp=now - 100))


def test_a_token_with_a_longer_life_than_is_granted_is_refused() -> None:
    now = int(time.time())
    _refused(_forged(iat=now, exp=now + 600))  # what the earlier ten-minute tokens look like


def test_the_lifetime_follows_the_setting(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_STEP_UP_TTL_SECONDS", 120)
    claims = jwt.decode(_token(), settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    assert claims["exp"] - claims["iat"] == 120


def test_production_refuses_a_long_lifetime() -> None:
    from rbac_backend.tests.test_auth_session_basics import _production_errors

    assert "AUTH_STEP_UP_TTL_SECONDS" in _production_errors(AUTH_STEP_UP_TTL_SECONDS=3600)
    assert "AUTH_STEP_UP_TTL_SECONDS" not in _production_errors()


# --- in this session -------------------------------------------------------
def test_a_token_issued_in_one_session_is_refused_in_another() -> None:
    token = _token(session_id="session-A")
    _gate(token, session_id="session-A")
    _refused(token, session_id="session-B")
    _refused(token, session_id=None)  # nor outside any session


def test_inside_a_session_a_token_that_names_no_session_is_refused() -> None:
    _refused(_token(), session_id="session-A")


# --- this person -----------------------------------------------------------
def test_a_token_for_one_person_or_an_earlier_password_is_refused() -> None:
    _refused(_token(), user=SimpleNamespace(id="user-2", credential_version=1))
    _refused(_token(), user=SimpleNamespace(id=USER.id, credential_version=2))


class _Users:
    def __init__(self) -> None:
        self.document = {"_id": USER.id, "email": USER.email, "hashed_password": get_password_hash("right"),
                         "credential_version": 1}

    async def find_one(self, query):
        return self.document


class _Audit:
    def __init__(self) -> None:
        self.events = []

    async def emit(self, **event):
        self.events.append(event)


def _service():
    service = StepUpService(SimpleNamespace(users=_Users()))
    service.audit_service = _Audit()
    return service


def test_password_attempts_are_limited_whether_right_or_wrong() -> None:
    RateLimiter._shared_buckets.clear()
    service = _service()
    limit = step_up_service.STEP_UP_ATTEMPT_LIMIT[0]

    async def attempt(password: str) -> int:
        try:
            await service.issue_after_password(current_user=USER, password=password, action=ACTION)
            return 200
        except HTTPException as exc:
            return exc.status_code
        except Exception as exc:  # the rate limiter's own error type
            return getattr(exc, "http_status", None) or getattr(exc, "status_code", 429)

    async def run() -> list[int]:
        return [await attempt("wrong") for _ in range(limit)] + [await attempt("right"), await attempt("wrong")]

    results = asyncio.run(run())
    RateLimiter._shared_buckets.clear()
    assert results[:limit] == [403] * limit
    assert results[limit:] == [429, 429], results
    assert not any("wrong" in str(event) or "right" in str(event) for event in service.audit_service.events)


def test_the_issued_token_is_bound_to_the_session_it_was_proven_in() -> None:
    RateLimiter._shared_buckets.clear()

    async def issue() -> str:
        return await _service().issue_after_password(
            current_user=USER, password="right", action=ACTION, session_id="session-A"
        )

    token = asyncio.run(issue())
    RateLimiter._shared_buckets.clear()
    _gate(token, session_id="session-A")
    _refused(token, session_id="session-B")
