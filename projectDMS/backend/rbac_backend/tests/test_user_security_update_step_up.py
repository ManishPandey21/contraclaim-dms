"""Changing who can sign in, or what they may do, asks the administrator to prove it is them.

``PUT /api/users/{id}`` edits a user. Most edits are ordinary. A new password,
a different role, a different account type, a different sign-in email and
disabling or enabling the account are not: each hands someone access or takes
it away. Those need a fresh password re-check for the action
``users.security_update``; the rest do not, and repeating the values a user
already has is not a change.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi import HTTPException

from rbac_backend.models.user import UserUpdate
from rbac_backend.routers import users as users_router
from rbac_backend.routers.users import USER_SECURITY_UPDATE_ACTION, security_relevant_changes
from rbac_backend.services.step_up_service import StepUpService
from rbac_backend.tests.test_password_reset_credential_contract import (
    NEW_PASSWORD,
    OLD_PASSWORD,
    _FakeDb,
    _controller,
    _created_user,
    _stored_hash,
)
from rbac_backend.core.security import verify_password

EXISTING = SimpleNamespace(
    email="pat@example.com", roles=["user"], account_type="client_user", disabled=False
)


@pytest.mark.parametrize(
    "update, expected",
    [
        ({"first_name": "Pat", "last_name": "Lee", "username": "pat.lee"}, []),
        ({"roles": ["user"]}, []),
        ({"account_type": "client_user", "disabled": False, "is_active": True}, []),
        ({"email": "PAT@example.com"}, []),
        ({"password": "a new password"}, ["password"]),
        ({"hashed_password": "$2b$12$abc"}, ["password"]),
        ({"roles": ["orgadmin"]}, ["roles"]),
        ({"roles": []}, ["roles"]),
        ({"roles": ["user", "orgadmin"]}, ["roles"]),
        ({"account_type": "contraclaim_staff"}, ["account_type"]),
        ({"disabled": True}, ["disabled"]),
        ({"is_active": False}, ["disabled"]),
        ({"email": "someone-else@example.com"}, ["email"]),
        ({"password": "x" * 12, "roles": ["orgadmin"], "disabled": True}, ["password", "roles", "disabled"]),
    ],
)
def test_which_changes_count(update, expected) -> None:
    assert security_relevant_changes(UserUpdate(**update), EXISTING) == expected


def test_enabling_a_disabled_account_counts_too() -> None:
    disabled = SimpleNamespace(**{**vars(EXISTING), "disabled": True})
    assert security_relevant_changes(UserUpdate(disabled=False), disabled) == ["disabled"]
    assert security_relevant_changes(UserUpdate(is_active=True), disabled) == ["disabled"]


ACTOR = SimpleNamespace(id=str(ObjectId()), roles=["superadmin"], credential_version=1)


def _request(token: str | None = None):
    headers = {"x-step-up-token": token} if token else {}
    return SimpleNamespace(headers=headers, state=SimpleNamespace(auth_session_id=None))


def _proof(action: str = USER_SECURITY_UPDATE_ACTION, actor=ACTOR) -> str:
    return StepUpService().create_token(user_id=actor.id, action=action, credential_version=1)


async def _put(db, user_id, update: UserUpdate, request, written=None):
    """The route function itself, so that what it hands the controller is part of the test.

    Role names are resolved against the role catalogue, which is not the
    subject here, so that lookup answers with the names it was given.
    ``written`` collects what reaches the store, for edits the in-memory
    store cannot apply.
    """
    controller, _audit, _sessions = _controller(db)

    async def _same_roles(roles):
        return list(roles)

    async def _in_scope(*args, **kwargs):
        return None

    controller._resolve_assigned_roles = _same_roles
    controller._enforce_role_assignment_scope = _in_scope
    if written is not None:
        async def _record(target_id, update_fields):
            written.append(update_fields)
            return SimpleNamespace(id=target_id)

        controller.user_service.update_user = _record
    return await users_router.update_user(
        user_id, update, request, controller=controller, current_user=ACTOR, _=None
    )


async def _password_is(db, user_id, password: str) -> bool:
    document = await db.users.find_one({"_id": ObjectId(user_id)})
    return verify_password(password, _stored_hash(document))


@pytest.mark.parametrize(
    "update",
    [
        {"password": NEW_PASSWORD},
        {"roles": ["orgadmin"]},
        {"disabled": True},
        {"is_active": False},
    ],
    ids=["password", "roles", "disable", "deactivate"],
)
async def test_a_security_change_without_a_re_check_is_refused_and_changes_nothing(update) -> None:
    db = _FakeDb()
    user_id = await _created_user(db)
    before = await db.users.find_one({"_id": ObjectId(user_id)})

    with pytest.raises(HTTPException) as exc:
        await _put(db, user_id, UserUpdate(**update), _request())

    assert exc.value.status_code == 403
    assert "Step-up verification" in str(exc.value.detail)
    assert await db.users.find_one({"_id": ObjectId(user_id)}) == before


async def test_a_re_check_for_another_action_or_another_person_does_not_count() -> None:
    db = _FakeDb()
    user_id = await _created_user(db)
    other = SimpleNamespace(id=str(ObjectId()), credential_version=1)

    for token in (_proof("users.delete"), _proof(actor=other)):
        with pytest.raises(HTTPException) as exc:
            await _put(db, user_id, UserUpdate(password=NEW_PASSWORD), _request(token))
        assert exc.value.status_code == 403
    assert await _password_is(db, user_id, OLD_PASSWORD)


async def test_with_the_re_check_the_password_reset_goes_through() -> None:
    db = _FakeDb()
    user_id = await _created_user(db)

    await _put(db, user_id, UserUpdate(password=NEW_PASSWORD), _request(_proof()))

    assert await _password_is(db, user_id, NEW_PASSWORD)


async def test_an_ordinary_edit_needs_no_re_check() -> None:
    db = _FakeDb()
    user_id = await _created_user(db)
    written: list = []

    await _put(db, user_id, UserUpdate(first_name="Renamed", roles=["user"]), _request(), written)

    assert len(written) == 1, "the edit did not reach the store"


async def test_a_role_change_with_the_re_check_reaches_the_store() -> None:
    db = _FakeDb()
    user_id = await _created_user(db)
    written: list = []

    await _put(db, user_id, UserUpdate(roles=["orgadmin"]), _request(_proof()), written)

    assert len(written) == 1
