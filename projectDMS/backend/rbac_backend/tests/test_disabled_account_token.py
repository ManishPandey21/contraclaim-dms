"""A disabled account is refused on every request, not only at sign-in."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from rbac_backend.core import security
from rbac_backend.core.security import create_access_token, get_current_user, principal_from_access_token

EMAIL = "seed-admin@example.com"


class _Users:
    def __init__(self, doc):
        self.doc = doc

    async def find_one(self, query, *args, **kwargs):
        return self.doc if all(self.doc.get(key) == value for key, value in query.items()) else None


class _Roles:
    def find(self, *args, **kwargs):
        async def _rows():
            return
            yield  # pragma: no cover

        return _rows()

    async def find_one(self, *args, **kwargs):
        return None


def _db(**user):
    doc = {"_id": "user-1", "email": EMAIL, "username": "seed", "roles": ["superadmin"], **user}
    return SimpleNamespace(users=_Users(doc), roles=_Roles())


@pytest.fixture(autouse=True)
def _no_session_store(monkeypatch):
    from rbac_backend.services import runtime_state

    monkeypatch.setattr(runtime_state, "get_runtime_state", lambda: SimpleNamespace(redis_url=None))

    async def _same(db, user):
        return user

    monkeypatch.setattr(security, "_without_revoked_roles", _same)


def _token() -> str:
    return create_access_token({"sub": EMAIL})


def test_an_enabled_account_authenticates_with_its_token():
    principal = asyncio.run(principal_from_access_token(_token(), _db()))
    assert principal is not None and principal.email == EMAIL


def test_a_token_issued_before_the_account_was_disabled_no_longer_authenticates():
    token = _token()
    assert asyncio.run(principal_from_access_token(token, _db())) is not None
    assert asyncio.run(principal_from_access_token(token, _db(disabled=True))) is None


def test_a_request_from_a_disabled_account_is_answered_401(monkeypatch):
    monkeypatch.setattr(security.settings, "ALLOW_DEV_HEADERS", False, raising=False)
    request = SimpleNamespace(headers={"authorization": f"Bearer {_token()}"}, cookies={})
    with pytest.raises(HTTPException) as refused:
        asyncio.run(get_current_user(request, _db(disabled=True)))
    assert refused.value.status_code == 401
