"""Only a Super Admin can make an account ContraClaim staff, through the users API.

Before this change `POST /api/users` dropped `account_type` (the payload model
ignored it) and `PUT /api/users/{id}` dropped it in validation, so no staff
account could be created from the application at all, and the Letter Bench
pilot had nobody it could admit. Staff reach client organisations through
expert allocations, so the field is a privilege: a tenant administrator who
could set it would be minting accounts that are eligible for allocation.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from rbac_backend.models.user import UserUpdate
from rbac_backend.routers.users import (
    UserController,
    UserCreatePayload,
    _require_super_admin_for_account_type,
    _validated_account_type,
)
from rbac_backend.utils.error_handler import UserError


def _actor(roles):
    return SimpleNamespace(id="actor-1", roles=roles, organization_id=None, organizations=[], projects=[])


def _payload(**fields) -> UserCreatePayload:
    return UserCreatePayload(
        **{
            "username": "s.mandal",
            "email": "s.mandal@example.com",
            "first_name": "S",
            "last_name": "Mandal",
            "password": "Str0ng!Passphrase-2026",
            "roles": ["Letter Drafter - System"],
            **fields,
        }
    )


def _validated_create(**fields):
    controller = UserController.__new__(UserController)
    return asyncio.run(controller._validate_user_input(_payload(**fields)))


def test_the_create_payload_carries_the_account_type_to_the_stored_user() -> None:
    created = _validated_create(account_type="contraclaim_staff")
    assert created.account_type == "contraclaim_staff"
    # It must survive the `exclude_unset` dump the service stores.
    assert created.model_dump(exclude_unset=True)["account_type"] == "contraclaim_staff"


def test_an_account_is_a_client_user_unless_the_caller_says_otherwise() -> None:
    assert _validated_create().account_type == "client_user"
    assert _validated_create(account_type="  ").account_type == "client_user"


@pytest.mark.parametrize("value", ["system_service", "superadmin", "staff"])
def test_an_unknown_or_unassignable_account_type_is_refused(value) -> None:
    with pytest.raises(UserError) as exc:
        _validated_create(account_type=value)
    assert exc.value.http_status == 400


@pytest.mark.parametrize("actor_role", ["orgadmin", "projectadmin"])
def test_a_tenant_admin_cannot_create_a_staff_account(actor_role) -> None:
    with pytest.raises(UserError) as exc:
        _require_super_admin_for_account_type(_actor([actor_role]), "contraclaim_staff")
    assert exc.value.http_status == 403


@pytest.mark.parametrize("actor_role", ["orgadmin", "projectadmin"])
def test_a_tenant_admin_still_creates_client_users(actor_role) -> None:
    _require_super_admin_for_account_type(_actor([actor_role]), "client_user")
    _require_super_admin_for_account_type(_actor([actor_role]), None)


def test_a_super_admin_can_create_a_staff_account() -> None:
    _require_super_admin_for_account_type(_actor(["superadmin"]), "contraclaim_staff")


@pytest.mark.parametrize(
    ("existing", "requested"),
    [("client_user", "contraclaim_staff"), ("contraclaim_staff", "client_user"), (None, "contraclaim_staff")],
)
def test_a_tenant_admin_cannot_change_what_an_account_is(existing, requested) -> None:
    with pytest.raises(UserError) as exc:
        _require_super_admin_for_account_type(_actor(["orgadmin"]), requested, existing)
    assert exc.value.http_status == 403


def test_a_tenant_admin_may_resend_the_type_an_account_already_has() -> None:
    _require_super_admin_for_account_type(_actor(["orgadmin"]), "client_user", "client_user")
    _require_super_admin_for_account_type(_actor(["orgadmin"]), "client_user", None)


def test_an_update_keeps_the_account_type_only_when_it_was_sent() -> None:
    controller = UserController.__new__(UserController)
    existing = SimpleNamespace(account_type="client_user")

    sent = asyncio.run(controller._validate_user_update(UserUpdate(account_type="contraclaim_staff"), existing))
    assert sent.account_type == "contraclaim_staff"
    assert "account_type" in sent.model_dump(exclude_unset=True)

    not_sent = asyncio.run(controller._validate_user_update(UserUpdate(first_name="Sam"), existing))
    assert "account_type" not in not_sent.model_dump(exclude_unset=True)


def test_an_update_refuses_an_unassignable_account_type() -> None:
    controller = UserController.__new__(UserController)
    with pytest.raises(UserError) as exc:
        asyncio.run(
            controller._validate_user_update(
                UserUpdate(account_type="system_service"), SimpleNamespace(account_type="client_user")
            )
        )
    assert exc.value.http_status == 400


def test_the_helper_normalises_spelling() -> None:
    assert _validated_account_type(" ContraClaim_Staff ") == "contraclaim_staff"
    assert _validated_account_type(None) is None


def test_a_new_users_email_is_stored_the_way_sign_in_looks_it_up() -> None:
    """Sign-in lowercases the typed address and matches exactly; found in production
    on 2026-12-17, where a capitalised address would have made an unusable account."""
    from rbac_backend.models.auth_models import _validate_email as sign_in_email

    created = _validated_create(email="Contractexpert@Contraclaim.com")
    assert created.email == "contractexpert@contraclaim.com"
    assert created.email == sign_in_email("Contractexpert@Contraclaim.com")


def test_an_updated_email_is_lowercased_too() -> None:
    controller = UserController.__new__(UserController)
    updated = asyncio.run(
        controller._validate_user_update(UserUpdate(email="S.Mandal@Example.com"), SimpleNamespace())
    )
    assert updated.email == "s.mandal@example.com"


# --------------------------------------------------------------------------- #
# The account type survives the read the Users API and its guard are built on
# --------------------------------------------------------------------------- #
def _stored_user(**fields):
    from rbac_backend.services.user_service import UserService

    doc = {"_id": "6b24266ba198e392cc04b6eb", "email": "s.mandal@example.com", "username": "s.mandal",
           "roles": ["6b23bf0c273ba417a00681ad"], "organization_id": None, "projects": [], **fields}
    return UserService.__new__(UserService)._to_light_user(doc)


def test_a_stored_staff_account_is_read_back_as_staff() -> None:
    assert _stored_user(account_type="contraclaim_staff").account_type == "contraclaim_staff"


@pytest.mark.parametrize("fields", [{}, {"account_type": None}, {"account_type": ""}])
def test_an_account_stored_without_a_type_is_read_back_as_a_client_user(fields) -> None:
    assert _stored_user(**fields).account_type == "client_user"


def test_the_users_api_reports_the_stored_account_type() -> None:
    controller = UserController.__new__(UserController)
    response = asyncio.run(
        controller._build_user_response(_stored_user(account_type="contraclaim_staff", first_name="S", last_name="Mandal"))
    )
    assert response.account_type == "contraclaim_staff"


def test_a_tenant_admin_cannot_turn_a_stored_staff_account_into_a_client_user() -> None:
    existing = _stored_user(account_type="contraclaim_staff")
    with pytest.raises(UserError) as exc:
        _require_super_admin_for_account_type(
            _actor(["orgadmin"]), "client_user", getattr(existing, "account_type", None)
        )
    assert exc.value.http_status == 403
