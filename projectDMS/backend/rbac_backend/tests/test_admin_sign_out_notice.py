"""An administrator ending a person's sessions: the person is told."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from bson import ObjectId

from rbac_backend.core.config import settings
from rbac_backend.routers import users as users_router
from rbac_backend.services import security_email_service as notices

TARGET = str(ObjectId())


class _Controller:
    def __init__(self, target_exists: bool = True) -> None:
        self.revoked = []
        outer = self

        class _UserService:
            db = object()

            async def get_user_by_id(self, user_id):
                return SimpleNamespace(id=user_id) if target_exists else None

        class _Authz:
            async def check_user_access(self, *args):
                return None

        class _Authentication:
            async def revoke_all_sessions(self, user_id):
                outer.revoked.append(user_id)

        class _Audit:
            async def log_user_updated(self, *args, **kwargs):
                return None

        self.user_service = _UserService()
        self.auth_service = _Authz()
        self.authentication_service = _Authentication()
        self.audit_logger = _Audit()


def _wire(monkeypatch):
    sent = []

    async def _proved(request, current_user, action):
        return None

    async def _ended(db, user_id, reason, **kwargs):
        return 2

    monkeypatch.setattr(users_router, "require_step_up", _proved)
    monkeypatch.setattr(users_router, "end_user_sessions", _ended)
    monkeypatch.setattr(users_router.security_email_service, "notify", lambda db, user_id, event: sent.append((user_id, event)))
    return sent


async def _call(controller):
    route = getattr(users_router.end_all_sessions_of_user, "__wrapped__", users_router.end_all_sessions_of_user)
    return await route(
        TARGET, request=SimpleNamespace(), controller=controller, current_user=SimpleNamespace(id="admin-1"), _=None
    )


async def test_the_person_is_told_after_their_sessions_are_ended(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", True)
    sent = _wire(monkeypatch)
    controller = _Controller()

    body = await _call(controller)

    assert body == {"message": "All sessions ended", "ended": 2}
    assert controller.revoked == [TARGET]
    assert sent == [(TARGET, notices.SIGNED_OUT_BY_ADMINISTRATOR)]


async def test_nobody_is_told_when_the_account_does_not_exist(monkeypatch) -> None:
    sent = _wire(monkeypatch)
    with pytest.raises(Exception):
        await _call(_Controller(target_exists=False))
    assert sent == []
