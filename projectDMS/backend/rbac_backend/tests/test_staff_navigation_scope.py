"""The navbar lists of a ContraClaim Staff account come from its live allocations only."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

from rbac_backend.models.rbac_monetization import AccountType
from rbac_backend.routers import rbac_monetization
from rbac_backend.services import scope_service
from rbac_backend.services.scope_service import ScopeService


def _matches(document: Dict[str, Any], query: Dict[str, Any]) -> bool:
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(document, clause) for clause in expected):
                return False
            continue
        value = document.get(key)
        if isinstance(expected, dict):
            if "$in" in expected and value not in expected["$in"]:
                return False
            if "$ne" in expected and value == expected["$ne"]:
                return False
        elif value != expected:
            return False
    return True


class _Cursor:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    async def to_list(self, length=None) -> List[Dict[str, Any]]:
        return list(self._rows)


class _Collection:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows

    def find(self, query: Dict[str, Any]) -> _Cursor:
        return _Cursor([row for row in self.rows if _matches(row, query)])


def _db() -> SimpleNamespace:
    return SimpleNamespace(
        organizations=_Collection(
            [
                {"_id": "org-a", "name": "Aurora"},
                {"_id": "org-b", "name": "Borealis"},
                {"_id": "org-c", "name": "Cirrus"},
                {"_id": "org-off", "name": "Dormant", "is_active": False},
            ]
        ),
        projects=_Collection(
            [
                {"_id": "a-1", "name": "Metro 01", "organization_id": "org-a"},
                {"_id": "a-2", "name": "Metro 02", "organization_id": "org-a"},
                {"_id": "a-old", "name": "Closed", "organization_id": "org-a", "is_active": False},
                {"_id": "b-1", "name": "Depot", "organization_id": "org-b"},
                {"_id": "b-2", "name": "Viaduct", "organization_id": "org-b"},
                {"_id": "c-1", "name": "Tunnel", "organization_id": "org-c"},
                {"_id": "off-1", "name": "Shelved", "organization_id": "org-off"},
            ]
        ),
    )


def _staff() -> SimpleNamespace:
    return SimpleNamespace(
        id="staff-1", roles=["letter drafter - system"], account_type=AccountType.CONTRACLAIM_STAFF.value
    )


def _scope(allocations: List[Dict[str, Any]]) -> ScopeService:
    scope = ScopeService(_db())

    async def _allocations(user, **_kwargs):
        return allocations

    scope.active_expert_allocations = _allocations  # type: ignore[method-assign]
    return scope


def _ids(rows: List[Dict[str, str]]) -> List[str]:
    return [row["_id"] for row in rows]


async def test_a_project_allocation_offers_that_project_and_its_organisation_only() -> None:
    scope = _scope([{"organization_id": "org-a", "project_id": "a-1"}])

    result = await scope.staff_navigation_scope(_staff())

    assert result["organizations"] == [{"_id": "org-a", "name": "Aurora"}]
    assert result["projects"] == [{"_id": "a-1", "name": "Metro 01", "organization_id": "org-a"}]


async def test_an_organisation_allocation_offers_its_active_projects() -> None:
    scope = _scope([{"organization_id": "org-b", "project_id": None}])

    result = await scope.staff_navigation_scope(_staff())

    assert _ids(result["organizations"]) == ["org-b"]
    assert _ids(result["projects"]) == ["b-1", "b-2"]


async def test_allocations_combine_without_reaching_an_unallocated_organisation() -> None:
    scope = _scope(
        [
            {"organization_id": "org-a", "project_id": "a-2"},
            {"organization_id": "org-b", "project_id": ""},
        ]
    )

    result = await scope.staff_navigation_scope(_staff())

    assert _ids(result["organizations"]) == ["org-a", "org-b"]
    assert _ids(result["projects"]) == ["b-1", "a-2", "b-2"]
    assert "org-c" not in _ids(result["organizations"])
    assert "c-1" not in _ids(result["projects"])


async def test_project_allocations_in_different_organisations_are_all_offered_and_nothing_else() -> None:
    scope = _scope(
        [
            {"organization_id": "org-a", "project_id": "a-1"},
            {"organization_id": "org-a", "project_id": "a-2"},
            {"organization_id": "org-b", "project_id": "b-2"},
        ]
    )

    result = await scope.staff_navigation_scope(_staff())

    assert _ids(result["organizations"]) == ["org-a", "org-b"]
    assert result["projects"] == [
        {"_id": "a-1", "name": "Metro 01", "organization_id": "org-a"},
        {"_id": "a-2", "name": "Metro 02", "organization_id": "org-a"},
        {"_id": "b-2", "name": "Viaduct", "organization_id": "org-b"},
    ]
    # org-b is allocated for one project only: its other project stays out.
    assert "b-1" not in _ids(result["projects"])


async def test_a_project_named_under_the_wrong_organisation_is_not_offered() -> None:
    # The allocation says org-a but the project belongs to org-c.
    scope = _scope([{"organization_id": "org-a", "project_id": "c-1"}])

    result = await scope.staff_navigation_scope(_staff())

    assert _ids(result["organizations"]) == ["org-a"]
    assert result["projects"] == []


async def test_deactivated_organisations_and_projects_are_not_offered() -> None:
    scope = _scope(
        [
            {"organization_id": "org-off", "project_id": None},
            {"organization_id": "org-a", "project_id": "a-old"},
        ]
    )

    result = await scope.staff_navigation_scope(_staff())

    assert _ids(result["organizations"]) == ["org-a"]
    assert result["projects"] == []


async def test_an_allocation_without_an_organisation_offers_nothing() -> None:
    scope = _scope([{"organization_id": "", "project_id": "a-1"}])

    assert await scope.staff_navigation_scope(_staff()) == {"organizations": [], "projects": []}


async def test_a_staff_account_with_no_live_allocation_gets_empty_lists() -> None:
    assert await _scope([]).staff_navigation_scope(_staff()) == {"organizations": [], "projects": []}


async def test_a_client_account_gets_empty_lists_and_its_allocations_are_never_read() -> None:
    scope = ScopeService(_db())

    async def _must_not_run(user, **_kwargs):
        raise AssertionError("allocations must not be read for a client account")

    scope.active_expert_allocations = _must_not_run  # type: ignore[method-assign]
    client = SimpleNamespace(
        id="user-1", roles=["orgadmin"], account_type=AccountType.CLIENT_USER.value, organization_id="org-a"
    )

    assert await scope.staff_navigation_scope(client) == {"organizations": [], "projects": []}


async def test_the_route_answers_for_the_caller_through_the_real_service(monkeypatch) -> None:
    db = _db()
    db.expert_allocations = _Collection(
        [
            {"expert_user_id": "staff-1", "status": "active", "organization_id": "org-a", "project_id": "a-1"},
            {"expert_user_id": "staff-1", "status": "revoked", "organization_id": "org-b", "project_id": None},
            {"expert_user_id": "someone-else", "status": "active", "organization_id": "org-c", "project_id": None},
        ]
    )

    async def _get_database():
        return db

    async def _live_allocations(self, user, **_kwargs):
        return [
            row
            for row in db.expert_allocations.rows
            if row["expert_user_id"] == str(user.id) and row["status"] == "active"
        ]

    monkeypatch.setattr(scope_service, "get_database", _get_database)
    monkeypatch.setattr(ScopeService, "active_expert_allocations", _live_allocations)

    result = await rbac_monetization.my_navigation_scope(current_user=_staff())

    assert _ids(result["organizations"]) == ["org-a"]
    assert _ids(result["projects"]) == ["a-1"]
