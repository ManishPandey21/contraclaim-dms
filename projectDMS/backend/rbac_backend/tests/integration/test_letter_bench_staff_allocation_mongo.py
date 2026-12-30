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
* a project allocation never reaches a letter or document that has no project;
* the represented party of a project: stated by an Organisation Admin of that
  organisation or a Super Admin, never assumed, and no grant of access;
* the conflict-of-interest hold: an allocation that would put one person with
  opposing parties on the same real project gives no access until a Super Admin
  has reviewed it, and nothing about it names one client to another;
* the allocation management routes (the Staff and Expert Allocation screen):
  one staff account on several projects of several organisations, each
  allocation with its own permissions; dates that are stored as dates and so
  work; suspension, resumption and revocation; what is refused at creation; who
  may manage; the staff-wise and project-wise listing and the history.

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
    from rbac_backend.routers import (
        engagements,
        letter_bench,
        letter_drafting,
        letters,
        notifications,
        rbac_monetization,
        search,
    )

    app = FastAPI()
    app.include_router(rbac_monetization.router, prefix="/api")
    app.include_router(engagements.router, prefix="/api")
    app.include_router(letter_bench.router, prefix="/api")
    app.include_router(letter_drafting.router, prefix="/api")
    app.include_router(letters.router, prefix="/api")
    app.include_router(notifications.router, prefix="/api")
    app.include_router(search.router, prefix="/api")
    assert not app.dependency_overrides
    return app


#: "All Organisations" / "All Projects": the browser sends no selection.
ALL_SELECTED = {"X-Org-Id": "", "X-Proj-Id": ""}


def _final_approval_proof(persona: str) -> Dict[str, str]:
    """What the browser holds once the person has re-entered their password to give the last signature."""
    from rbac_backend.services.step_up_service import LETTER_FINAL_APPROVAL_ACTION, StepUpService

    return {
        "X-Step-Up-Token": StepUpService().create_token(
            user_id=f"user-{persona}", action=LETTER_FINAL_APPROVAL_ACTION
        )
    }


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        self.db, self._client = db, client

    async def call(self, persona: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        # The navbar selection a staff member makes: the allocated organisation and project.
        headers = {"Authorization": f"Bearer {_token(persona)}", "X-Org-Id": ORG, "X-Proj-Id": PILOT}
        headers.update(_final_approval_proof(persona))
        headers.update(kwargs.pop("headers", {}))
        return await self._client.request(method, path, headers=headers, **kwargs)

    async def approve(self, persona: str, stage: str) -> httpx.Response:
        return await self.call(persona, "POST", f"/api/letters/{LETTER}/drafting/runs/{RUN}/approve-stage",
                               json={"stage": stage})

    async def listed(self, persona: str, **params: str) -> List[str]:
        """Everything the account may list: "All Organisations" / "All Projects" in the navbar.

        Since CL-4B the list is pinned to a selection that was made, so the
        account's whole reach is what it lists with nothing selected.
        """
        response = await self.call(persona, "GET", "/api/letters", params=params, headers=ALL_SELECTED)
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
            # With the allocated project selected the list is that project's, and
            # a filter that leaves the selection is refused, not answered empty.
            selected = await env.call(persona, "GET", "/api/letters")
            assert selected.status_code == 200, selected.text
            assert [str(row.get("id") or row.get("_id")) for row in selected.json()] == [LETTER]
            outside = await env.call(persona, "GET", "/api/letters", params={"project_id": SIBLING})
            assert outside.status_code == 403, outside.text
            assert outside.json()["detail"]["code"] == "context_forbidden"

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
                opened = await env.call("org_wide", "GET", f"/api/letters/{letter_id}", headers=ALL_SELECTED)
                assert opened.status_code == 200, (letter_id, opened.text)
            foreign = await env.call("org_wide", "GET", f"/api/letters/{FOREIGN_LETTER}", headers=ALL_SELECTED)
            assert foreign.status_code in {403, 404}
            # With the pilot project selected, the sibling project's letter is outside the selection.
            outside = await env.call("org_wide", "GET", f"/api/letters/{SIBLING_LETTER}")
            assert outside.status_code == 403, outside.text
            assert outside.json()["detail"]["code"] == "context_forbidden"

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


def test_the_reviewer_and_the_approver_send_a_letter_back_without_editing_it(monkeypatch) -> None:
    """Each returns the letter from their own stage; nobody else may, and the text stays as it was."""

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            path, body = f"/api/letters/{LETTER}/send-back", {"comment": "Cite the clause."}
            text = "We do not accept the claim."

            async def stored() -> Dict[str, Any]:
                return await env.db.letters.find_one({"_id": ObjectId(LETTER)})

            await env.db.letters.update_one({"_id": ObjectId(LETTER)}, {"$set": {"content": text, "status": "Draft"}})
            early = await env.call("reviewer", "POST", path, json=body)
            assert early.status_code == 409, early.text

            run = {"draft_run_id": RUN}
            assert (await env.call("drafter", "POST", f"/api/letters/{LETTER}/submit", json=run)).status_code == 200
            for persona in ("drafter", "approver", "narrow_allocation", "unallocated", "sibling_only"):
                refused = await env.call(persona, "POST", path, json=body)
                assert refused.status_code == 403, (persona, refused.status_code, refused.text)
            for wrong, code in (({"comment": " "}, 422), ({"comment": "No.", "reject": True}, 409)):
                refused = await env.call("reviewer", "POST", path, json=wrong)
                assert refused.status_code == code, refused.text
            assert (await stored())["status"] == "Review"

            returned = await env.call("reviewer", "POST", path, json=body)
            assert returned.status_code == 200, returned.text
            letter = await stored()
            assert (letter["status"], letter["content"]) == ("Draft", text)
            assert letter["status_history"][-1]["comment"] == "Cite the clause."
            assert letter["status_history"][-1]["actor_id"] == "user-reviewer"

            again = await env.call("drafter", "POST", f"/api/letters/{LETTER}/submit", json=run)
            assert again.status_code == 200, again.text
            approved = await env.call(
                "reviewer", "POST", f"/api/letters/{LETTER}/approve", json={**run, "comment": "Checked."}
            )
            assert approved.status_code == 200, approved.text
            assert (await stored())["status_history"][-1]["comment"] == "Checked."

            for persona in ("drafter", "reviewer"):
                refused = await env.call(persona, "POST", path, json=body)
                assert refused.status_code == 403, (persona, refused.status_code, refused.text)
            back = await env.call("approver", "POST", path, json=body)
            assert back.status_code == 200, back.text
            assert (await stored())["status"] == "Review"
            assert (await env.call("reviewer", "POST", f"/api/letters/{LETTER}/approve", json=run)).status_code == 200
            rejected = await env.call("approver", "POST", path, json={"reject": True})
            assert rejected.status_code == 200, rejected.text
            assert (await stored())["status"] == "Rejected"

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


@pytest.mark.parametrize("persona", ["drafter", "reviewer", "approver"])
def test_the_letter_picker_finds_the_documents_of_the_allocated_project_only(monkeypatch, persona) -> None:
    """The "Reply to a letter" list is filled by the document search."""

    async def found(env: Env, params: Any = None, **kwargs: Any) -> set:
        response = await env.call(persona, "GET", "/api/search/documents", params=params, **kwargs)
        assert response.status_code == 200, response.text
        assert response.json()["total"] == len(response.json()["results"])
        return {row["_id"] for row in response.json()["results"]}

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert await found(env) == {DOC}
            assert await found(env, {"projects": PILOT}) == {DOC}
            # A filter narrows the selection, it never widens it.
            refused = await env.call(persona, "GET", "/api/search/documents", params={"projects": SIBLING})
            assert refused.status_code == 403, refused.text

    _run(scenario)


def test_an_organisation_wide_allocation_finds_every_document_of_that_organisation(monkeypatch) -> None:
    organisation = {"X-Org-Id": ORG, "X-Proj-Id": ""}

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.documents.insert_one(
                {"_id": "doc-foreign", "organization_id": OTHER_ORG, "project_id": FOREIGN, "subject": "Foreign"})
            await env.db.expert_allocations.update_one({"_id": "alloc-drafter"}, {"$set": {"project_id": None}})
            for params, expected in (({}, {DOC, SIBLING_DOC, ORG_DOC}), ({"projects": SIBLING}, {SIBLING_DOC})):
                response = await env.call("drafter", "GET", "/api/search/documents", params=params, headers=organisation)
                assert response.status_code == 200, response.text
                assert {row["_id"] for row in response.json()["results"]} == expected

    _run(scenario)


@pytest.mark.parametrize("persona", REFUSED)
def test_without_a_live_allocation_the_letter_picker_shows_nothing(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            for path in ("/api/search/documents", "/api/search/suggestions?q=de"):
                response = await env.call(persona, "GET", path)
                assert response.status_code == 403 or not (
                    response.json().get("results") or response.json().get("suggestions")), (persona, path, response.text)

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


# --------------------------------------------------------------------------- #
# Managing allocations: the Staff and Expert Allocation screen's routes
# --------------------------------------------------------------------------- #
ALLOCATIONS = "/api/rbac-monetization/expert-allocations"
SUBJECT = "user-unallocated"  # a staff drafter with no allocation at all
DRAFTER_GRANT = list(ROLE_PERMISSIONS["drafter"])
MANAGERS = {
    "superadmin": {"roles": ["superadmin"], "account_type": "client_user"},
    "manager": {"roles": ["contraclaim_drafting_manager"], "account_type": STAFF},
}


async def _seed_managers(db: Any) -> None:
    for name, spec in MANAGERS.items():
        await db.users.insert_one({
            "_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
            "first_name": name.title(), "last_name": "Admin", "organization_id": None, "organizations": [],
            "projects": [], **spec,
        })


def _step_up(persona: str, action: str = "expert_allocation.manage") -> Dict[str, str]:
    from rbac_backend.services.step_up_service import StepUpService

    return {"X-Step-Up-Token": StepUpService().create_token(user_id=f"user-{persona}", action=action)}


class Manage:
    """The allocation routes as one administrator calls them (no navbar selection)."""

    def __init__(self, env: Env, persona: str = "superadmin") -> None:
        self.env, self.persona = env, persona

    async def _call(self, method: str, path: str, *, step_up: bool = True, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {_token(self.persona)}"}
        if step_up:
            headers.update(_step_up(self.persona))
        return await self.env._client.request(method, path, headers=headers, **kwargs)

    async def create(self, *, step_up: bool = True, **fields: Any) -> httpx.Response:
        body = {"expert_user_id": SUBJECT, "organization_id": ORG, "project_id": PILOT,
                "assignment_role": "drafter", "permissions_granted": DRAFTER_GRANT, **fields}
        return await self._call("POST", ALLOCATIONS, step_up=step_up, json=body)

    async def created(self, **fields: Any) -> Dict[str, Any]:
        response = await self.create(**fields)
        assert response.status_code == 200, response.text
        return response.json()

    async def update(self, allocation_id: str, *, step_up: bool = True, **fields: Any) -> httpx.Response:
        return await self._call("PUT", f"{ALLOCATIONS}/{allocation_id}", step_up=step_up, json=fields)

    async def listed(self, **params: str) -> List[Dict[str, Any]]:
        response = await self._call("GET", ALLOCATIONS, step_up=False, params={"limit": "500", **params})
        assert response.status_code == 200, response.text
        return response.json()

    async def get(self, path: str = "") -> httpx.Response:
        return await self._call("GET", f"{ALLOCATIONS}{path}", step_up=False)


async def _opens(env: Env, letter_id: str, org: str, project: Optional[str]) -> int:
    headers = {"X-Org-Id": org, **({"X-Proj-Id": project} if project else {"X-Proj-Id": ""})}
    return (await env.call("unallocated", "GET", f"/api/letters/{letter_id}", headers=headers)).status_code


@asynccontextmanager
async def _managed(monkeypatch) -> AsyncIterator[Env]:
    async with _env(monkeypatch) as env:
        await _seed_managers(env.db)
        yield env


def test_one_staff_account_is_allocated_to_projects_of_several_organisations(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            assert await _opens(env, LETTER, ORG, PILOT) != 200
            await admin.created(project_id=PILOT)
            await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            assert await _opens(env, LETTER, ORG, PILOT) == 200
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) == 200
            # Two allocations are two grants, not one wider one: the sibling project stays shut.
            assert await _opens(env, SIBLING_LETTER, ORG, SIBLING) != 200
            await admin.created(project_id=SIBLING)
            assert await _opens(env, SIBLING_LETTER, ORG, SIBLING) == 200
            assert await env.listed("unallocated") == sorted([LETTER, SIBLING_LETTER, FOREIGN_LETTER])

    _run(scenario)


def test_the_permissions_of_one_allocation_do_not_carry_to_another(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.scope_service import ScopeService

        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            await admin.created(project_id=PILOT, permissions_granted=DRAFTER_GRANT)
            await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN,
                                permissions_granted=["drafting.request.view"])
            user = type("U", (), {"id": SUBJECT, "roles": [], "account_type": STAFF})()
            scope = ScopeService(env.db)

            async def may(permission: str, org: str, project: Optional[str]) -> bool:
                return await scope.has_expert_allocation(user, permission=permission, organization_id=org,
                                                         project_id=project, record_bound=True)

            assert await may("drafting.draft.edit", ORG, PILOT)
            assert not await may("drafting.draft.edit", OTHER_ORG, FOREIGN)
            assert await may("drafting.request.view", OTHER_ORG, FOREIGN)
            # A project allocation is not an organisation-wide one.
            assert not await may("drafting.draft.edit", ORG, SIBLING)
            assert not await may("drafting.draft.edit", ORG, None)

    _run(scenario)


def test_an_organisation_wide_allocation_is_made_by_naming_no_project(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            row = await Manage(env).created(project_id=None)
            assert row["covers"] == "organization" and row["project_id"] is None
            assert await _opens(env, LETTER, ORG, PILOT) == 200
            assert await _opens(env, SIBLING_LETTER, ORG, SIBLING) == 200
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200

    _run(scenario)


def test_dates_sent_through_the_api_are_stored_as_dates_and_are_honoured(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            now = datetime.now(timezone.utc)
            row = await admin.created(start_date=(now - timedelta(days=1)).isoformat(),
                                      end_date=(now + timedelta(days=30)).isoformat())
            stored = await env.db.expert_allocations.find_one({"expert_user_id": SUBJECT})
            assert isinstance(stored["start_date"], datetime) and isinstance(stored["end_date"], datetime)
            assert row["state"] == "active"
            assert await _opens(env, LETTER, ORG, PILOT) == 200

            # Not yet started: listed as scheduled, and no access.
            moved = await admin.update(row["id"], start_date=(now + timedelta(days=2)).isoformat())
            assert moved.status_code == 200 and moved.json()["state"] == "scheduled"
            assert await _opens(env, LETTER, ORG, PILOT) != 200

            # Ended: listed as expired, and no access. Clearing the end date restores it.
            ended = await admin.update(row["id"], start_date=None, end_date=(now - timedelta(minutes=1)).isoformat())
            assert ended.status_code == 200 and ended.json()["state"] == "expired"
            assert await _opens(env, LETTER, ORG, PILOT) != 200
            cleared = await admin.update(row["id"], end_date=None)
            assert cleared.json()["state"] == "active" and cleared.json()["end_date"] is None
            assert await _opens(env, LETTER, ORG, PILOT) == 200

    _run(scenario)


def test_suspending_resuming_and_revoking_an_allocation(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            row = await admin.created()
            assert await _opens(env, LETTER, ORG, PILOT) == 200

            assert (await admin.update(row["id"], status="inactive")).status_code == 400  # no reason
            suspended = await admin.update(row["id"], status="inactive", change_reason="On leave this week")
            assert suspended.status_code == 200 and suspended.json()["state"] == "suspended"
            assert await _opens(env, LETTER, ORG, PILOT) != 200

            resumed = await admin.update(row["id"], status="active")
            assert resumed.json()["state"] == "active"
            assert await _opens(env, LETTER, ORG, PILOT) == 200

            assert (await admin.update(row["id"], status="expired")).status_code == 400
            revoked = await admin.update(row["id"], status="revoked", change_reason="Engagement ended")
            assert revoked.status_code == 200 and revoked.json()["state"] == "revoked"
            assert revoked.json()["revoked_by"] == "user-superadmin"
            assert await _opens(env, LETTER, ORG, PILOT) != 200
            # Revocation is final: the row is not brought back, a new one is made.
            assert (await admin.update(row["id"], status="active")).status_code == 409
            assert await _opens(env, LETTER, ORG, PILOT) != 200
            await admin.created()
            assert await _opens(env, LETTER, ORG, PILOT) == 200

    _run(scenario)


@pytest.mark.parametrize("fields, status_code", [
    ({"expert_user_id": "user-nobody"}, 400),
    ({"expert_user_id": "user-client_with_allocation"}, 400),          # not a staff account
    ({"organization_id": "org-unknown"}, 400),
    ({"project_id": "proj-unknown"}, 400),
    ({"project_id": FOREIGN}, 400),                                     # a project of another organisation
    ({"permissions_granted": []}, 400),
    ({"permissions_granted": ["*"]}, 400),
    ({"permissions_granted": ["drafting.admin"]}, 400),
    ({"permissions_granted": ["drafting.draft.edti"]}, 400),            # misspelt
    ({"permissions_granted": ["roles:read"]}, 400),                     # not honoured through an allocation
    ({"assignment_role": "owner"}, 422),
    ({"status": "revoked"}, 400),
    ({"start_date": "2027-03-01T00:00:00Z", "end_date": "2027-02-01T00:00:00Z"}, 400),
    ({"end_date": "2020-01-01T00:00:00Z"}, 400),
])
def test_an_allocation_that_could_not_work_as_meant_is_refused(monkeypatch, fields, status_code) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            response = await Manage(env).create(**fields)
            assert response.status_code == status_code, response.text
            assert await env.db.expert_allocations.count_documents({"expert_user_id": fields.get("expert_user_id", SUBJECT),
                                                                    "created_by": "user-superadmin"}) == 0

    _run(scenario)


def test_a_disabled_staff_account_is_not_allocated(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            await env.db.users.update_one({"_id": SUBJECT}, {"$set": {"disabled": True}})
            assert (await Manage(env).create()).status_code == 400

    _run(scenario)


def test_a_second_standing_allocation_for_the_same_scope_is_refused(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            row = await admin.created()
            assert (await admin.create()).status_code == 409
            # A suspended one still stands; a different scope is a different allocation.
            await admin.update(row["id"], status="inactive", change_reason="Paused for now")
            assert (await admin.create()).status_code == 409
            assert (await admin.create(project_id=None)).status_code == 200
            assert (await admin.create(project_id=SIBLING)).status_code == 200
            # Once it has ended, a new one for the same scope is accepted.
            await admin.update(row["id"], status="revoked", change_reason="Replaced by a new one")
            assert (await admin.create()).status_code == 200

    _run(scenario)


def test_an_unknown_allocation_is_not_found(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            for allocation_id in (str(ObjectId()), "no-such-allocation"):
                assert (await admin.update(allocation_id, status="active")).status_code == 404
                assert (await admin.get(f"/{allocation_id}/history")).status_code == 404

    _run(scenario)


def test_only_an_allocation_manager_reaches_the_management_routes(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            row = await Manage(env).created()
            # Staff who draft, and a client account, manage nothing and learn nothing.
            for persona in ("drafter", "reviewer", "approver", "client_with_allocation"):
                outsider = Manage(env, persona)
                assert (await outsider.get()).status_code == 403
                assert (await outsider.get("/options")).status_code == 403
                assert (await outsider.get(f"/{row['id']}/history")).status_code == 403
                assert (await outsider.get(f"/{ObjectId()}/history")).status_code == 403
                assert (await outsider.create(project_id=SIBLING)).status_code == 403
                assert (await outsider.update(row["id"], status="revoked", change_reason="not allowed")).status_code == 403
            # A change needs the step-up confirmation, even from a Super Admin.
            admin = Manage(env)
            assert (await admin.create(project_id=SIBLING, step_up=False)).status_code == 403
            assert (await admin.update(row["id"], step_up=False, status="revoked",
                                       change_reason="not confirmed")).status_code == 403
            assert (await env.db.expert_allocations.find_one({"_id": ObjectId(row["id"])}))["status"] == "active"
            # The ContraClaim Drafting Manager role manages allocations for every client.
            manager = Manage(env, "manager")
            assert (await manager.get("/options")).status_code == 200
            made = await manager.create(organization_id=OTHER_ORG, project_id=FOREIGN)
            assert made.status_code == 200, made.text
            assert (await manager.update(made.json()["id"], status="inactive",
                                         change_reason="Checked by manager")).status_code == 200

    _run(scenario)


def test_the_listing_reads_staff_wise_and_project_wise(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            await env.db.users.update_one({"_id": SUBJECT}, {"$set": {"first_name": "Asha", "last_name": "Rao"}})
            mine = await admin.created(project_id=PILOT, work_order_reference="WO-17")
            await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN, assignment_role="approver",
                                permissions_granted=ROLE_PERMISSIONS["approver"])

            staff_wise = await admin.listed(expert_user_id=SUBJECT)
            assert {(row["organization_name"], row["project_name"]) for row in staff_wise} == {("A", "Pilot"), ("B", "Foreign")}
            assert {row["expert_name"] for row in staff_wise} == {"Asha Rao"}

            project_wise = await admin.listed(organization_id=ORG, project_id=PILOT, state="active")
            assert mine["id"] in {row["id"] for row in project_wise}
            assert {row["expert_user_id"] for row in project_wise} >= {SUBJECT, "user-drafter", "user-reviewer"}
            # The seeded expired and suspended rows are told apart from the live ones.
            states = {row["id"]: row["state"] for row in await admin.listed(organization_id=ORG)}
            assert states["alloc-expired"] == "expired" and states["alloc-suspended"] == "suspended"
            assert "alloc-expired" not in {row["id"] for row in project_wise}

            assert [row["id"] for row in await admin.listed(assignment_role="approver", expert_user_id=SUBJECT)] != []
            assert {row["id"] for row in await admin.listed(search="wo-17")} == {mine["id"]}
            assert {row["expert_user_id"] for row in await admin.listed(search="asha")} == {SUBJECT}

    _run(scenario)


def test_the_form_choices_name_staff_organisations_projects_roles_and_permissions(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.allocation_catalogue import ROLE_PRESETS, is_allocatable, stage_signing_conflict

        async with _managed(monkeypatch) as env:
            response = await Manage(env).get("/options")
            assert response.status_code == 200, response.text
            options = response.json()
            staff = {row["id"]: row for row in options["staff"]}
            # Staff accounts only: the client account and the Super Admin are not offered.
            assert "user-drafter" in staff and "user-manager" in staff
            assert "user-client_with_allocation" not in staff and "user-superadmin" not in staff
            assert "drafting.draft.edit" in staff["user-drafter"]["role_permissions"]
            assert "drafting.final.approve" not in staff["user-drafter"]["role_permissions"]
            organisations = {row["id"]: row for row in options["organizations"]}
            assert {p["id"] for p in organisations[ORG]["projects"]} == {PILOT, SIBLING}
            assert {p["id"] for p in organisations[OTHER_ORG]["projects"]} == {FOREIGN}
            roles = {row["value"] for row in options["roles"]}
            assert roles == {"drafter", "reviewer", "senior_reviewer", "approver", "contract_expert",
                             "contract_manager", "drafting_manager"}
            names = {row["name"] for row in options["permissions"]}
            assert "drafting.admin" not in names and "*" not in names and "roles:read" not in names
            # Every starting list is grantable, and none signs more than one stage of a letter.
            for preset in ROLE_PRESETS.values():
                assert all(is_allocatable(name) for name in preset["permissions"])
                assert stage_signing_conflict(preset["permissions"]) == []

    _run(scenario)


def test_every_change_of_an_allocation_is_kept_in_its_history(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            admin = Manage(env)
            row = await admin.created(allocation_reason="Pilot drafting")
            await admin.update(row["id"], assignment_role="reviewer", permissions_granted=ROLE_PERMISSIONS["reviewer"])
            await Manage(env, "manager").update(row["id"], status="inactive", change_reason="Paused by manager")
            await admin.update(row["id"], status="active")
            await admin.update(row["id"], status="revoked", change_reason="Engagement ended")

            response = await admin.get(f"/{row['id']}/history")
            assert response.status_code == 200, response.text
            history = response.json()
            assert [entry["action"] for entry in history] == ["created", "updated", "suspended", "resumed", "revoked"]
            assert [entry["actor_id"] for entry in history] == ["user-superadmin", "user-superadmin", "user-manager",
                                                                "user-superadmin", "user-superadmin"]
            assert history[2]["actor_name"] == "Manager Admin" and history[2]["reason"] == "Paused by manager"
            changed = {change["field"]: change for change in history[1]["changes"]}
            assert changed["assignment_role"]["before"] == "drafter" and changed["assignment_role"]["after"] == "reviewer"
            assert "permissions_granted" in changed
            assert {change["field"] for change in history[4]["changes"]} == {"status"}
            # A row written before changes were recorded still shows where it began.
            legacy = (await admin.get("/alloc-drafter/history")).json()
            assert [entry["action"] for entry in legacy] == ["created"] and legacy[0]["from_record"] is True

    _run(scenario)


@pytest.mark.parametrize("role", ["approver", "contract_expert", "contract_manager"])
def test_the_newer_service_roles_grant_only_what_the_allocation_names(monkeypatch, role) -> None:
    async def scenario() -> None:
        from rbac_backend.services.scope_service import ScopeService

        async with _managed(monkeypatch) as env:
            # Written directly with no permission list: the role name alone grants nothing.
            await env.db.expert_allocations.insert_one({
                "_id": "alloc-bare", "expert_user_id": SUBJECT, "status": "active", "organization_id": ORG,
                "project_id": PILOT, "assignment_role": role, "permissions_granted": [],
            })
            user = type("U", (), {"id": SUBJECT, "roles": [], "account_type": STAFF})()
            for permission in ("drafting.request.view", "drafting.draft.edit", "drafting.review.approve",
                               "drafting.final.approve", "dms.document.view"):
                assert not await ScopeService(env.db).has_expert_allocation(
                    user, permission=permission, organization_id=ORG, project_id=PILOT)

    _run(scenario)


def test_one_person_holding_two_signing_permissions_is_reported_and_still_signs_one_stage(monkeypatch) -> None:
    async def scenario() -> None:
        async with _managed(monkeypatch) as env:
            both = DRAFTER_GRANT + ["drafting.review.perform", "drafting.review.approve"]
            row = await Manage(env).created(permissions_granted=both)
            assert row["stage_signing_conflict"] == ["drafting.draft.submit_for_review", "drafting.review.approve"]
            # The allocation is not what separates duties: the approval chain is, per letter
            # (test_letter_bench_approval_sod_mongo.py). The role still has to hold the permission.
            assert (await env.approve("unallocated", "reviewer")).status_code == 403

    _run(scenario)


# --------------------------------------------------------------------------- #
# The represented party of a project
# --------------------------------------------------------------------------- #
PARTY = "/api/engagements/represented-party"
CONTEXT = "/api/engagements/context"
CLIENTS = {
    "orgadmin": {"roles": ["orgadmin"], "organization_id": ORG, "organizations": [ORG]},
    "orguser": {"roles": ["orguser"], "organization_id": ORG, "organizations": [ORG]},
    "other_orgadmin": {"roles": ["orgadmin"], "organization_id": OTHER_ORG, "organizations": [OTHER_ORG]},
}
CONTRACTOR = {"represented_party": "contractor", "represented_party_name": "ABC Infra JV",
              "acting_as": "the_party", "capacity": "Contractor under the Contract Agreement"}
EMPLOYER = {"represented_party": "employer", "represented_party_name": "State Rail Corporation",
            "acting_as": "adviser_to_the_party", "capacity": "Employer; advised by its claims consultant"}


@asynccontextmanager
async def _engaged(monkeypatch) -> AsyncIterator[Env]:
    async with _managed(monkeypatch) as env:
        for name, spec in CLIENTS.items():
            await env.db.users.insert_one({
                "_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
                "account_type": "client_user", "projects": [], **spec,
            })
        yield env


async def _as(env: Env, persona: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
    headers = {"Authorization": f"Bearer {_token(persona)}", **kwargs.pop("headers", {})}
    return await env._client.request(method, path, headers=headers, **kwargs)


async def _set_party(env: Env, persona: str, org: str, project: str, **fields: Any) -> httpx.Response:
    return await _as(env, persona, "PUT", PARTY, json={"organization_id": org, "project_id": project, **fields})


async def _party(env: Env, persona: str, org: str, project: str, path: str = PARTY) -> httpx.Response:
    return await _as(env, persona, "GET", path, params={"organization_id": org, "project_id": project})


def test_the_represented_party_is_not_set_until_someone_states_it(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            # An organisation called "Contractor Ltd" and an account titled "Contractor's
            # Representative" say nothing about whom the project is worked for.
            await env.db.organizations.update_one({"_id": ORG}, {"$set": {"name": "Contractor Ltd"}})
            await env.db.users.update_one({"_id": "user-orgadmin"}, {"$set": {"job_title": "Contractor's Representative"}})
            response = await _party(env, "orgadmin", ORG, PILOT)
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["state"] == "not_set" and body["represented_party"] is None
            assert body["represented_party_name"] is None and body["grants_access"] is False
            context = (await _party(env, "orgadmin", ORG, PILOT, CONTEXT)).json()
            assert context["represented_party"]["state"] == "not_set"
            assert context["user"]["access_basis"] == "client_membership"

    _run(scenario)


def test_an_organisation_admin_sets_and_changes_it_for_a_project_of_their_organisation(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            response = await _set_party(env, "orgadmin", ORG, PILOT, **CONTRACTOR,
                                        correspondence_author="Project Director",
                                        correspondence_recipient_party="engineer",
                                        correspondence_recipient="The Engineer's Representative")
            assert response.status_code == 200, response.text
            body = response.json()
            assert (body["state"], body["represented_party"], body["revision"]) == ("set", "contractor", 1)
            assert body["set_by"] == "user-orgadmin" and body["correspondence_recipient_party"] == "engineer"
            # Each project has its own record: the sibling project is still unstated.
            assert (await _party(env, "orgadmin", ORG, SIBLING)).json()["state"] == "not_set"

            # A change needs a reason and the revision that was read.
            assert (await _set_party(env, "orgadmin", ORG, PILOT, **EMPLOYER)).status_code == 400
            assert (await _set_party(env, "orgadmin", ORG, PILOT, **EMPLOYER, expected_revision=7,
                                     reason="Recorded against the wrong party")).status_code == 409
            changed = await _set_party(env, "orgadmin", ORG, PILOT, **EMPLOYER, expected_revision=1,
                                       reason="Recorded against the wrong party")
            assert changed.status_code == 200, changed.text
            assert (changed.json()["represented_party"], changed.json()["revision"]) == ("employer", 2)

            history = (await _party(env, "orgadmin", ORG, PILOT, f"{PARTY}/history")).json()
            assert [entry["action"] for entry in history] == ["represented_party_set", "represented_party_changed"]
            assert history[1]["reason"] == "Recorded against the wrong party"
            assert {"field": "represented_party", "before": "contractor", "after": "employer"} in history[1]["changes"]
            assert await env.db.audit_events.count_documents({"action": {"$regex": r"^engagement\."}}) == 2

    _run(scenario)


def test_a_super_admin_sets_it_for_a_project_staff_are_allocated_to(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            assert (await _set_party(env, "superadmin", ORG, PILOT, **CONTRACTOR)).status_code == 200
            assert (await _set_party(env, "superadmin", OTHER_ORG, FOREIGN, **EMPLOYER)).status_code == 200
            # The same person works for the Contractor on one project and the Employer on another.
            admin = Manage(env)
            await admin.created(project_id=PILOT)
            await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            mine = (await _party(env, "unallocated", ORG, PILOT, CONTEXT)).json()
            theirs = (await _party(env, "unallocated", OTHER_ORG, FOREIGN, CONTEXT)).json()
            assert mine["represented_party"]["represented_party"] == "contractor"
            assert theirs["represented_party"]["represented_party"] == "employer"
            assert mine["user"]["access_basis"] == "expert_allocation" and len(mine["user"]["allocations"]) == 1
            # A project of another organisation, or one that does not exist, is not found.
            assert (await _set_party(env, "superadmin", OTHER_ORG, PILOT, **CONTRACTOR)).status_code == 404
            assert (await _set_party(env, "superadmin", ORG, "no-such-project", **CONTRACTOR)).status_code == 404

    _run(scenario)


@pytest.mark.parametrize("persona", ["orguser", "other_orgadmin", "drafter", "manager"])
def test_nobody_else_sets_the_represented_party(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            response = await _set_party(env, persona, ORG, PILOT, **CONTRACTOR)
            assert response.status_code == 403, response.text
            assert await env.db.project_engagements.count_documents({}) == 0

    _run(scenario)


def test_the_represented_party_gives_no_access(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            before = await env.db.expert_allocations.count_documents({})
            assert await _opens(env, LETTER, ORG, PILOT) != 200
            assert (await _set_party(env, "superadmin", ORG, PILOT, **CONTRACTOR)).status_code == 200
            # Nothing opens for an account because a party was stated ...
            assert await _opens(env, LETTER, ORG, PILOT) != 200
            assert await env.listed("unallocated") == []
            assert await env.db.expert_allocations.count_documents({}) == before
            # ... and the record is read only by those who already reach the project.
            for persona in ("unallocated", "other_orgadmin", "foreign_only", "sibling_only"):
                for path in (PARTY, CONTEXT, f"{PARTY}/history"):
                    assert (await _party(env, persona, ORG, PILOT, path)).status_code == 403, (persona, path)
            assert (await _party(env, "drafter", ORG, PILOT)).json()["represented_party"] == "contractor"
            assert (await _party(env, "drafter", ORG, SIBLING)).status_code == 403

    _run(scenario)


# --------------------------------------------------------------------------- #
# Conflict of interest: one person, opposing parties, the same real project
# --------------------------------------------------------------------------- #
COI = "/api/conflict-of-interest"
REVIEW_ACTION = "conflict_of_interest.review"
APPROVAL = {"decision": "approve", "reason": "Different disputes; the two teams do not overlap",
            "safeguards": "Separate teams and folders; no shared drafting",
            "client_consent": "Both clients consented in writing on 20 Dec 2026"}


class Review:
    """The conflict-of-interest routes as one account calls them."""

    def __init__(self, env: Env, persona: str = "superadmin") -> None:
        self.env, self.persona = env, persona

    async def call(self, method: str, path: str, *, step_up: bool = True, **kwargs: Any) -> httpx.Response:
        headers = _step_up(self.persona, REVIEW_ACTION) if step_up else {}
        return await _as(self.env, self.persona, method, f"{COI}{path}", headers=headers, **kwargs)

    async def link(self, first: tuple, second: tuple, relation: str = "same_real_project") -> httpx.Response:
        projects = [{"organization_id": org, "project_id": project} for org, project in (first, second)]
        return await self.call("POST", "/project-links", json={
            "projects": projects, "relation": relation, "reason": "Both records are Package KNPCC-05"})

    async def open_reviews(self) -> List[Dict[str, Any]]:
        response = await self.call("GET", "/reviews", step_up=False, params={"state": "open"})
        assert response.status_code == 200, response.text
        return response.json()

    async def decide(self, review_id: str, *, step_up: bool = True, **body: Any) -> httpx.Response:
        return await self.call("POST", f"/reviews/{review_id}/decision", step_up=step_up, json=body)


async def _opposed(env: Env, *, pilot: Optional[Dict[str, Any]] = CONTRACTOR,
                   foreign: Optional[Dict[str, Any]] = EMPLOYER, link: bool = True) -> None:
    """PILOT (organisation A) and FOREIGN (organisation B) as two clients' records of one project."""
    if pilot:
        assert (await _set_party(env, "superadmin", ORG, PILOT, **pilot)).status_code == 200
    if foreign:
        assert (await _set_party(env, "superadmin", OTHER_ORG, FOREIGN, **foreign)).status_code == 200
    if link:
        response = await Review(env).link((ORG, PILOT), (OTHER_ORG, FOREIGN))
        assert response.status_code == 200, response.text


def test_an_allocation_to_the_opposing_party_on_the_same_real_project_is_held(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            await _opposed(env)
            admin = Manage(env, "manager")
            first = await admin.created(project_id=PILOT)
            assert first["state"] == "active" and first["conflict_review"] is None
            second = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            # The second allocation exists and gives nothing; the first is untouched.
            assert second["state"] == "held" and second["status"] == "active"
            assert await _opens(env, LETTER, ORG, PILOT) == 200
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200
            assert await env.listed("unallocated") == [LETTER]
            scope = (await _as(env, "unallocated", "GET", f"{ALLOCATIONS}/my-navigation-scope")).json()
            assert [row["_id"] for row in scope["organizations"]] == [ORG]
            assert (await _party(env, "unallocated", OTHER_ORG, FOREIGN, CONTEXT)).status_code == 403
            # A suspend-and-resume by the allocation manager does not lift it.
            assert (await admin.update(second["id"], status="inactive", change_reason="Trying again")).status_code == 200
            resumed = await admin.update(second["id"], status="active", change_reason="Trying again")
            assert resumed.json()["state"] == "held"
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200

    _run(scenario)


def test_what_a_hold_says_names_no_other_client_except_to_the_reviewer(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            await _opposed(env)
            admin = Manage(env, "manager")
            await admin.created(project_id=PILOT)
            created = await admin.create(organization_id=OTHER_ORG, project_id=FOREIGN)
            held = created.json()
            # The manager is told there is a review, and no more.
            assert set(held["conflict_review"]) == {"state", "raised_at", "decided_at"}
            assert ORG not in created.text and PILOT not in created.text
            history = await admin.get(f"/{held['id']}/history")
            assert history.status_code == 200 and ORG not in history.text and PILOT not in history.text
            # The review routes are closed to the manager, to both clients and to the person concerned.
            for persona in ("manager", "orgadmin", "other_orgadmin", "unallocated"):
                outsider = Review(env, persona)
                assert (await outsider.call("GET", "/reviews", step_up=False)).status_code == 403
                assert (await outsider.call("GET", "/project-links", step_up=False)).status_code == 403
                assert (await outsider.link((ORG, SIBLING), (OTHER_ORG, FOREIGN))).status_code == 403
            # No event filed under one client carries the other's organisation or project.
            for mine, theirs in ((ORG, (OTHER_ORG, FOREIGN)), (OTHER_ORG, (ORG, PILOT))):
                async for event in env.db.audit_events.find({"organization_id": mine}):
                    assert not any(value in str(event) for value in theirs), event["action"]
            # The reviewer sees both sides.
            (review,) = await Review(env).open_reviews()
            assert review["allocation_id"] == held["id"] and review["effect"] == "held"
            (entry,) = review["basis"]
            assert entry["match"] == "linked"
            assert sorted((ref["project_id"], ref["represented_party"]) for ref in entry["projects"]) == [
                (FOREIGN, "employer"), (PILOT, "contractor")]

    _run(scenario)


def test_a_super_admin_approves_with_a_reason_safeguards_and_consent(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            await _opposed(env)
            admin, reviewer = Manage(env), Review(env)
            await admin.created(project_id=PILOT)
            held = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            (review,) = await reviewer.open_reviews()

            assert (await reviewer.decide(review["id"], step_up=False, **APPROVAL)).status_code == 403
            for missing in ("reason", "safeguards", "client_consent"):
                body = {key: value for key, value in APPROVAL.items() if key != missing}
                assert (await reviewer.decide(review["id"], **body)).status_code in {400, 422}, missing
            assert (await reviewer.decide(review["id"], **{**APPROVAL, "reason": "ok"})).status_code == 422
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200

            decided = await reviewer.decide(review["id"], **APPROVAL)
            assert decided.status_code == 200, decided.text
            body = decided.json()
            assert body["state"] == "approved" and body["decided_by"] == "user-superadmin"
            assert body["safeguards"] == APPROVAL["safeguards"] and body["client_consent"] == APPROVAL["client_consent"]
            assert "does not override" in body["notice"]
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) == 200
            (row,) = await admin.listed(project_id=FOREIGN, expert_user_id=SUBJECT)
            assert row["id"] == held["id"] and row["state"] == "active" and row["conflict_review"]["state"] == "approved"
            # Decided once; and the approval is on the record with who, when and why.
            assert (await reviewer.decide(review["id"], **APPROVAL)).status_code == 409
            event = await env.db.audit_events.find_one({"action": "conflict_of_interest.approved"})
            assert event["actor_id"] == "user-superadmin" and event["reason"] == APPROVAL["reason"]
            assert event["organization_id"] is None
            # Approval opens the second engagement only: each allocation still reaches its own project alone.
            assert await env.listed("unallocated") == sorted([LETTER, FOREIGN_LETTER])
            assert await _opens(env, SIBLING_LETTER, ORG, SIBLING) != 200

    _run(scenario)


def test_a_rejection_needs_a_reason_and_revokes_the_allocation(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            await _opposed(env)
            admin, reviewer = Manage(env), Review(env)
            await admin.created(project_id=PILOT)
            held = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            (review,) = await reviewer.open_reviews()
            assert (await reviewer.decide(review["id"], decision="reject")).status_code == 422
            decided = await reviewer.decide(review["id"], decision="reject",
                                            reason="The same dispute: both clients are in arbitration")
            assert decided.status_code == 200, decided.text
            assert decided.json()["state"] == "rejected"
            (row,) = await admin.listed(project_id=FOREIGN, expert_user_id=SUBJECT)
            assert row["id"] == held["id"] and row["state"] == "revoked"
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200
            assert await _opens(env, LETTER, ORG, PILOT) == 200
            history = (await admin.get(f"/{held['id']}/history")).json()
            assert history[-1]["action"] == "revoked" and "Conflict-of-interest" in history[-1]["reason"]
            # Asking again is a new allocation and a new review.
            again = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            assert again["state"] == "held" and len(await reviewer.open_reviews()) == 1

    _run(scenario)


@pytest.mark.parametrize("pilot, foreign, link, held", [
    (CONTRACTOR, EMPLOYER, True, True),
    (CONTRACTOR, None, True, True),       # the other side has not said whom it acts for
    (None, None, True, True),
    (CONTRACTOR, {**CONTRACTOR, "represented_party_name": "ABC Infra JV (second member)"}, True, False),
    (CONTRACTOR, EMPLOYER, False, False),  # opposing parties, different projects
])
def test_a_hold_needs_the_same_real_project_and_parties_that_may_oppose(monkeypatch, pilot, foreign, link, held) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            await _opposed(env, pilot=pilot, foreign=foreign, link=link)
            admin = Manage(env)
            await admin.created(project_id=PILOT)
            row = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            assert row["state"] == ("held" if held else "active")
            assert (await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) == 200) is (not held)

    _run(scenario)


def test_project_id_alone_would_miss_it_and_a_matching_contract_code_does_not(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            await _opposed(env, link=False)
            # Two clients, two project records, two ids; each typed the contract's code its own way.
            await env.db.contract_master.insert_many([
                {"_id": "cm-a", "organization_id": ORG, "project_id": PILOT, "contract_code": "KNPCC-05"},
                {"_id": "cm-b", "organization_id": OTHER_ORG, "project_id": FOREIGN, "contract_code": "knpcc 05"},
            ])
            admin, reviewer = Manage(env), Review(env)
            await admin.created(project_id=PILOT)
            row = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            assert row["state"] == "held"
            (review,) = await reviewer.open_reviews()
            assert review["basis"][0]["match"] == "matching_code"
            # The reviewer finds they are different contracts and says so: the code no longer matches them.
            distinct = await reviewer.link((ORG, PILOT), (OTHER_ORG, FOREIGN), relation="not_the_same_project")
            assert distinct.status_code == 200, distinct.text
            assert (await reviewer.decide(review["id"], **APPROVAL)).status_code == 200
            await env.db.users.insert_one({
                "_id": "user-second", "email": "second@example.com", "username": "second", "disabled": False,
                "account_type": STAFF, "roles": [str(ROLE_IDS["drafter"])], "organization_id": None,
                "organizations": [], "projects": [],
            })
            await admin.created(expert_user_id="user-second", project_id=PILOT)
            other = await admin.created(expert_user_id="user-second", organization_id=OTHER_ORG, project_id=FOREIGN)
            assert other["state"] == "active"
            # A short code is not an identity.
            await env.db.real_project_links.delete_many({})
            await env.db.contract_master.update_many({}, {"$set": {"contract_code": "P-1"}})
            await env.db.expert_allocations.delete_many({"expert_user_id": "user-second"})
            await admin.created(expert_user_id="user-second", project_id=PILOT)
            short = await admin.created(expert_user_id="user-second", organization_id=OTHER_ORG, project_id=FOREIGN)
            assert short["state"] == "active"

    _run(scenario)


def test_an_organisation_wide_allocation_is_checked_for_every_project_it_reaches(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            await _opposed(env)
            admin = Manage(env)
            # Whole of organisation B first, then a project of A that B's FOREIGN record mirrors.
            assert (await admin.created(organization_id=OTHER_ORG, project_id=None))["state"] == "active"
            assert (await admin.created(project_id=PILOT))["state"] == "held"
            # A project of A that mirrors nothing is not held.
            assert (await admin.created(project_id=SIBLING))["state"] == "active"
            # The other way round: the organisation-wide allocation is the later one.
            await env.db.expert_allocations.delete_many({"expert_user_id": SUBJECT})
            await env.db.conflict_reviews.delete_many({})
            assert (await admin.created(project_id=PILOT))["state"] == "active"
            assert (await admin.created(organization_id=OTHER_ORG, project_id=None))["state"] == "held"
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200

    _run(scenario)


def test_a_conflict_found_on_allocations_already_at_work_holds_the_newer_one(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            admin, reviewer = Manage(env), Review(env)
            first = await admin.created(project_id=PILOT)
            second = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            assert (first["state"], second["state"]) == ("active", "active")
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) == 200
            # The link is made afterwards. Neither party is stated, so they may oppose.
            linked = await reviewer.link((ORG, PILOT), (OTHER_ORG, FOREIGN))
            assert linked.json()["allocations_raised_for_review"] == [second["id"]]
            rows = {row["id"]: row for row in await admin.listed(expert_user_id=SUBJECT)}
            assert rows[second["id"]]["state"] == "held" and rows[first["id"]]["state"] == "active"
            assert rows[first["id"]]["conflict_review"] is None
            # The later engagement stops until the review; the earlier one goes on.
            assert await _opens(env, LETTER, ORG, PILOT) == 200
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200
            (review,) = await reviewer.open_reviews()
            assert review["effect"] == "held" and review["trigger"] == "project_records_linked"
            # Stating the parties changes the facts under review; it is not raised twice while it waits.
            await _opposed(env, link=False)
            assert len(await reviewer.open_reviews()) == 1
            # An approval covers the parties it was given for. They were stated while this one
            # waited, so the hold stays and the reviewer is asked again on the facts as they now are.
            assert (await reviewer.decide(review["id"], **APPROVAL)).status_code == 200
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200
            (again,) = await reviewer.open_reviews()
            assert again["trigger"] == "facts_changed_during_review"
            assert sorted(ref["represented_party"] for ref in again["basis"][0]["projects"]) == ["contractor", "employer"]
            assert (await reviewer.decide(again["id"], **APPROVAL)).status_code == 200
            assert await reviewer.open_reviews() == []
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) == 200

    _run(scenario)


def test_setting_a_represented_party_holds_a_working_allocation_and_tells_the_setter_nothing(monkeypatch) -> None:
    async def scenario() -> None:
        async with _engaged(monkeypatch) as env:
            admin, reviewer = Manage(env), Review(env)
            # Both sides the Contractor (two members of a joint venture): no conflict.
            await _opposed(env, foreign={**CONTRACTOR, "represented_party_name": "ABC Infra JV (second member)"})
            await admin.created(project_id=PILOT)
            second = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            assert second["state"] == "active"
            # Organisation B's own admin corrects its record: it acts for the Employer.
            changed = await _set_party(env, "other_orgadmin", OTHER_ORG, FOREIGN, **EMPLOYER,
                                       reason="We act for the Employer on this package")
            assert changed.status_code == 200, changed.text
            assert "conflict" not in changed.text and ORG not in changed.text and PILOT not in changed.text
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200
            assert await _opens(env, LETTER, ORG, PILOT) == 200
            (review,) = await reviewer.open_reviews()
            assert review["allocation_id"] == second["id"] and review["trigger"] == "represented_party_set"

    _run(scenario)


def test_with_the_switch_off_a_later_conflict_is_only_flagged(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services import conflict_of_interest_service

        monkeypatch.setattr(conflict_of_interest_service, "HOLD_ALLOCATIONS_ALREADY_LIVE", False)
        async with _engaged(monkeypatch) as env:
            admin, reviewer = Manage(env), Review(env)
            await admin.created(project_id=PILOT)
            second = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            await reviewer.link((ORG, PILOT), (OTHER_ORG, FOREIGN))
            (row,) = await admin.listed(project_id=FOREIGN, expert_user_id=SUBJECT)
            assert row["id"] == second["id"] and row["state"] == "active"
            assert row["conflict_review"]["state"] == "flagged"
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) == 200
            (review,) = await reviewer.open_reviews()
            assert (await reviewer.decide(review["id"], decision="reject",
                                          reason="Opposing parties in a live dispute")).status_code == 200
            assert await _opens(env, FOREIGN_LETTER, OTHER_ORG, FOREIGN) != 200

    _run(scenario)


def test_revoking_a_held_allocation_closes_its_review_and_nobody_reviews_their_own(monkeypatch) -> None:
    async def scenario() -> None:
        from fastapi import HTTPException

        from rbac_backend.models.engagement import ConflictDecisionRequest
        from rbac_backend.services.conflict_of_interest_service import ConflictOfInterestService

        async with _engaged(monkeypatch) as env:
            await _opposed(env)
            admin, reviewer = Manage(env), Review(env)
            await admin.created(project_id=PILOT)
            held = await admin.created(organization_id=OTHER_ORG, project_id=FOREIGN)
            (review,) = await reviewer.open_reviews()
            subject = type("U", (), {"id": SUBJECT, "roles": ["superadmin"]})()
            with pytest.raises(HTTPException) as refused:
                await ConflictOfInterestService(env.db).decide(review["id"], ConflictDecisionRequest(**APPROVAL), subject)
            assert refused.value.status_code == 403
            assert (await admin.update(held["id"], status="revoked", change_reason="Not needed after all")).status_code == 200
            assert await reviewer.open_reviews() == []
            closed = (await reviewer.call("GET", f"/reviews/{review['id']}", step_up=False)).json()
            assert closed["state"] == "withdrawn"
            assert (await reviewer.decide(review["id"], **APPROVAL)).status_code == 409

    _run(scenario)
