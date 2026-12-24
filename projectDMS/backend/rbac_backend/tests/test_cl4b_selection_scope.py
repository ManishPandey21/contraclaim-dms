"""CL-4B: letters, tasks, reports and concerns follow the navbar selection.

These modules are older than the navbar and are opened from notifications and
task links, so their rule (``core/tenant_context.py``) is a little softer than the
core registers' (CL-4A) on reading and exactly as strict on changing:

* a list is pinned to the selection; a filter may narrow it and never leave it;
* a record outside a selection that was made is refused, 403 ``context_forbidden``;
* reading with nothing selected ("All Organisations" / "All Projects") is unchanged;
* a change needs the record's own project selected (its organisation, for a record
  in no project): with "All" it is 400 ``selection_required``;
* selecting is never permission: the route's own checks still answer first for a
  record the caller may not see.

Tasks run over HTTP against the REAL ``resolve_active_scope``, ``PolicyService``
and ``ScopeService`` on the Hindrance suite's in-memory Mongo boundary; only the
permission and entitlement seams are monkeypatched. The letter, report and
concern routes are called directly with a real ``ActiveScope``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Optional

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from rbac_backend.core.database import get_db
from rbac_backend.core.permissions import Permissions
from rbac_backend.core.security import get_current_user
from rbac_backend.core.tenant_context import (
    ActiveScope,
    TenantContextError,
    resolve_active_scope,
)
from rbac_backend.models.concern import Concern, ConcernCreate
from rbac_backend.models.letter import LetterCreate
from rbac_backend.models.report import ReportRequest
from rbac_backend.routers import concerns as concerns_router
from rbac_backend.routers import letters as letters_router
from rbac_backend.routers import reports as reports_router
from rbac_backend.routers.tasks import router as tasks_router
from rbac_backend.services.authorization_service import AuthorizationService
from rbac_backend.services.entitlement_service import EntitlementService
from rbac_backend.services.permission_service import PermissionService
from rbac_backend.services.scope_service import ScopeService
from rbac_backend.tests.test_hindrance_register_http import _Database, _principal
from rbac_backend.utils.error_handler import AuthorizationError, LetterError

TASK_ALL = {Permissions.TASK_VIEW, Permissions.TASK_CREATE, Permissions.TASK_EDIT, Permissions.TASK_DELETE}

MEMBER_AB = _principal("u-member-ab", ["projectadmin"], "org-A", ["proj-A1", "proj-A2"])
ORG_A_ADMIN = _principal("u-orgadmin-a", ["orgadmin"], "org-A")
SUPERADMIN = _principal("u-root", ["superadmin"], None)
STAFF = _principal("u-staff", [], None)

GRANTS: dict[str, set[str]] = {MEMBER_AB.id: set(TASK_ALL), ORG_A_ADMIN.id: set(TASK_ALL)}


@pytest.fixture(autouse=True)
def _authorization_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _has_permission(self, user_id: str, permission_name: str, **_kwargs: Any) -> bool:
        return permission_name in GRANTS.get(str(user_id), set())

    async def _entitled(self, **_kwargs: Any):
        return True, "ok"

    monkeypatch.setattr(PermissionService, "user_has_permission", _has_permission)
    monkeypatch.setattr(EntitlementService, "check_permission_entitlement", _entitled)


def _task(task_id: str, org: Optional[str], project: Optional[str]) -> dict[str, Any]:
    return {"_id": task_id, "title": task_id, "organization_id": org, "project_id": project, "comments": []}


def _seeded() -> _Database:
    db = _Database()
    db.projects.docs.extend(
        [
            {"_id": "proj-A1", "organization_id": "org-A", "name": "A1", "is_active": True},
            {"_id": "proj-A2", "organization_id": "org-A", "name": "A2", "is_active": True},
            {"_id": "proj-B1", "organization_id": "org-B", "name": "B1", "is_active": True},
        ]
    )
    db.tasks.docs.extend(
        [
            _task("t-A1", "org-A", "proj-A1"),
            _task("t-A2", "org-A", "proj-A2"),
            _task("t-A-org", "org-A", None),
            _task("t-B1", "org-B", "proj-B1"),
        ]
    )
    return db


@asynccontextmanager
async def _as(db: _Database, user: Any, *, org: Optional[str] = None, project: Optional[str] = None):
    app = FastAPI()
    app.include_router(tasks_router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    headers = {}
    if org:
        headers["X-Org-Id"] = org
    if project:
        headers["X-Proj-Id"] = project
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
        yield client


def _code(response: httpx.Response) -> Optional[str]:
    detail = response.json().get("detail")
    return detail.get("code") if isinstance(detail, dict) else None


def _ids(response: httpx.Response) -> set[str]:
    return {row["_id"] for row in response.json()}


def _selection(org: Optional[str], project: Optional[str]) -> ActiveScope:
    return ActiveScope(None, None, org, project)


# ---------------------------------------------------------------------------
# The two rules themselves
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reading_is_unchanged_when_nothing_is_selected() -> None:
    await _selection(None, None).require_visible({"organization_id": "org-B", "project_id": "proj-B1"})


@pytest.mark.asyncio
async def test_a_record_outside_the_selected_project_is_refused() -> None:
    selected = _selection("org-A", "proj-A1")
    await selected.require_visible({"organization_id": "org-A", "project_id": "proj-A1"})
    with pytest.raises(TenantContextError) as refused:
        await selected.require_visible({"organization_id": "org-A", "project_id": "proj-A2"})
    assert (refused.value.status_code, refused.value.code) == (403, "context_forbidden")
    # The response names no project or organisation.
    assert set(refused.value.detail) == {"code", "message"}


@pytest.mark.asyncio
async def test_a_record_outside_the_selected_organisation_is_refused() -> None:
    selected = _selection("org-A", None)
    await selected.require_visible({"organization_id": "org-A", "project_id": "proj-A2"})
    with pytest.raises(TenantContextError) as refused:
        await selected.require_visible({"organization_id": "org-B", "project_id": "proj-B1"})
    assert refused.value.code == "context_forbidden"


@pytest.mark.asyncio
async def test_an_organisation_level_record_is_visible_under_any_project_of_its_organisation() -> None:
    await _selection("org-A", "proj-A1").require_visible({"organization_id": "org-A", "project_id": None})
    with pytest.raises(TenantContextError):
        await _selection("org-B", "proj-B1").require_visible({"organization_id": "org-A", "project_id": None})


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [_selection(None, None), _selection("org-A", None)])
async def test_a_change_cannot_proceed_without_the_records_project_selected(selected: ActiveScope) -> None:
    with pytest.raises(TenantContextError) as refused:
        await selected.require_target({"organization_id": "org-A", "project_id": "proj-A1"})
    assert (refused.value.status_code, refused.value.code) == (400, "selection_required")


@pytest.mark.asyncio
async def test_a_change_needs_the_records_own_project() -> None:
    await _selection("org-A", "proj-A1").require_target({"organization_id": "org-A", "project_id": "proj-A1"})
    with pytest.raises(TenantContextError) as refused:
        await _selection("org-A", "proj-A2").require_target({"organization_id": "org-A", "project_id": "proj-A1"})
    assert (refused.value.status_code, refused.value.code) == (403, "context_forbidden")


@pytest.mark.asyncio
async def test_an_organisation_level_record_needs_its_organisation_selected() -> None:
    record = {"organization_id": "org-A", "project_id": None}
    await _selection("org-A", None).require_target(record)
    await _selection("org-A", "proj-A1").require_target(record)
    with pytest.raises(TenantContextError) as ambiguous:
        await _selection(None, None).require_target(record)
    assert ambiguous.value.code == "selection_required"
    with pytest.raises(TenantContextError) as elsewhere:
        await _selection("org-B", None).require_target(record)
    assert elsewhere.value.code == "context_forbidden"


@pytest.mark.asyncio
async def test_the_rules_read_models_as_well_as_stored_rows() -> None:
    letter = SimpleNamespace(organization_id="org-A", project_id="proj-A1")
    with pytest.raises(TenantContextError):
        await _selection("org-A", "proj-A2").require_visible(letter)
    with pytest.raises(TenantContextError):
        await _selection(None, None).require_target(letter)


# ---------------------------------------------------------------------------
# Selecting a project as a ContraClaim Staff account allocated to one letter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("item_allocations, admitted", [(True, True), (False, False)])
async def test_a_single_letter_allocation_opens_the_project_only_on_the_correspondence_routes(
    monkeypatch: pytest.MonkeyPatch, item_allocations: bool, admitted: bool
) -> None:
    async def _allocations(self, user: Any, **_kwargs: Any):
        return [{"organization_id": "org-A", "project_id": "proj-A1", "letter_id": "letter-1"}]

    monkeypatch.setattr(ScopeService, "is_staff", lambda self, user: True)
    monkeypatch.setattr(ScopeService, "active_expert_allocations", _allocations)

    async def _resolve() -> ActiveScope:
        return await resolve_active_scope(
            _seeded(), STAFF, organization_id="org-A", project_id="proj-A1", item_allocations=item_allocations
        )

    if admitted:
        assert (await _resolve()).project_id == "proj-A1"
    else:
        with pytest.raises(TenantContextError) as refused:
            await _resolve()
        assert refused.value.code == "context_forbidden"


@pytest.mark.asyncio
async def test_a_staff_account_with_no_allocation_cannot_select_on_the_correspondence_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _none(self, user: Any, **_kwargs: Any):
        return []

    monkeypatch.setattr(ScopeService, "is_staff", lambda self, user: True)
    monkeypatch.setattr(ScopeService, "active_expert_allocations", _none)
    with pytest.raises(TenantContextError):
        await resolve_active_scope(
            _seeded(), STAFF, organization_id="org-A", project_id="proj-A1", item_allocations=True
        )


# ---------------------------------------------------------------------------
# Tasks, over HTTP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_task_list_and_board_are_pinned_to_the_selected_project() -> None:
    db = _seeded()
    async with _as(db, MEMBER_AB, project="proj-A1") as client:
        assert _ids(await client.get("/api/tasks")) == {"t-A1"}
        board = (await client.get("/api/tasks/board")).json()
        assert board["total"] == 1


@pytest.mark.asyncio
async def test_the_task_list_under_all_projects_is_bounded_by_the_callers_own_scope() -> None:
    db = _seeded()
    async with _as(db, MEMBER_AB) as client:
        assert _ids(await client.get("/api/tasks")) == {"t-A1", "t-A2"}
    async with _as(db, ORG_A_ADMIN, org="org-A") as client:
        assert _ids(await client.get("/api/tasks")) == {"t-A1", "t-A2", "t-A-org"}


@pytest.mark.asyncio
async def test_a_task_filter_cannot_leave_the_selection() -> None:
    db = _seeded()
    async with _as(db, MEMBER_AB, project="proj-A1") as client:
        refused = await client.get("/api/tasks", params={"project_id": "proj-A2"})
        assert (refused.status_code, _code(refused)) == (403, "context_forbidden")
        board = await client.get("/api/tasks/board", params={"project_id": "proj-A2"})
        assert (board.status_code, _code(board)) == (403, "context_forbidden")


@pytest.mark.asyncio
async def test_a_task_of_another_project_is_refused_while_a_project_is_selected() -> None:
    db = _seeded()
    async with _as(db, MEMBER_AB, project="proj-A2") as client:
        refused = await client.get("/api/tasks/t-A1")
        assert (refused.status_code, _code(refused)) == (403, "context_forbidden")
    async with _as(db, MEMBER_AB, project="proj-A1") as client:
        assert (await client.get("/api/tasks/t-A1")).status_code == 200


@pytest.mark.asyncio
async def test_a_task_opens_under_all_projects_but_cannot_be_changed_there() -> None:
    db = _seeded()
    async with _as(db, MEMBER_AB) as client:
        assert (await client.get("/api/tasks/t-A1")).status_code == 200
        for response in (
            await client.put("/api/tasks/t-A1", json={"status": "done"}),
            await client.post("/api/tasks/t-A1/comments", json={"text": "note"}),
            await client.delete("/api/tasks/t-A1"),
            await client.post("/api/tasks", json={"title": "new", "organization_id": "org-A", "project_id": "proj-A1"}),
        ):
            assert (response.status_code, _code(response)) == (400, "selection_required")
    assert [row for row in db.tasks.docs if row["_id"] == "t-A1"][0].get("status") is None
    assert len(db.tasks.docs) == 4


@pytest.mark.asyncio
async def test_a_task_is_changed_under_its_own_project_and_no_other() -> None:
    db = _seeded()
    async with _as(db, MEMBER_AB, project="proj-A2") as client:
        refused = await client.put("/api/tasks/t-A1", json={"status": "done"})
        assert (refused.status_code, _code(refused)) == (403, "context_forbidden")
    async with _as(db, MEMBER_AB, project="proj-A1") as client:
        assert (await client.put("/api/tasks/t-A1", json={"status": "done"})).status_code == 200
        assert (await client.delete("/api/tasks/t-A1")).status_code == 200
    assert "t-A1" not in {row["_id"] for row in db.tasks.docs}


@pytest.mark.asyncio
async def test_a_new_task_goes_into_the_selected_project() -> None:
    db = _seeded()
    async with _as(db, MEMBER_AB, project="proj-A1") as client:
        created = await client.post("/api/tasks", json={"title": "new"})
        assert created.status_code == 201
        assert (created.json()["organization_id"], created.json()["project_id"]) == ("org-A", "proj-A1")
        elsewhere = await client.post(
            "/api/tasks", json={"title": "other", "organization_id": "org-A", "project_id": "proj-A2"}
        )
        assert (elsewhere.status_code, _code(elsewhere)) == (403, "context_forbidden")


@pytest.mark.asyncio
async def test_the_selection_gives_no_permission_on_tasks() -> None:
    """A selection the account may not make is refused; a task it may not see stays refused."""
    db = _seeded()
    async with _as(db, MEMBER_AB, project="proj-B1") as client:
        refused = await client.get("/api/tasks")
        assert (refused.status_code, _code(refused)) == (403, "context_forbidden")
    async with _as(db, MEMBER_AB) as client:
        assert (await client.get("/api/tasks/t-B1")).status_code == 403
        assert (await client.put("/api/tasks/t-B1", json={"status": "done"})).status_code == 403
    assert _ids_of(db, "org-B") == {"t-B1"}


def _ids_of(db: _Database, org: str) -> set[str]:
    return {row["_id"] for row in db.tasks.docs if row["organization_id"] == org and not row.get("status")}


# ---------------------------------------------------------------------------
# Letters
# ---------------------------------------------------------------------------


class _Letters:
    """The part of ``LetterController`` the routes use, over three letters."""

    def __init__(self, readable: set[str]) -> None:
        self.rows = {
            "l-A1": SimpleNamespace(id="l-A1", organization_id="org-A", project_id="proj-A1"),
            "l-A2": SimpleNamespace(id="l-A2", organization_id="org-A", project_id="proj-A2"),
            "l-A-org": SimpleNamespace(id="l-A-org", organization_id="org-A", project_id=None),
        }
        self.readable = readable
        self.listed: Optional[dict[str, Any]] = None
        self.created: list[Any] = []

    async def _readable_letter_or_404(self, letter_id: str, current_user: Any) -> Any:
        if letter_id not in self.rows or letter_id not in self.readable:
            raise LetterError("Letter not found", 404)
        return self.rows[letter_id]

    async def get_letter(self, letter_id: str, current_user: Any) -> Any:
        return await self._readable_letter_or_404(letter_id, current_user)

    async def get_letters(self, filters: dict[str, Any], pagination: dict[str, int], current_user: Any) -> list:
        self.listed = filters
        return []

    async def create_letter(self, letter_data: Any, current_user: Any) -> Any:
        self.created.append(letter_data)
        return letter_data


ALL_READABLE = {"l-A1", "l-A2", "l-A-org"}


async def _held(letter_id: str, selected: ActiveScope, *, change: bool, readable: set[str] = ALL_READABLE) -> None:
    await letters_router._hold_to_selection(_Letters(readable), letter_id, MEMBER_AB, selected, change=change)


@pytest.mark.asyncio
async def test_a_letter_opens_under_all_projects_and_under_its_own_project() -> None:
    await _held("l-A1", _selection(None, None), change=False)
    await _held("l-A1", _selection("org-A", None), change=False)
    await _held("l-A1", _selection("org-A", "proj-A1"), change=False)


@pytest.mark.asyncio
async def test_a_letter_of_another_project_is_refused_while_a_project_is_selected() -> None:
    with pytest.raises(TenantContextError) as refused:
        await _held("l-A1", _selection("org-A", "proj-A2"), change=False)
    assert (refused.value.status_code, refused.value.code) == (403, "context_forbidden")


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [_selection(None, None), _selection("org-A", None)])
async def test_a_letter_cannot_be_changed_under_all_projects(selected: ActiveScope) -> None:
    with pytest.raises(TenantContextError) as refused:
        await _held("l-A1", selected, change=True)
    assert (refused.value.status_code, refused.value.code) == (400, "selection_required")


@pytest.mark.asyncio
async def test_a_letter_is_changed_under_its_own_project_and_no_other() -> None:
    await _held("l-A1", _selection("org-A", "proj-A1"), change=True)
    with pytest.raises(TenantContextError) as refused:
        await _held("l-A1", _selection("org-A", "proj-A2"), change=True)
    assert refused.value.code == "context_forbidden"


@pytest.mark.asyncio
async def test_an_organisation_level_letter_is_changed_under_its_organisation() -> None:
    await _held("l-A-org", _selection("org-A", None), change=True)
    with pytest.raises(TenantContextError) as refused:
        await _held("l-A-org", _selection(None, None), change=True)
    assert refused.value.code == "selection_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("letter_id", ["l-A1", "l-missing"])
@pytest.mark.parametrize("change", [False, True])
@pytest.mark.parametrize(
    "selected", [_selection(None, None), _selection("org-A", "proj-A2"), _selection("org-B", "proj-B1")]
)
async def test_the_selection_says_nothing_about_a_letter_the_caller_cannot_read(
    letter_id: str, change: bool, selected: ActiveScope
) -> None:
    """Unreadable and missing letters fall through alike, to the route's own answer."""
    await _held(letter_id, selected, change=change, readable=set())


def test_every_single_letter_route_is_held_to_the_selection() -> None:
    """A read is held by ``require_visible``, a change by ``require_target``, on all 14 routes."""
    import inspect

    routes = [route for route in letters_router.router.routes if "{letter_id}" in getattr(route, "path", "")]
    assert len(routes) == 14
    for route in routes:
        source = inspect.getsource(route.endpoint)
        changes = bool(route.methods - {"GET"})
        held = (
            f"_hold_to_selection(controller, letter_id, current_user, selection, change={changes})",
            "selection.require_target(" if changes else "selection.require_visible(",
        )
        assert any(call in source for call in held), (route.path, route.methods)
        if changes:
            assert "selection.require_visible(" not in source, route.path


@pytest.mark.asyncio
async def test_the_letter_routes_hold_the_letter_they_authorised() -> None:
    controller = _Letters(ALL_READABLE)
    kwargs = {"letter_id": "l-A1", "controller": controller, "current_user": MEMBER_AB}
    opened = await letters_router.get_letter.__wrapped__(selection=_selection(None, None), **kwargs)
    assert opened.id == "l-A1"
    with pytest.raises(TenantContextError) as other_project:
        await letters_router.get_letter.__wrapped__(selection=_selection("org-A", "proj-A2"), **kwargs)
    assert other_project.value.code == "context_forbidden"
    with pytest.raises(TenantContextError) as ambiguous:
        await letters_router.update_strategy_role.__wrapped__(
            payload=SimpleNamespace(role="contractor", recipient="engineer"),
            selection=_selection(None, None),
            **kwargs,
        )
    assert ambiguous.value.code == "selection_required"
    # A letter the caller cannot read is answered by the route, not by the selection.
    with pytest.raises(LetterError) as missing:
        await letters_router.get_letter.__wrapped__(
            letter_id="l-A1", controller=_Letters(set()), current_user=MEMBER_AB,
            selection=_selection("org-A", "proj-A2"),
        )
    assert missing.value.http_status == 404


@pytest.mark.asyncio
async def test_the_letter_list_is_pinned_to_the_selection() -> None:
    async def _listed(selected: ActiveScope, **filters: Any) -> dict[str, Any]:
        controller = _Letters(ALL_READABLE)
        await letters_router.get_letters.__wrapped__(
            skip=0, limit=100, status_filter=None, tab=None, q=None,
            organization_id=filters.get("organization_id"), project_id=filters.get("project_id"),
            controller=controller, current_user=MEMBER_AB, selection=selected,
        )
        assert controller.listed is not None
        return controller.listed

    pinned = await _listed(_selection("org-A", "proj-A1"))
    assert (pinned["organization_id"], pinned["project_id"]) == ("org-A", "proj-A1")
    organisation = await _listed(_selection("org-A", None), project_id="proj-A2")
    assert (organisation["organization_id"], organisation["project_id"]) == ("org-A", "proj-A2")
    everything = await _listed(_selection(None, None), organization_id="all", project_id="All")
    assert (everything["organization_id"], everything["project_id"]) == (None, None)
    with pytest.raises(TenantContextError) as refused:
        await _listed(_selection("org-A", "proj-A1"), project_id="proj-A2")
    assert refused.value.code == "context_forbidden"
    with pytest.raises(TenantContextError):
        await _listed(_selection("org-A", None), organization_id="org-B")


@pytest.mark.asyncio
async def test_a_new_letter_needs_its_project_selected() -> None:
    body = LetterCreate(
        title="Notice", subject="Notice", recipient="Engineer", assigned_to="u-1",
        organization_id="org-A", project_id="proj-A1",
    )

    async def _create(selected: ActiveScope) -> _Letters:
        controller = _Letters(ALL_READABLE)
        await letters_router.create_letter.__wrapped__(
            letter_data=body, controller=controller, current_user=MEMBER_AB, selection=selected
        )
        return controller

    assert len((await _create(_selection("org-A", "proj-A1"))).created) == 1
    with pytest.raises(TenantContextError) as ambiguous:
        await _create(_selection(None, None))
    assert ambiguous.value.code == "selection_required"
    with pytest.raises(TenantContextError) as elsewhere:
        await _create(_selection("org-A", "proj-A2"))
    assert elsewhere.value.code == "context_forbidden"


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_report_is_pinned_to_the_selection() -> None:
    request = ReportRequest(report_id="letters")
    pinned = await reports_router._pinned_to_selection(request, _selection("org-A", "proj-A1"))
    assert (pinned.organization_id, pinned.project_id) == ("org-A", "proj-A1")
    organisation = await reports_router._pinned_to_selection(request, _selection("org-A", None))
    assert (organisation.organization_id, organisation.project_id) == ("org-A", None)
    untouched = await reports_router._pinned_to_selection(request, _selection(None, None))
    assert (untouched.organization_id, untouched.project_id) == (None, None)
    assert pinned.report_id == "letters"


@pytest.mark.asyncio
async def test_a_report_request_cannot_leave_the_selection() -> None:
    with pytest.raises(TenantContextError) as project:
        await reports_router._pinned_to_selection(
            ReportRequest(report_id="letters", project_id="proj-A2"), _selection("org-A", "proj-A1")
        )
    assert project.value.code == "context_forbidden"
    with pytest.raises(TenantContextError) as organisation:
        await reports_router._pinned_to_selection(
            ReportRequest(report_id="letters", organization_id="org-B"), _selection("org-A", None)
        )
    assert organisation.value.code == "context_forbidden"


# ---------------------------------------------------------------------------
# Concerns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_concern_list_is_bounded_by_the_callers_scope() -> None:
    auth = AuthorizationService()
    assert await auth.build_concern_query(ORG_A_ADMIN, {}) == {"organization_id": "org-A"}
    project_member = await auth.build_concern_query(MEMBER_AB, {"status": "open"})
    assert project_member["organization_id"] == "org-A"
    assert set(project_member["project_id"]["$in"]) >= {"proj-A1", "proj-A2"}
    assert project_member["status"] == "open"
    assert await auth.build_concern_query(ORG_A_ADMIN, {"organization_id": "org-B"}) == {"_id": {"$in": []}}
    assert await auth.build_concern_query(STAFF, {}) == {"_id": {"$in": []}}
    assert await auth.build_concern_query(SUPERADMIN, {"project_id": "proj-A1"}) == {"project_id": "proj-A1"}


@pytest.mark.asyncio
async def test_a_concern_search_is_matched_as_plain_text() -> None:
    query = await AuthorizationService().build_concern_query(SUPERADMIN, {"search": "a.b(c"})
    patterns = {next(iter(clause.values()))["$regex"] for clause in query["$or"]}
    assert patterns == {r"a\.b\(c"}
    assert "search" not in query


@pytest.mark.asyncio
async def test_a_concern_of_another_organisation_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _granted(self, current_user: Any, permission: str, context: Any = None) -> bool:
        return True

    monkeypatch.setattr(AuthorizationService, "has_permission", _granted)
    auth = AuthorizationService()
    await auth.check_concern_access(ORG_A_ADMIN, Concern(organization_id="org-A", project_id="proj-A1"), "read")
    with pytest.raises(HTTPException) as refused:
        await auth.check_concern_access(ORG_A_ADMIN, Concern(organization_id="org-B"), "read")
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_a_concern_needs_the_permission_of_its_action(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def _only_read(self, current_user: Any, permission: str, context: Any = None) -> bool:
        asked.append(permission)
        return permission == "concerns:read"

    monkeypatch.setattr(AuthorizationService, "has_permission", _only_read)
    auth = AuthorizationService()
    concern = Concern(organization_id="org-A")
    await auth.check_concern_access(ORG_A_ADMIN, concern, "read")
    for action in ("update", "delete"):
        with pytest.raises(AuthorizationError):
            await auth.check_concern_access(ORG_A_ADMIN, concern, action)
    assert asked == ["concerns:read", "concerns:update", "concerns:delete"]


class _Concerns:
    def __init__(self) -> None:
        self.created: list[ConcernCreate] = []
        self.listed: Optional[dict[str, Any]] = None
        self.row = Concern(_id="c-1", organization_id="org-A", project_id="proj-A1")

    async def create_concern(self, concern_data: ConcernCreate, current_user: Any) -> ConcernCreate:
        self.created.append(concern_data)
        return concern_data

    async def get_concerns(self, pagination: dict, filters: dict, current_user: Any) -> dict:
        self.listed = filters
        return filters

    async def get_concern(self, concern_id: str, current_user: Any) -> Concern:
        return self.row

    async def update_concern(self, concern_id: str, update_data: Any, current_user: Any) -> str:
        return "updated"

    async def delete_concern(self, concern_id: str, current_user: Any) -> str:
        return "deleted"


@pytest.mark.asyncio
async def test_a_new_concern_is_raised_in_the_selection() -> None:
    controller = _Concerns()
    await concerns_router.create_concern.__wrapped__(
        concern_data=ConcernCreate(name="Late drawings"),
        controller=controller,
        current_user=ORG_A_ADMIN,
        selection=_selection("org-A", "proj-A1"),
    )
    assert (controller.created[0].organization_id, controller.created[0].project_id) == ("org-A", "proj-A1")

    await concerns_router.create_concern.__wrapped__(
        concern_data=ConcernCreate(name="Organisation wide"),
        controller=controller,
        current_user=ORG_A_ADMIN,
        selection=_selection("org-A", None),
    )
    assert (controller.created[1].organization_id, controller.created[1].project_id) == ("org-A", None)


@pytest.mark.asyncio
async def test_a_new_concern_cannot_be_raised_under_all_or_into_another_project() -> None:
    controller = _Concerns()
    with pytest.raises(TenantContextError) as ambiguous:
        await concerns_router.create_concern.__wrapped__(
            concern_data=ConcernCreate(name="Nowhere"),
            controller=controller,
            current_user=ORG_A_ADMIN,
            selection=_selection(None, None),
        )
    assert ambiguous.value.code == "selection_required"
    with pytest.raises(TenantContextError) as elsewhere:
        await concerns_router.create_concern.__wrapped__(
            concern_data=ConcernCreate(name="Other", organization_id="org-A", project_id="proj-A2"),
            controller=controller,
            current_user=ORG_A_ADMIN,
            selection=_selection("org-A", "proj-A1"),
        )
    assert elsewhere.value.code == "context_forbidden"
    assert controller.created == []


@pytest.mark.asyncio
async def test_the_concern_list_and_records_follow_the_selection() -> None:
    controller = _Concerns()
    await concerns_router.get_concerns.__wrapped__(
        skip=0, limit=50, party_id=None, search=None, status=None, priority=None,
        controller=controller, current_user=ORG_A_ADMIN, selection=_selection("org-A", "proj-A1"),
    )
    assert (controller.listed["organization_id"], controller.listed["project_id"]) == ("org-A", "proj-A1")

    own = _selection("org-A", "proj-A1")
    other = _selection("org-A", "proj-A2")
    nothing = _selection(None, None)
    kwargs = {"concern_id": "c-1", "controller": controller, "current_user": ORG_A_ADMIN}
    assert await concerns_router.get_concern.__wrapped__(selection=nothing, **kwargs) is controller.row
    with pytest.raises(TenantContextError):
        await concerns_router.get_concern.__wrapped__(selection=other, **kwargs)
    assert await concerns_router.update_concern.__wrapped__(update_data=None, selection=own, **kwargs) == "updated"
    assert await concerns_router.delete_concern.__wrapped__(selection=own, **kwargs) == "deleted"
    for selected, code in ((nothing, "selection_required"), (other, "context_forbidden")):
        with pytest.raises(TenantContextError) as refused:
            await concerns_router.update_concern.__wrapped__(update_data=None, selection=selected, **kwargs)
        assert refused.value.code == code
        with pytest.raises(TenantContextError) as refused:
            await concerns_router.delete_concern.__wrapped__(selection=selected, **kwargs)
        assert refused.value.code == code
