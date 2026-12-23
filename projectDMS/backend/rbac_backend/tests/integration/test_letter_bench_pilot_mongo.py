"""Letter Bench pilot controls over real HTTP, real JWT, real Mongo and real policy.

Nothing here overrides a dependency. The principal comes from the real
``get_current_user`` reading a signed JWT, every decision runs through the real
PolicyService / PermissionService / ScopeService chain against seeded roles and
subscriptions, and the database arrives through the ``core.database`` globals
as in production.

What it pins:

* the rollout policy fails closed in every combination of mode, organisation,
  project and user allow-list;
* an allow-list never grants anything RBAC does not already grant: a listed
  user without project membership or without drafting permissions is refused;
* Super Admin is not exempt from a user allow-list on Bench routes;
* approval cannot bypass the Bench through a draft made outside it, or after a
  source document is withdrawn, and an untouched authorised draft still passes
  the Bench gate.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
Every test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, Optional

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG_A, ORG_B = "org-lb-a", "org-lb-b"
PROJ_A1, PROJ_A2, PROJ_B1 = "proj-lb-a1", "proj-lb-a2", "proj-lb-b1"
LETTER_A1, LETTER_A2, LETTER_B1 = str(ObjectId()), str(ObjectId()), str(ObjectId())
DOC_A1 = "doc-lb-a1-incoming"

DRAFTING = [
    "dms.document.view",
    "dms.document.upload",
    "drafting.request.view",
    "drafting.request.create",
    "drafting.draft.create",
    "drafting.draft.edit",
    "drafting.draft.submit_for_review",
    "drafting.review.perform",
    "drafting.review.approve",
    "drafting.final.approve",
    "drafting.final.view",
    "drafting.skill.read",
]

STAFF = "contraclaim_staff"
#: Drafting beyond "create a request" is done by ContraClaim experts under an
#: active expert allocation (PolicyService: missing_expert_allocation). The
#: drafting personas are therefore staff, each with the allocation named here.
PERSONAS: Dict[str, Dict[str, Any]] = {
    # Allow-listed, allocated to the pilot project: the only fully admitted persona.
    "pilot_drafter": {"roles": ["pilot_drafting"], "organization_id": ORG_A, "projects": [PROJ_A1, PROJ_A2],
                      "account_type": STAFF, "allocation": (ORG_A, None)},
    # Same role and allocation, not on the user allow-list.
    "colleague": {"roles": ["pilot_drafting"], "organization_id": ORG_A, "projects": [PROJ_A1, PROJ_A2],
                  "account_type": STAFF, "allocation": (ORG_A, None)},
    # On the allow-list, but allocated to another project only.
    "listed_non_member": {"roles": ["pilot_drafting"], "organization_id": ORG_A, "projects": [PROJ_A2],
                          "account_type": STAFF, "allocation": (ORG_A, PROJ_A2)},
    # On the allow-list and a project member, but a client user with no drafting permission.
    "listed_viewer": {"roles": ["projectuser"], "organization_id": ORG_A, "projects": [PROJ_A1]},
    # Allocated to another organisation, on the allow-list by id.
    "foreign": {"roles": ["pilot_drafting"], "organization_id": ORG_B, "projects": [PROJ_B1],
                "account_type": STAFF, "allocation": (ORG_B, None)},
    "superadmin": {"roles": ["superadmin"], "organization_id": None, "projects": []},
    # A staff drafter as production holds one: no organisation of its own, tied
    # to the client by its allocation only. On the allow-list.
    "staff_no_org": {"roles": ["pilot_drafting"], "organization_id": None, "projects": [],
                     "account_type": STAFF, "allocation": (ORG_A, None)},
    # Holds drafting.admin only: must not administer system skills.
    "reporter": {"roles": ["reporter_with_drafting_admin"], "organization_id": ORG_A, "projects": [PROJ_A1]},
}
LISTED = ["user-pilot_drafter", "user-listed_non_member", "user-listed_viewer", "user-foreign", "user-reporter",
          "user-staff_no_org"]


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


def _letter(letter_id: str, org: str, project: str) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "_id": ObjectId(letter_id), "title": "Reply to CTR/118", "recipient": "Contractor", "subject": "Re: delay",
        "content": "", "status": "Draft", "created_by": "user-pilot_drafter", "assigned_to": "user-pilot_drafter",
        "organization_id": org, "project_id": project, "created_at": now, "updated_at": now,
    }


def _board(letter_id: str, org: str, project: str, **extra: Any) -> Dict[str, Any]:
    from rbac_backend.models.letter_bench import PositionBoard

    board = PositionBoard(letter_id=letter_id, organization_id=org, project_id=project,
                          incoming_document_id=DOC_A1 if project == PROJ_A1 else None, **extra)
    return board.model_dump(by_alias=True, exclude_none=True)


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_many([
        {"_id": "pilot_drafting", "name": "Pilot drafting", "scope": "project", "is_active": True,
         "is_system": False, "permissions": DRAFTING, "created_at": now, "updated_at": now},
        {"_id": "reporter_with_drafting_admin", "name": "Reporter (drafting.admin)", "scope": "project",
         "is_active": True, "is_system": False, "permissions": ["dms.document.view", "drafting.admin"],
         "created_at": now, "updated_at": now},
    ])
    await db.organizations.insert_many([{"_id": ORG_A, "name": "A"}, {"_id": ORG_B, "name": "B"}])
    await db.projects.insert_many([
        {"_id": PROJ_A1, "name": "A1", "organization_id": ORG_A},
        {"_id": PROJ_A2, "name": "A2", "organization_id": ORG_A},
        {"_id": PROJ_B1, "name": "B1", "organization_id": ORG_B},
    ])
    await db.subscriptions.insert_many([
        {"_id": f"sub-{org}", "organization_id": org, "project_id": None, "package_id": None, "status": "active",
         "billing_status": "active", "plan_code": "claims_commercial_desk", "updated_at": now}
        for org in (ORG_A, ORG_B)
    ])
    for persona, spec in PERSONAS.items():
        spec = dict(spec)
        allocation = spec.pop("allocation", None)
        await db.users.insert_one({
            "_id": f"user-{persona}", "email": f"{persona}@example.com", "username": persona, "disabled": False,
            "account_type": "client_user", "organizations": [], **spec,
        })
        if allocation:
            await db.expert_allocations.insert_one({
                "_id": f"alloc-{persona}", "expert_user_id": f"user-{persona}", "status": "active",
                "organization_id": allocation[0], "project_id": allocation[1], "assignment_role": "drafting_manager",
                "permissions_granted": DRAFTING,
            })
    await db.documents.insert_one({
        "_id": DOC_A1, "organization_id": ORG_A, "project_id": PROJ_A1, "subject": "Notice of delay",
        "letterNo": "CTR/118", "processing_status": "metadata_extracted",
    })
    await db.letters.insert_many([
        _letter(LETTER_A1, ORG_A, PROJ_A1), _letter(LETTER_A2, ORG_A, PROJ_A2), _letter(LETTER_B1, ORG_B, PROJ_B1),
    ])
    await db.letter_position_boards.insert_many([
        _board(LETTER_A1, ORG_A, PROJ_A1), _board(LETTER_A2, ORG_A, PROJ_A2), _board(LETTER_B1, ORG_B, PROJ_B1),
    ])


def _token(persona: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{persona}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def _app() -> FastAPI:
    from rbac_backend.routers import letter_bench, letter_drafting, skills

    app = FastAPI()
    app.include_router(letter_bench.router, prefix="/api")
    app.include_router(skills.router, prefix="/api")
    app.include_router(letter_drafting.router, prefix="/api")
    assert not app.dependency_overrides
    return app


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        self.db, self._client = db, client

    async def call(self, persona: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {_token(persona)}"}
        if PERSONAS[persona]["projects"]:
            headers["X-Proj-Id"] = PERSONAS[persona]["projects"][0]
        return await self._client.request(method, path, headers=headers, **kwargs)


@asynccontextmanager
async def _env(monkeypatch, **flags: str) -> AsyncIterator[Env]:
    from rbac_backend.core import database as database_module
    from rbac_backend.core.config import settings

    values = {"LETTER_BENCH_ROLLOUT_MODE": "canary", "LETTER_BENCH_CANARY_TENANT_IDS": ORG_A,
              "LETTER_BENCH_CANARY_PROJECT_IDS": PROJ_A1, "LETTER_BENCH_CANARY_USER_IDS": ",".join(LISTED)}
    values.update(flags)
    for key, value in values.items():
        monkeypatch.setattr(settings, key, value, raising=False)
    assert not getattr(settings, "APP_REDIS_URL", None) and not getattr(settings, "RUNTIME_STATE_REDIS_URL", None)

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"letter_bench_pilot_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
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


# --------------------------------------------------------------------------- #
# Rollout policy x RBAC, through a real token
# --------------------------------------------------------------------------- #
def test_only_the_fully_admitted_persona_reaches_the_pilot_letter(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            bench = f"/api/letters/{LETTER_A1}/bench"
            ok = await env.call("pilot_drafter", "GET", bench)
            assert ok.status_code == 200, ok.text
            # Same role and project, not on the user allow-list: the rollout refuses.
            assert (await env.call("colleague", "GET", bench)).status_code == 404
            # On the allow-list, not a project member: RBAC still refuses.
            assert (await env.call("listed_non_member", "GET", bench)).status_code in {403, 404}
            # On the allow-list and a member, without drafting permission: RBAC refuses.
            assert (await env.call("listed_viewer", "GET", bench)).status_code == 403
            # Another organisation, even with its id on the user list.
            assert (await env.call("foreign", "GET", bench)).status_code in {403, 404}
            # Super Admin is not on the user list, so the Bench stays closed to it too.
            assert (await env.call("superadmin", "GET", bench)).status_code == 404

    _run(scenario)


def test_a_letter_outside_the_pilot_project_is_closed_even_to_the_pilot_user(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.call("pilot_drafter", "GET", f"/api/letters/{LETTER_A2}/bench")).status_code == 404
            assert (await env.call("foreign", "GET", f"/api/letters/{LETTER_B1}/bench")).status_code == 404

    _run(scenario)


@pytest.mark.parametrize(
    "flags",
    [
        {"LETTER_BENCH_ROLLOUT_MODE": "off"},
        {"LETTER_BENCH_ROLLOUT_MODE": "banana"},  # unknown mode fails closed
        {"LETTER_BENCH_CANARY_TENANT_IDS": ""},
        {"LETTER_BENCH_CANARY_TENANT_IDS": ORG_B},
        {"LETTER_BENCH_CANARY_PROJECT_IDS": PROJ_A2},
        {"LETTER_BENCH_CANARY_USER_IDS": "user-someone-else"},
    ],
    ids=["off", "unknown-mode", "no-tenants", "other-tenant", "other-project", "other-user"],
)
def test_every_narrowing_closes_the_bench_to_the_pilot_user(monkeypatch, flags) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, **flags) as env:
            response = await env.call("pilot_drafter", "GET", f"/api/letters/{LETTER_A1}/bench")
            assert response.status_code == 404, response.text

    _run(scenario)


def test_availability_and_the_registry_follow_the_pilot(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            available = await env.call("pilot_drafter", "GET", "/api/letters/bench/availability")
            assert available.json()["enabled"] is True
            for persona in ("colleague", "foreign"):
                body = (await env.call(persona, "GET", "/api/letters/bench/availability")).json()
                assert body["enabled"] is False, persona
            # A colleague may not probe the pilot organisation's flag from another org.
            probe = await env.call("foreign", "GET", "/api/letters/bench/availability",
                                   params={"organization_id": ORG_A})
            assert probe.json()["enabled"] is False
            assert (await env.call("colleague", "GET", "/api/skills")).status_code == 404
            assert (await env.call("pilot_drafter", "GET", "/api/skills")).status_code == 200

    _run(scenario)


def test_a_staff_drafter_with_no_organisation_sees_the_bench_where_it_is_allocated(monkeypatch) -> None:
    """Production's staff accounts carry no organisation. Without naming one the
    hint is off; naming the organisation its allocation names turns it on, and
    naming any other leaves it off."""
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            bare = await env.call("staff_no_org", "GET", "/api/letters/bench/availability")
            assert bare.json()["enabled"] is False
            named = await env.call("staff_no_org", "GET", "/api/letters/bench/availability",
                                   params={"organization_id": ORG_A})
            assert named.json()["enabled"] is True
            other = await env.call("staff_no_org", "GET", "/api/letters/bench/availability",
                                   params={"organization_id": ORG_B})
            assert other.json()["enabled"] is False
            # The letter itself is still decided by the letter's own organisation and project.
            assert (await env.call("staff_no_org", "GET", f"/api/letters/{LETTER_A1}/bench")).status_code == 200

    _run(scenario)


def test_drafting_admin_alone_cannot_administer_system_skills(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.call("reporter", "GET", "/api/skills/admin")).status_code == 403
            bind = await env.call("reporter", "PUT", "/api/skills/bindings",
                                  json={"skill_key": "x", "version": "1.0.0", "organization_id": ORG_A})
            assert bind.status_code in {403, 422}
            assert bind.status_code != 200

    _run(scenario)


# --------------------------------------------------------------------------- #
# Approval cannot bypass the Bench
# --------------------------------------------------------------------------- #
def _run_doc(run_id: str, *, board_version: Optional[int], sources: Optional[list] = None,
             status: str = "completed") -> Dict[str, Any]:
    from rbac_backend.models.letter_drafting import DraftArtifact, DraftRun, ValidationReport

    now = datetime.now(timezone.utc)
    run = DraftRun(
        run_id=run_id, letter_id=LETTER_A1, mode="draft", status=status, role="employer",
        plan="1. Drafting posture: firm.", draft_artifact=DraftArtifact(draft_letter="We do not accept the claim."),
        validation_report=ValidationReport(blocking=False, findings=[]), sources=sources or [],
        board_version=board_version, inputs={"incoming_document_id": DOC_A1}, created_at=now, started_at=now,
        updated_at=now, completed_at=now,
    )
    return run.model_dump(by_alias=True, exclude_none=True)


async def _approve(env: Env, run_id: str) -> httpx.Response:
    return await env.call("pilot_drafter", "POST", f"/api/letters/{LETTER_A1}/drafting/runs/{run_id}/approve-stage",
                          json={"stage": "drafter"})


def test_a_draft_made_outside_the_bench_is_not_approvable_on_a_bench_letter(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.letter_draft_runs.insert_one(_run_doc("wizard-1", board_version=None))
            response = await _approve(env, "wizard-1")
            assert response.status_code == 409, response.text
            assert "drafted on the Letter Bench" in response.text
            run = await env.db.letter_draft_runs.find_one({"run_id": "wizard-1"})
            assert not run.get("approvals")

    _run(scenario)


def test_a_withdrawn_source_holds_approval_and_a_sound_draft_passes_the_gate(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.letter_position_boards.update_one(
                {"letter_id": LETTER_A1}, {"$set": {"stage": "composed", "draft_run_id": "bench-1"}}
            )
            await env.db.letter_draft_runs.insert_one(_run_doc("bench-1", board_version=1))
            await env.db.documents.update_one({"_id": DOC_A1}, {"$set": {"duplicate_status": "duplicate"}})
            held = await _approve(env, "bench-1")
            assert held.status_code == 409 and "no longer available" in held.text, held.text
            await env.db.documents.update_one({"_id": DOC_A1}, {"$unset": {"duplicate_status": ""}})
            passed = await _approve(env, "bench-1")
            assert "no longer available" not in passed.text and "Letter Bench" not in passed.text, passed.text

    _run(scenario)


def test_export_and_issue_revalidate_an_approved_bench_draft(monkeypatch) -> None:
    """A source withdrawn after final approval stops export and issue."""

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.letter_position_boards.update_one(
                {"letter_id": LETTER_A1}, {"$set": {"stage": "composed", "draft_run_id": "bench-ok"}}
            )
            await env.db.letter_draft_runs.insert_one(_run_doc("bench-ok", board_version=1, status="approved"))
            await env.db.documents.update_one({"_id": DOC_A1}, {"$set": {"lifecycle_state": "deleted"}})
            export = await env.call("pilot_drafter", "POST",
                                    f"/api/letters/{LETTER_A1}/drafting/runs/bench-ok/export")
            assert export.status_code == 409 and "revalidated before export" in export.text, export.text
            await env.db.letter_draft_runs.update_one(
                {"run_id": "bench-ok"},
                {"$set": {"status": "exported", "exported_docx_file_id": "f1", "exported_pdf_file_id": "f2"}},
            )
            issue = await env.call("pilot_drafter", "POST",
                                   f"/api/letters/{LETTER_A1}/drafting/runs/bench-ok/issue", json={})
            assert issue.status_code == 409 and "revalidated before issue" in issue.text, issue.text
            run = await env.db.letter_draft_runs.find_one({"run_id": "bench-ok"})
            assert run["status"] == "exported" and not run.get("issued_document_id")

    _run(scenario)
