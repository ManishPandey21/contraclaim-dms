"""A ContraClaim Staff account may select, and list documents of, its allocated projects only."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from rbac_backend.core import tenant_context
from rbac_backend.core.tenant_context import TenantContextError, resolve_active_scope
from rbac_backend.models.rbac_monetization import AccountType
from rbac_backend.services import authorization_service as authorization_module
from rbac_backend.services.authorization_service import AuthorizationService
from rbac_backend.services.scope_service import ScopeService
from rbac_backend.utils.error_handler import AuthorizationError

PROJECTS = {
    "a-1": {"_id": "a-1", "organization_id": "org-a"},
    "a-2": {"_id": "a-2", "organization_id": "org-a"},
    "b-1": {"_id": "b-1", "organization_id": "org-b"},
}


class _Projects:
    async def find_one(self, query: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        for candidate in query["_id"]["$in"]:
            if candidate in PROJECTS:
                return PROJECTS[candidate]
        return None


def _db() -> SimpleNamespace:
    return SimpleNamespace(projects=_Projects())


def _staff() -> SimpleNamespace:
    return SimpleNamespace(
        id="staff-1",
        roles=["letter drafter - system"],
        account_type=AccountType.CONTRACLAIM_STAFF.value,
        organization_id=None,
        organizations=[],
        projects=[],
    )


def _client() -> SimpleNamespace:
    return SimpleNamespace(
        id="client-1", roles=["projectuser"], account_type="client_user", organization_id=None, organizations=[], projects=[]
    )


def _live(rows: List[Dict[str, Any]], organization_id: Optional[str], project_id: Optional[str]) -> List[Dict[str, Any]]:
    """The reading of ``ScopeService.active_expert_allocations`` over rows already live."""
    found = []
    for row in rows:
        if organization_id and row["organization_id"] != organization_id:
            continue
        if project_id and row.get("project_id") not in (None, "", project_id):
            continue
        found.append(row)
    return found


@pytest.fixture
def allocations(monkeypatch):
    rows: List[Dict[str, Any]] = []

    async def _allocations(self, user, *, organization_id=None, project_id=None, **_kwargs):
        return _live(rows, organization_id, project_id) if self.is_staff(user) else []

    async def _no_client_scope(self, user, **_kwargs):
        return False

    async def _no_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(ScopeService, "active_expert_allocations", _allocations)
    monkeypatch.setattr(ScopeService, "is_client_scope_allowed", _no_client_scope)
    monkeypatch.setattr(tenant_context, "_audit_rejection", _no_audit)
    return rows


async def _select(user, organization_id, project_id):
    return await resolve_active_scope(_db(), user, organization_id=organization_id, project_id=project_id)


async def _refused(user, organization_id, project_id) -> bool:
    try:
        await _select(user, organization_id, project_id)
    except TenantContextError as error:
        assert error.status_code == 403
        return True
    return False


@pytest.mark.asyncio
async def test_staff_may_select_the_project_an_allocation_names(allocations):
    allocations.append({"organization_id": "org-a", "project_id": "a-1"})
    selected = await _select(_staff(), "org-a", "a-1")
    assert (selected.organization_id, selected.project_id) == ("org-a", "a-1")


@pytest.mark.asyncio
async def test_a_project_allocation_does_not_open_the_organisations_other_projects(allocations):
    allocations.append({"organization_id": "org-a", "project_id": "a-1"})
    assert await _refused(_staff(), "org-a", "a-2")


@pytest.mark.asyncio
async def test_an_allocation_in_one_organisation_does_not_open_another(allocations):
    allocations.append({"organization_id": "org-a", "project_id": "a-1"})
    assert await _refused(_staff(), "org-b", "b-1")
    assert await _refused(_staff(), "org-b", None)


@pytest.mark.asyncio
async def test_an_organisation_wide_allocation_opens_each_project_of_that_organisation_only(allocations):
    allocations.append({"organization_id": "org-a", "project_id": None})
    assert (await _select(_staff(), "org-a", "a-2")).project_id == "a-2"
    assert (await _select(_staff(), "org-a", None)).organization_id == "org-a"
    assert await _refused(_staff(), "org-b", "b-1")


@pytest.mark.asyncio
async def test_staff_with_allocations_in_two_organisations_select_exactly_those(allocations):
    allocations.extend(
        [{"organization_id": "org-a", "project_id": "a-1"}, {"organization_id": "org-b", "project_id": "b-1"}]
    )
    assert (await _select(_staff(), "org-a", "a-1")).project_id == "a-1"
    assert (await _select(_staff(), "org-b", "b-1")).project_id == "b-1"
    assert await _refused(_staff(), "org-a", "a-2")


@pytest.mark.asyncio
async def test_a_project_selected_under_the_wrong_organisation_is_refused(allocations):
    allocations.append({"organization_id": "org-a", "project_id": "a-1"})
    assert await _refused(_staff(), "org-b", "a-1")


@pytest.mark.asyncio
async def test_staff_without_a_live_allocation_select_nothing(allocations):
    assert await _refused(_staff(), "org-a", "a-1")
    assert await _refused(_staff(), "org-a", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("item", ["package_id", "letter_id", "drafting_request_id"])
async def test_an_allocation_for_one_package_letter_or_request_does_not_open_the_project(allocations, item):
    allocations.append({"organization_id": "org-a", "project_id": "a-1", item: "x-1"})
    assert await _refused(_staff(), "org-a", "a-1")


@pytest.mark.asyncio
async def test_an_account_that_is_not_staff_gains_nothing_from_allocation_rows(allocations):
    allocations.append({"organization_id": "org-a", "project_id": "a-1"})
    assert await _refused(_client(), "org-a", "a-1")


# --- document listing ---------------------------------------------------------------


@pytest.fixture
def document_scopes(monkeypatch):
    state: Dict[str, Any] = {"scopes": [], "holds_permission": True, "asked": []}

    class _Policy:
        def __init__(self, *_args, **_kwargs) -> None:
            async def _scopes(user, *, permission):
                state["asked"].append(permission)
                return list(state["scopes"])

            self.scope_service = SimpleNamespace(expert_allocation_scopes=_scopes)

        async def has_permission(self, user, permission):
            return state["holds_permission"]

    monkeypatch.setattr(authorization_module, "PolicyService", _Policy)
    return state


async def _documents(filters=None):
    return await AuthorizationService().build_document_query(_staff(), filters or {})


@pytest.mark.asyncio
async def test_staff_document_listing_is_bounded_to_the_allocated_project(document_scopes):
    document_scopes["scopes"] = [{"organization_id": "org-a", "project_id": "a-1"}]
    query = await _documents()
    assert query["organization_id"] == "org-a" and query["project_id"] == "a-1"
    assert document_scopes["asked"] == ["dms.document.view"]


@pytest.mark.asyncio
async def test_staff_document_listing_under_all_covers_each_allocation_and_nothing_else(document_scopes):
    document_scopes["scopes"] = [
        {"organization_id": "org-a", "project_id": "a-1"},
        {"organization_id": "org-b", "project_id": None},
    ]
    query = await _documents()
    assert "organization_id" not in query and "project_id" not in query
    assert query["$and"] == [
        {"$or": [{"organization_id": "org-a", "project_id": "a-1"}, {"organization_id": "org-b"}]}
    ]


@pytest.mark.asyncio
async def test_a_filter_narrows_the_staff_listing_and_never_widens_it(document_scopes):
    document_scopes["scopes"] = [
        {"organization_id": "org-a", "project_id": "a-1"},
        {"organization_id": "org-b", "project_id": None},
    ]
    assert await _documents({"organization_id": "org-b", "project_id": "b-1"}) == {
        "organization_id": "org-b",
        "project_id": "b-1",
    }
    with pytest.raises(AuthorizationError):
        await _documents({"organization_id": "org-a", "project_id": "a-2"})
    with pytest.raises(AuthorizationError):
        await _documents({"organization_id": "org-c"})


@pytest.mark.asyncio
async def test_staff_without_a_document_view_allocation_list_no_documents(document_scopes):
    with pytest.raises(AuthorizationError):
        await _documents()
    document_scopes["scopes"] = [{"organization_id": "org-a", "project_id": "a-1"}]
    document_scopes["holds_permission"] = False
    with pytest.raises(AuthorizationError):
        await _documents()


@pytest.mark.asyncio
async def test_a_project_stored_on_the_staff_user_row_grants_no_documents(document_scopes):
    user = _staff()
    user.organization_id, user.projects = "org-a", ["a-2"]
    with pytest.raises(AuthorizationError):
        await AuthorizationService().build_document_query(user, {})
