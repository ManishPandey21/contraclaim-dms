"""ContraClaim staff reach a client's letters through an expert allocation, and nothing else.

The pilot's drafting accounts are set up the way the Users page sets up staff:
``account_type=contraclaim_staff``, one custom role referenced by its id, no
organisation, no project list. Their only tie to a client is an
``expert_allocations`` row naming the organisation, the project and the
permissions granted there.

Real HTTP, real JWT, real Mongo and the real policy chain; no dependency is
overridden. What it pins:

* an allocated staff account can list and open the letters of its allocated
  project, work on the Bench, and walk the drafter -> reviewer -> final chain,
  each person with their own permission;
* the allocation is the whole grant: another project, another organisation, a
  suspended or expired allocation, a permission the allocation does not name,
  a permission the role does not hold, or a client account holding the same
  allocation are all refused;
* a project allocation never reaches a letter or document that has no project.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
Every test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, OTHER_ORG = "org-staff-a", "org-staff-b"
PILOT, SIBLING, FOREIGN = "proj-staff-pilot", "proj-staff-sibling", "proj-staff-foreign"
LETTER, SIBLING_LETTER, FOREIGN_LETTER, ORG_LETTER = (str(ObjectId()) for _ in range(4))
DOC, SIBLING_DOC, ORG_DOC = "doc-staff-pilot", "doc-staff-sibling", "doc-staff-org-wide"
RUN = "bench-1"

STAFF = "contraclaim_staff"
VIEWING = ["dms.document.view", "dms.document.download"]
ROLE_IDS = {name: ObjectId() for name in ("drafter", "reviewer", "approver", "no_view")}
#: The permissions of the roles created for the pilot.
ROLE_PERMISSIONS: Dict[str, List[str]] = {
    "drafter": VIEWING + ["drafting.request.create", "drafting.request.view", "drafting.request.accept",
                          "drafting.draft.create", "drafting.draft.edit", "drafting.draft.submit_for_review",
                          "drafting.skill.read"],
    "reviewer": VIEWING + ["drafting.request.view", "drafting.review.perform", "drafting.review.approve",
                           "drafting.review.return_for_revision", "drafting.final.view"],
    "approver": VIEWING + ["drafting.request.view", "drafting.final.view", "drafting.final.approve"],
    # A role that cannot even view a request: the allocation must not make up for it.
    "no_view": ["drafting.draft.edit"],
}

#: persona -> (role, account type, allocation overrides or None for no allocation)
PERSONAS: Dict[str, Dict[str, Any]] = {
    "drafter": {"role": "drafter"},
    "reviewer": {"role": "reviewer"},
    "approver": {"role": "approver"},
    "unallocated": {"role": "drafter", "allocation": None},
    "sibling_only": {"role": "drafter", "allocation": {"project_id": SIBLING}},
    "foreign_only": {"role": "drafter", "allocation": {"organization_id": OTHER_ORG, "project_id": FOREIGN}},
    "suspended": {"role": "drafter", "allocation": {"status": "suspended"}},
    "expired": {"role": "drafter",
                "allocation": {"end_date": datetime.utcnow() - timedelta(days=1)}},
    "client_with_allocation": {"role": "drafter", "account_type": "client_user"},
    "narrow_allocation": {"role": "drafter", "allocation": {"permissions_granted": ["drafting.request.view"]}},
    "weak_role": {"role": "no_view"},
    "org_wide": {"role": "drafter", "allocation": {"project_id": None}},
}


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


def _letter(letter_id: str, org: str, project: Optional[str]) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "_id": ObjectId(letter_id), "title": "Reply to CTR/118", "recipient": "Engineer", "subject": "Re: delay",
        "content": "", "status": "Draft", "created_by": "user-drafter", "assigned_to": "user-drafter",
        "organization_id": org, "project_id": project, "created_at": now, "updated_at": now,
    }


def _board(letter_id: str, org: str, project: Optional[str], document: Optional[str]) -> Dict[str, Any]:
    from rbac_backend.models.letter_bench import PositionBoard

    board = PositionBoard(letter_id=letter_id, organization_id=org, project_id=project,
                          incoming_document_id=document)
    payload = board.model_dump(by_alias=True, exclude_none=True)
    payload.update({"stage": "composed", "draft_run_id": RUN, "board_version": 1})
    return payload


def _run_doc() -> Dict[str, Any]:
    from rbac_backend.models.letter_drafting import DraftArtifact, DraftRun, ValidationReport

    now = datetime.now(timezone.utc)
    run = DraftRun(
        run_id=RUN, letter_id=LETTER, mode="draft", status="completed", role="contractor",
        plan="1. Drafting posture: firm.", draft_artifact=DraftArtifact(draft_letter="We do not accept the claim."),
        validation_report=ValidationReport(blocking=False, findings=[]), sources=[],
        board_version=1, inputs={"incoming_document_id": DOC}, created_by="user-drafter",
        created_at=now, started_at=now, updated_at=now, completed_at=now,
    )
    return run.model_dump(by_alias=True, exclude_none=True)


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_many([
        {"_id": ROLE_IDS[name], "name": f"Letter {name.title()} - System", "scope": "system", "is_active": True,
         "is_system": False, "permissions": permissions, "created_at": now, "updated_at": now}
        for name, permissions in ROLE_PERMISSIONS.items()
    ])
    await db.organizations.insert_many([{"_id": ORG, "name": "A"}, {"_id": OTHER_ORG, "name": "B"}])
    await db.projects.insert_many([
        {"_id": PILOT, "name": "Pilot", "organization_id": ORG},
        {"_id": SIBLING, "name": "Sibling", "organization_id": ORG},
        {"_id": FOREIGN, "name": "Foreign", "organization_id": OTHER_ORG},
    ])
    await db.subscriptions.insert_many([
        {"_id": f"sub-{org}", "organization_id": org, "project_id": None, "package_id": None, "status": "active",
         "billing_status": "active", "plan_code": "claims_commercial_desk", "updated_at": now}
        for org in (ORG, OTHER_ORG)
    ])
    for persona, spec in PERSONAS.items():
        role = spec["role"]
        await db.users.insert_one({
            "_id": f"user-{persona}", "email": f"{persona}@example.com", "username": persona, "disabled": False,
            "account_type": spec.get("account_type", STAFF), "roles": [str(ROLE_IDS[role])],
            "organization_id": None, "organizations": [], "projects": [],
        })
        overrides = spec.get("allocation", {})
        if overrides is None:
            continue
        await db.expert_allocations.insert_one({
            "_id": f"alloc-{persona}", "expert_user_id": f"user-{persona}", "status": "active",
            "organization_id": ORG, "project_id": PILOT, "assignment_role": role,
            "permissions_granted": list(ROLE_PERMISSIONS[role]), **overrides,
        })
    await db.documents.insert_many([
        {"_id": DOC, "organization_id": ORG, "project_id": PILOT, "subject": "Notice of delay",
         "letterNo": "CTR/118", "processing_status": "metadata_extracted"},
        {"_id": SIBLING_DOC, "organization_id": ORG, "project_id": SIBLING, "subject": "Other project",
         "letterNo": "SIB/1", "processing_status": "metadata_extracted"},
        {"_id": ORG_DOC, "organization_id": ORG, "project_id": None, "subject": "No project",
         "letterNo": "ORG/1", "processing_status": "metadata_extracted"},
    ])
    await db.letters.insert_many([
        _letter(LETTER, ORG, PILOT), _letter(SIBLING_LETTER, ORG, SIBLING),
        _letter(FOREIGN_LETTER, OTHER_ORG, FOREIGN), _letter(ORG_LETTER, ORG, None),
    ])
    await db.letter_position_boards.insert_many([
        _board(LETTER, ORG, PILOT, DOC), _board(SIBLING_LETTER, ORG, SIBLING, SIBLING_DOC),
        _board(FOREIGN_LETTER, OTHER_ORG, FOREIGN, None), _board(ORG_LETTER, ORG, None, None),
    ])
    await db.letter_draft_runs.insert_one(_run_doc())


def _token(persona: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{persona}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def _app() -> FastAPI:
    from rbac_backend.routers import letter_bench, letter_drafting, letters, notifications

    app = FastAPI()
    app.include_router(letter_bench.router, prefix="/api")
    app.include_router(letter_drafting.router, prefix="/api")
    app.include_router(letters.router, prefix="/api")
    app.include_router(notifications.router, prefix="/api")
    assert not app.dependency_overrides
    return app


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        self.db, self._client = db, client

    async def call(self, persona: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        # The navbar selection a staff member makes: the allocated organisation and project.
        headers = {"Authorization": f"Bearer {_token(persona)}", "X-Org-Id": ORG, "X-Proj-Id": PILOT}
        headers.update(kwargs.pop("headers", {}))
        return await self._client.request(method, path, headers=headers, **kwargs)

    async def approve(self, persona: str, stage: str) -> httpx.Response:
        return await self.call(persona, "POST", f"/api/letters/{LETTER}/drafting/runs/{RUN}/approve-stage",
                               json={"stage": stage})

    async def listed(self, persona: str, **params: str) -> List[str]:
        response = await self.call(persona, "GET", "/api/letters", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        rows = body.get("items") or body.get("letters") or body.get("data") or [] if isinstance(body, dict) else body
        return sorted(str(row.get("id") or row.get("_id")) for row in rows)


@asynccontextmanager
async def _env(monkeypatch) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.core.config import settings

    users = ",".join(f"user-{p}" for p in PERSONAS)
    for key, value in {"LETTER_BENCH_ROLLOUT_MODE": "canary", "LETTER_BENCH_CANARY_TENANT_IDS": ORG,
                       "LETTER_BENCH_CANARY_PROJECT_IDS": PILOT, "LETTER_BENCH_CANARY_USER_IDS": users}.items():
        monkeypatch.setattr(settings, key, value, raising=False)
    assert not getattr(settings, "APP_REDIS_URL", None) and not getattr(settings, "RUNTIME_STATE_REDIS_URL", None)

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"letter_bench_staff_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    try:
        await _seed(db)
        transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(db, client)
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


def _run(scenario) -> Any:
    return asyncio.run(scenario())


REFUSED = ["unallocated", "sibling_only", "foreign_only", "suspended", "expired", "client_with_allocation"]


# --------------------------------------------------------------------------- #
# Reaching the allocated project's letters
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("persona", ["drafter", "reviewer", "approver"])
def test_allocated_staff_open_the_pilot_letter_and_its_bench(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            letter = await env.call(persona, "GET", f"/api/letters/{LETTER}")
            assert letter.status_code == 200, letter.text
            bench = await env.call(persona, "GET", f"/api/letters/{LETTER}/bench")
            assert bench.status_code == 200, bench.text

    _run(scenario)


@pytest.mark.parametrize("persona", ["drafter", "reviewer", "approver"])
def test_allocated_staff_list_only_the_allocated_project(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert await env.listed(persona) == [LETTER]
            assert await env.listed(persona, project_id=PILOT) == [LETTER]
            assert await env.listed(persona, project_id=SIBLING) == []
            assert await env.listed(persona, organization_id=OTHER_ORG) == []

    _run(scenario)


@pytest.mark.parametrize("persona", REFUSED + ["weak_role"])
def test_without_a_live_allocation_for_the_project_nothing_opens(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            letter = await env.call(persona, "GET", f"/api/letters/{LETTER}")
            assert letter.status_code in {403, 404}, (persona, letter.status_code, letter.text)
            bench = await env.call(persona, "GET", f"/api/letters/{LETTER}/bench")
            assert bench.status_code in {403, 404}, (persona, bench.status_code, bench.text)
            assert LETTER not in await env.listed(persona)

    _run(scenario)


@pytest.mark.parametrize("letter_id", [SIBLING_LETTER, FOREIGN_LETTER, ORG_LETTER])
def test_a_project_allocation_reaches_no_other_letter(monkeypatch, letter_id) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            for persona in ("drafter", "reviewer", "approver"):
                letter = await env.call(persona, "GET", f"/api/letters/{letter_id}")
                assert letter.status_code in {403, 404}, (persona, letter.status_code, letter.text)
                bench = await env.call(persona, "GET", f"/api/letters/{letter_id}/bench")
                assert bench.status_code in {403, 404}, (persona, bench.status_code, bench.text)
                update = await env.call(persona, "PUT", f"/api/letters/{letter_id}", json={"title": "Taken"})
                assert update.status_code == 403, (persona, update.status_code, update.text)

    _run(scenario)


def test_an_organisation_wide_allocation_reaches_every_project_of_that_organisation_only(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert await env.listed("org_wide") == sorted([LETTER, SIBLING_LETTER, ORG_LETTER])
            for letter_id in (LETTER, SIBLING_LETTER, ORG_LETTER):
                assert (await env.call("org_wide", "GET", f"/api/letters/{letter_id}")).status_code == 200
            assert (await env.call("org_wide", "GET", f"/api/letters/{FOREIGN_LETTER}")).status_code in {403, 404}

    _run(scenario)


# --------------------------------------------------------------------------- #
# Each person works with their own permission
# --------------------------------------------------------------------------- #
def test_the_drafter_edits_the_letter_and_the_others_cannot(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            for persona in ("reviewer", "approver", "narrow_allocation"):
                refused = await env.call(persona, "PUT", f"/api/letters/{LETTER}", json={"title": "Changed"})
                assert refused.status_code == 403, (persona, refused.status_code, refused.text)
            saved = await env.call("drafter", "PUT", f"/api/letters/{LETTER}", json={"title": "Reply to CTR/118 (rev)"})
            assert saved.status_code == 200, saved.text
            stored = await env.db.letters.find_one({"_id": ObjectId(LETTER)})
            assert stored["title"] == "Reply to CTR/118 (rev)"

    _run(scenario)


def test_an_action_with_no_drafting_permission_is_refused_to_staff() -> None:
    """``delete`` and an unnamed ``admin`` have no staff permission: refused before any lookup."""
    from rbac_backend.core.security import CurrentUser
    from rbac_backend.services.authorization_service import AuthorizationService
    from rbac_backend.utils.error_handler import AuthorizationError

    staff = CurrentUser(id="user-drafter", username="drafter", email="drafter@example.com", roles=["some-role-id"],
                        account_type=STAFF)
    letter = {"_id": LETTER, "organization_id": ORG, "project_id": PILOT}
    for action in ("delete", "admin", "create"):
        with pytest.raises(AuthorizationError):
            asyncio.run(AuthorizationService().check_letter_access(staff, letter, action))


def test_the_letter_screen_transitions_follow_the_same_chain(monkeypatch) -> None:
    """Submit / approve / complete on the letters screen, each by the person whose stage it is."""

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            body = {"draft_run_id": RUN}
            await env.db.letters.update_one(
                {"_id": ObjectId(LETTER)}, {"$set": {"content": "We do not accept the claim.", "status": "Draft"}}
            )
            for persona in ("reviewer", "approver", "narrow_allocation", "unallocated", "sibling_only"):
                refused = await env.call(persona, "POST", f"/api/letters/{LETTER}/submit", json=body)
                assert refused.status_code == 403, (persona, refused.status_code, refused.text)
            submitted = await env.call("drafter", "POST", f"/api/letters/{LETTER}/submit", json=body)
            assert submitted.status_code == 200, submitted.text

            for persona in ("drafter", "approver"):
                refused = await env.call(persona, "POST", f"/api/letters/{LETTER}/approve", json=body)
                assert refused.status_code == 403, (persona, refused.status_code, refused.text)
            approved = await env.call("reviewer", "POST", f"/api/letters/{LETTER}/approve", json=body)
            assert approved.status_code == 200, approved.text

            for persona in ("drafter", "reviewer"):
                refused = await env.call(persona, "POST", f"/api/letters/{LETTER}/complete", json=body)
                assert refused.status_code == 403, (persona, refused.status_code, refused.text)
            completed = await env.call("approver", "POST", f"/api/letters/{LETTER}/complete", json=body)
            assert completed.status_code == 200, completed.text
            stored = await env.db.letters.find_one({"_id": ObjectId(LETTER)})
            assert stored["status"] == "Completed"
            run = await env.db.letter_draft_runs.find_one({"run_id": RUN})
            assert [(step["stage"], step["approved_by"]) for step in run["approvals"]] == [
                ("drafter", "user-drafter"), ("reviewer", "user-reviewer"), ("final", "user-approver"),
            ]

    _run(scenario)


def test_three_different_people_walk_the_approval_chain(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            # Nobody signs a stage that is not theirs.
            assert (await env.approve("reviewer", "drafter")).status_code == 403
            assert (await env.approve("approver", "drafter")).status_code == 403
            assert (await env.approve("drafter", "drafter")).status_code == 200
            assert (await env.approve("drafter", "reviewer")).status_code == 403
            assert (await env.approve("approver", "reviewer")).status_code == 403
            assert (await env.approve("reviewer", "reviewer")).status_code == 200
            assert (await env.approve("drafter", "final")).status_code == 403
            assert (await env.approve("reviewer", "final")).status_code == 403
            final = await env.approve("approver", "final")
            assert final.status_code == 200, final.text
            run = await env.db.letter_draft_runs.find_one({"run_id": RUN})
            assert [(step["stage"], step["approved_by"]) for step in run["approvals"]] == [
                ("drafter", "user-drafter"), ("reviewer", "user-reviewer"), ("final", "user-approver"),
            ]

    _run(scenario)


@pytest.mark.parametrize("persona", REFUSED)
def test_without_a_live_allocation_no_stage_is_signed(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.approve(persona, "drafter")
            assert response.status_code == 403, (persona, response.status_code, response.text)
            run = await env.db.letter_draft_runs.find_one({"run_id": RUN})
            assert not run.get("approvals")

    _run(scenario)


# --------------------------------------------------------------------------- #
# Starting a reply from the client's incoming letter
# --------------------------------------------------------------------------- #
def test_the_drafter_opens_a_bench_from_a_document_of_the_allocated_project_only(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.letter_position_boards.delete_many({})
            opened = await env.call("drafter", "POST", "/api/letters/bench/open",
                                    json={"incoming_document_id": DOC})
            assert opened.status_code == 200, opened.text
            for document in (SIBLING_DOC, ORG_DOC):
                refused = await env.call("drafter", "POST", "/api/letters/bench/open",
                                         json={"incoming_document_id": document})
                assert refused.status_code == 403, (document, refused.status_code, refused.text)
            # A reviewer's role does not start requests.
            reviewer = await env.call("reviewer", "POST", "/api/letters/bench/open",
                                      json={"incoming_document_id": DOC})
            assert reviewer.status_code == 403, reviewer.text

    _run(scenario)


@pytest.mark.parametrize("persona", REFUSED)
def test_without_a_live_allocation_no_bench_is_opened(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.letter_position_boards.delete_many({})
            response = await env.call(persona, "POST", "/api/letters/bench/open",
                                      json={"incoming_document_id": DOC})
            assert response.status_code == 403, (persona, response.status_code, response.text)
            assert await env.db.letter_position_boards.count_documents({}) == 0

    _run(scenario)


# --------------------------------------------------------------------------- #
# Contract evidence: the allocation is the staff account's scope there too
# --------------------------------------------------------------------------- #
async def _universe_contracts(db: Any, persona: str, project: str) -> tuple:
    """The contracts whose evidence this account may draw on for one project."""
    from rbac_backend.core.security import resolve_stored_principal
    from rbac_backend.models.contract_document import CurrentState
    from rbac_backend.services.contract_scope_resolver import resolve_authorized_project_universe

    user = await resolve_stored_principal(db, f"user-{persona}")
    universe = await resolve_authorized_project_universe(
        db, user, organization_id=ORG, project_id=project, mode=CurrentState()
    )
    return universe.contract_ids


async def _seed_applicability(db: Any) -> None:
    await db.contract_document_applicability.insert_many([
        {"_id": "appl-pilot", "organization_id": ORG, "project_id": PILOT, "contract_id": "contract-pilot"},
        {"_id": "appl-sibling", "organization_id": ORG, "project_id": SIBLING, "contract_id": "contract-sibling"},
    ])


@pytest.mark.parametrize("persona", ["drafter", "reviewer", "approver"])
def test_allocated_staff_draw_on_the_contract_evidence_of_the_allocated_project(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_applicability(env.db)
            assert await _universe_contracts(env.db, persona, PILOT) == ("contract-pilot",)
            assert await _universe_contracts(env.db, persona, SIBLING) == ()

    _run(scenario)


@pytest.mark.parametrize("persona", REFUSED + ["weak_role"])
def test_without_a_live_allocation_naming_document_view_there_is_no_contract_evidence(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_applicability(env.db)
            assert await _universe_contracts(env.db, persona, PILOT) == ()

    _run(scenario)


def test_an_allocation_that_does_not_name_document_view_gives_no_contract_evidence(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_applicability(env.db)
            # The role holds dms.document.view; this allocation names only drafting.request.view.
            assert await _universe_contracts(env.db, "narrow_allocation", PILOT) == ()

    _run(scenario)


def test_an_organisation_wide_allocation_draws_on_each_project_of_that_organisation(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _seed_applicability(env.db)
            assert await _universe_contracts(env.db, "org_wide", PILOT) == ("contract-pilot",)
            assert await _universe_contracts(env.db, "org_wide", SIBLING) == ("contract-sibling",)

    _run(scenario)
