"""Atomic, revision-bound Letter Bench approval and separation of duties.

Real HTTP, real JWT, real PolicyService and real MongoDB (a replica set, so
the approval commit runs in a transaction exactly as in production). Nothing
here overrides a FastAPI dependency. Two things are patched, both below the
authorization layer:

* ``bench_approval_blockers`` in the drafting service is wrapped by a hook
  that runs *after* the real check, so a test can land a concurrent change, or
  hold two requests at a barrier, in the window between validation and commit.
  The real check still runs on every call.
* ``DraftRunService._export_artifacts`` is stubbed in the export tests, because
  rendering DOCX/PDF writes to S3, which the test stack does not have.

What it pins:

* two approvers racing for the same stage: exactly one wins, the other gets a
  409, and the chain records one approval for that stage;
* a change that lands between the checks and the commit (a Bench edit, a plan
  edit) voids the approval instead of being silently approved;
* an approval names the run, board version and draft content it approved; a
  material change after it (plan, grounding, a newer compose) invalidates it at
  the next approval stage and at export and issue;
* the drafter cannot approve as reviewer or final approver, and neither
  ``drafting.admin`` nor Super Admin is an exemption;
* the legacy ``/approve`` endpoint walks the same gate;
* export and issue commit only against the approved revision.
* no other route finalizes a letter: the generic ``PUT /letters/{id}`` cannot
  set Approval or Completed, a notification action cannot approve or complete
  it, and the legacy ``/complete`` re-checks an approval chain that was
  already given.
* ``accept-draft`` (the working-copy path, not an approval) does not repoint
  a letter whose approved version is locked, holds a Bench draft that fails
  the Bench checks, and loses no draft version to a concurrent accept.

Opt-in: set ``LETTER_BENCH_APPROVAL_MONGODB_URI`` to a disposable replica set.
Every test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_APPROVAL_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG = "org-sod-a"
PROJ = "proj-sod-a1"
LETTER = str(ObjectId())
DOC = "doc-sod-incoming"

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
    # The legacy letter routes: PUT /letters (update) and /submit, /approve,
    # /complete (status) authorize these document permissions.
    "dms.document.edit_metadata",
    "dms.status.update",
]
STAFF = "contraclaim_staff"
_ALLOCATED = {"organization_id": ORG, "projects": [PROJ], "account_type": STAFF, "allocation": True}
# ``projectuser`` gives the legacy letter routes (authorize_scope, which reads
# role names) the project scope; the drafting permissions come from the
# allocation either way.
PERSONAS: Dict[str, Dict[str, Any]] = {
    "drafter": {"roles": ["sod_drafting", "projectuser"], **_ALLOCATED},
    "reviewer_a": {"roles": ["sod_drafting", "projectuser"], **_ALLOCATED},
    "reviewer_b": {"roles": ["sod_drafting", "projectuser"], **_ALLOCATED},
    "approver": {"roles": ["sod_drafting", "projectuser"], **_ALLOCATED},
    # Every drafting permission plus drafting.admin: still not an exemption.
    "admin_drafter": {"roles": ["sod_drafting_admin", "projectuser"], **_ALLOCATED},
    "superadmin": {"roles": ["superadmin"], "organization_id": None, "projects": []},
    # A role granting the wildcard permission: no exemption either.
    "wildcard": {"roles": ["sod_wildcard", "projectuser"], **_ALLOCATED},
}


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


async def _seed(db: Any) -> None:
    from rbac_backend.models.letter_bench import PositionBoard
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_many([
        {"_id": "sod_drafting", "name": "SoD drafting", "scope": "project", "is_active": True,
         "is_system": False, "permissions": DRAFTING, "created_at": now, "updated_at": now},
        {"_id": "sod_drafting_admin", "name": "SoD drafting admin", "scope": "project", "is_active": True,
         "is_system": False, "permissions": DRAFTING + ["drafting.admin"], "created_at": now, "updated_at": now},
        {"_id": "sod_wildcard", "name": "SoD wildcard", "scope": "project", "is_active": True,
         "is_system": False, "permissions": ["*"], "created_at": now, "updated_at": now},
    ])
    await db.organizations.insert_one({"_id": ORG, "name": "A"})
    await db.projects.insert_one({"_id": PROJ, "name": "A1", "organization_id": ORG})
    await db.subscriptions.insert_one({
        "_id": f"sub-{ORG}", "organization_id": ORG, "project_id": None, "package_id": None, "status": "active",
        "billing_status": "active", "plan_code": "claims_commercial_desk", "updated_at": now,
    })
    for persona, spec in PERSONAS.items():
        spec = dict(spec)
        allocated = spec.pop("allocation", False)
        await db.users.insert_one({
            "_id": f"user-{persona}", "email": f"{persona}@example.com", "username": persona, "disabled": False,
            "account_type": "client_user", "organizations": [], **spec,
        })
        if allocated:
            permissions = DRAFTING + (["drafting.admin"] if persona == "admin_drafter" else [])
            await db.expert_allocations.insert_one({
                "_id": f"alloc-{persona}", "expert_user_id": f"user-{persona}", "status": "active",
                "organization_id": ORG, "project_id": None, "assignment_role": "drafting_manager",
                "permissions_granted": permissions,
            })
    await db.documents.insert_one({
        "_id": DOC, "organization_id": ORG, "project_id": PROJ, "subject": "Notice of delay",
        "letterNo": "CTR/118", "processing_status": "metadata_extracted",
    })
    stamp = datetime.now(timezone.utc)
    await db.letters.insert_one({
        "_id": ObjectId(LETTER), "title": "Reply to CTR/118", "recipient": "Contractor", "subject": "Re: delay",
        "content": "", "status": "Draft", "created_by": "user-drafter", "assigned_to": "user-drafter",
        "organization_id": ORG, "project_id": PROJ, "created_at": stamp, "updated_at": stamp,
    })
    board = PositionBoard(letter_id=LETTER, organization_id=ORG, project_id=PROJ, incoming_document_id=DOC)
    payload = board.model_dump(by_alias=True, exclude_none=True)
    payload.update({"stage": "composed", "draft_run_id": "bench-1", "board_version": 1})
    await db.letter_position_boards.insert_one(payload)


def _run_doc(run_id: str, *, created_by: str = "user-drafter", board_version: Optional[int] = 1,
             status: str = "completed", text: str = "We do not accept the claim.") -> Dict[str, Any]:
    from rbac_backend.models.letter_drafting import DraftArtifact, DraftRun, ValidationReport

    now = datetime.now(timezone.utc)
    run = DraftRun(
        run_id=run_id, letter_id=LETTER, mode="draft", status=status, role="employer",
        plan="1. Drafting posture: firm.", draft_artifact=DraftArtifact(draft_letter=text),
        validation_report=ValidationReport(blocking=False, findings=[]), sources=[],
        board_version=board_version, inputs={"incoming_document_id": DOC}, created_by=created_by,
        created_at=now, started_at=now, updated_at=now, completed_at=now,
    )
    return run.model_dump(by_alias=True, exclude_none=True)


def _token(persona: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{persona}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def _final_approval_proof(persona: str) -> Dict[str, str]:
    """What the browser holds once the person has re-entered their password to give the last signature."""
    from rbac_backend.services.step_up_service import LETTER_FINAL_APPROVAL_ACTION, StepUpService

    return {
        "X-Step-Up-Token": StepUpService().create_token(
            user_id=f"user-{persona}", action=LETTER_FINAL_APPROVAL_ACTION
        )
    }


def _app() -> FastAPI:
    from rbac_backend.routers import letter_bench, letter_drafting, letters, notifications

    app = FastAPI()
    app.include_router(letter_bench.router, prefix="/api")
    app.include_router(letter_drafting.router, prefix="/api")
    app.include_router(letters.router, prefix="/api")
    app.include_router(notifications.router, prefix="/api")
    assert not app.dependency_overrides
    return app


Hook = Callable[[Any, Any], Awaitable[None]]


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        self.db, self._client = db, client
        #: Runs after the real Bench check, inside approve/export/issue.
        self.after_check: Optional[Hook] = None

    async def call(self, persona: str, method: str, path: str, *, proof: bool = True, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {_token(persona)}"}
        if proof:
            headers.update(_final_approval_proof(persona))
        headers.update(kwargs.pop("headers_extra", {}))
        if PERSONAS[persona]["projects"]:
            headers["X-Proj-Id"] = PERSONAS[persona]["projects"][0]
        else:
            # An account with no project of its own (the Super Admin) has the
            # letter's project selected in the navbar: since CL-4B a letter is
            # changed under its own project and never under "All Projects".
            headers["X-Org-Id"] = ORG
            headers["X-Proj-Id"] = PROJ
        return await self._client.request(method, path, headers=headers, **kwargs)

    async def approve(self, persona: str, stage: str, run_id: str = "bench-1", *, proof: bool = True,
                      **extra: Any) -> httpx.Response:
        return await self.call(persona, "POST", f"/api/letters/{LETTER}/drafting/runs/{run_id}/approve-stage",
                               proof=proof, json={"stage": stage, **extra})

    async def run(self, run_id: str = "bench-1") -> Dict[str, Any]:
        return await self.db.letter_draft_runs.find_one({"run_id": run_id})

    async def stages(self, run_id: str = "bench-1") -> List[str]:
        return [step["stage"] for step in (await self.run(run_id)).get("approvals") or []]


@asynccontextmanager
async def _env(monkeypatch) -> AsyncIterator[Env]:
    from rbac_backend.core import database as database_module
    from rbac_backend.core.config import settings
    from rbac_backend.services.letter_drafting import service as service_module

    users = ",".join(f"user-{p}" for p in PERSONAS)
    for key, value in {"LETTER_BENCH_ROLLOUT_MODE": "canary", "LETTER_BENCH_CANARY_TENANT_IDS": ORG,
                       "LETTER_BENCH_CANARY_PROJECT_IDS": PROJ, "LETTER_BENCH_CANARY_USER_IDS": users}.items():
        monkeypatch.setattr(settings, key, value, raising=False)
    assert not getattr(settings, "APP_REDIS_URL", None) and not getattr(settings, "RUNTIME_STATE_REDIS_URL", None)

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"letter_bench_sod_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    holder: Dict[str, Env] = {}
    real_check = service_module.bench_approval_blockers

    async def checked(db_arg: Any, run: Any) -> List[str]:
        blockers = await real_check(db_arg, run)
        env = holder.get("env")
        if env is not None and env.after_check is not None:
            await env.after_check(db_arg, run)
        return blockers

    monkeypatch.setattr(service_module, "bench_approval_blockers", checked)
    # The notification service is a process-wide singleton bound to the first
    # database it saw; each test gets its own.
    from rbac_backend import dependencies as dependencies_module

    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    try:
        await _seed(db)
        await db.letter_draft_runs.insert_one(_run_doc("bench-1"))
        transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            env = Env(db, client)
            holder["env"] = env
            yield env
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


def _run(scenario) -> Any:
    return asyncio.run(scenario())


def _barrier(parties: int) -> Hook:
    """Hold every caller after its checks until all ``parties`` have checked."""
    arrived = {"n": 0}
    released = asyncio.Event()

    async def wait(_db: Any, _run: Any) -> None:
        arrived["n"] += 1
        if arrived["n"] >= parties:
            released.set()
        await asyncio.wait_for(released.wait(), timeout=10)

    return wait


# --------------------------------------------------------------------------- #
# Concurrency: exactly one approval per stage
# --------------------------------------------------------------------------- #
def test_two_reviewers_racing_for_one_stage_exactly_one_wins(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            env.after_check = _barrier(2)
            first, second = await asyncio.gather(env.approve("reviewer_a", "reviewer"),
                                                 env.approve("reviewer_b", "reviewer"))
            assert sorted([first.status_code, second.status_code]) == [200, 409], (first.text, second.text)
            assert await env.stages() == ["drafter", "reviewer"]
            winner = "user-reviewer_a" if first.status_code == 200 else "user-reviewer_b"
            assert (await env.run())["approvals"][1]["approved_by"] == winner

    _run(scenario)


def test_two_final_approvers_racing_exactly_one_locks_the_letter(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            assert (await env.approve("reviewer_a", "reviewer")).status_code == 200
            env.after_check = _barrier(2)
            first, second = await asyncio.gather(env.approve("approver", "final"),
                                                 env.approve("reviewer_b", "final"))
            assert sorted([first.status_code, second.status_code]) == [200, 409], (first.text, second.text)
            run = await env.run()
            assert [s["stage"] for s in run["approvals"]] == ["drafter", "reviewer", "final"]
            letter = await env.db.letters.find_one({"_id": ObjectId(LETTER)})
            assert letter["approved_by"] == run["approvals"][2]["approved_by"] == run["approved_by"]

    _run(scenario)


# --------------------------------------------------------------------------- #
# A change landing between the checks and the commit voids the approval
# --------------------------------------------------------------------------- #
def test_a_bench_edit_landing_during_approval_is_not_approved(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200

            async def bench_edit(_db: Any, _run: Any) -> None:
                env.after_check = None
                await env.db.letter_position_boards.update_one(
                    {"letter_id": LETTER, "board_version": 1},
                    {"$set": {"stage": "positions", "board_version": 2}},
                )

            env.after_check = bench_edit
            response = await env.approve("reviewer_a", "reviewer")
            assert response.status_code == 409, response.text
            assert await env.stages() == ["drafter"]

    _run(scenario)


def test_a_plan_edit_landing_during_approval_is_not_approved(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            async def plan_edit(_db: Any, _run: Any) -> None:
                env.after_check = None
                await env.db.letter_draft_runs.update_one(
                    {"run_id": "bench-1"}, {"$set": {"plan": "1. Drafting posture: conciliatory."}}
                )

            env.after_check = plan_edit
            response = await env.approve("drafter", "drafter")
            assert response.status_code == 409, response.text
            assert await env.stages() == []

    _run(scenario)


# --------------------------------------------------------------------------- #
# Revision binding: a later material change invalidates earlier approvals
# --------------------------------------------------------------------------- #
def test_an_approval_names_the_revision_it_approved(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            step = (await env.run())["approvals"][0]
            assert step["run_id"] == "bench-1"
            assert step["board_version"] == 1
            assert step["draft_hash"] and step["revision_fingerprint"]
            # A client that names a different revision is refused.
            stale = await env.approve("reviewer_a", "reviewer", expected_draft_hash="0" * 64)
            assert stale.status_code == 409, stale.text
            assert await env.stages() == ["drafter"]

    _run(scenario)


@pytest.mark.parametrize(
    "change",
    [
        {"plan": "1. Drafting posture: conciliatory."},
        {"grounding": [{"text": "The delay was caused by the Employer.", "classification": "verified_fact",
                        "status": "supported", "material": True}]},
        {"draft_artifact.draft_letter": "We accept the claim in full."},
    ],
    ids=["plan", "grounding", "draft-text"],
)
def test_a_material_change_after_approval_invalidates_it(monkeypatch, change) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            await env.db.letter_draft_runs.update_one({"run_id": "bench-1"}, {"$set": change})
            response = await env.approve("reviewer_a", "reviewer")
            assert response.status_code == 409, response.text
            assert await env.stages() == ["drafter"]

    _run(scenario)


def test_a_newer_compose_makes_the_older_run_stale(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            await env.db.letter_draft_runs.insert_one(_run_doc("bench-2", board_version=2))
            await env.db.letter_position_boards.update_one(
                {"letter_id": LETTER}, {"$set": {"draft_run_id": "bench-2", "board_version": 2}}
            )
            response = await env.approve("reviewer_a", "reviewer")
            assert response.status_code == 409 and "newer draft" in response.text, response.text
            assert await env.stages() == ["drafter"]

    _run(scenario)


def test_a_withdrawn_source_holds_every_later_stage(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            await env.db.documents.update_one({"_id": DOC}, {"$set": {"lifecycle_state": "deleted"}})
            response = await env.approve("reviewer_a", "reviewer")
            assert response.status_code == 409 and "no longer available" in response.text, response.text
            assert await env.stages() == ["drafter"]

    _run(scenario)


# --------------------------------------------------------------------------- #
# The last signature is given with the approver's password, re-entered
# --------------------------------------------------------------------------- #
def test_the_final_stage_needs_the_approvers_password_proof_and_the_earlier_stages_do_not(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter", proof=False)).status_code == 200
            assert (await env.approve("reviewer_a", "reviewer", proof=False)).status_code == 200

            refused = await env.approve("approver", "final", proof=False)
            assert refused.status_code == 403 and "Step-up" in refused.text, refused.text
            assert await env.stages() == ["drafter", "reviewer"]

            # Proof given by somebody else is not this approver's proof.
            borrowed = await env.call(
                "approver", "POST", f"/api/letters/{LETTER}/drafting/runs/bench-1/approve-stage",
                proof=False, headers_extra=_final_approval_proof("reviewer_a"), json={"stage": "final"},
            )
            assert borrowed.status_code == 403, borrowed.text
            assert await env.stages() == ["drafter", "reviewer"]

            assert (await env.approve("approver", "final")).status_code == 200
            assert await env.stages() == ["drafter", "reviewer", "final"]

    _run(scenario)


def test_someone_who_may_not_give_the_final_stage_is_refused_for_that_and_not_asked_for_a_password(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            assert (await env.approve("reviewer_a", "reviewer")).status_code == 200
            refused = await env.approve("drafter", "final", proof=False)
            assert refused.status_code == 403 and "Step-up" not in refused.text, refused.text

    _run(scenario)


# --------------------------------------------------------------------------- #
# Separation of duties: no self-approval, no admin or Super Admin exemption
# --------------------------------------------------------------------------- #
def test_the_drafter_cannot_approve_as_reviewer_or_final_approver(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            assert (await env.approve("drafter", "reviewer")).status_code == 403
            assert (await env.approve("reviewer_a", "reviewer")).status_code == 200
            assert (await env.approve("drafter", "final")).status_code == 403
            assert (await env.approve("reviewer_a", "final")).status_code == 403
            assert await env.stages() == ["drafter", "reviewer"]

    _run(scenario)


def test_drafting_admin_is_no_exemption_from_separation_of_duties(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.letter_draft_runs.update_one({"run_id": "bench-1"},
                                                      {"$set": {"created_by": "user-admin_drafter"}})
            # Not the drafter of this run: drafting.admin does not stand in for them.
            assert (await env.approve("drafter", "drafter")).status_code == 403
            assert (await env.approve("admin_drafter", "drafter")).status_code == 200
            assert (await env.approve("admin_drafter", "reviewer")).status_code == 403
            assert (await env.approve("reviewer_a", "reviewer")).status_code == 200
            assert (await env.approve("admin_drafter", "final")).status_code == 403
            assert await env.stages() == ["drafter", "reviewer"]

    _run(scenario)


def test_drafting_admin_cannot_approve_twice_in_one_chain(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.approve("drafter", "drafter")).status_code == 200
            assert (await env.approve("admin_drafter", "reviewer")).status_code == 200
            assert (await env.approve("admin_drafter", "final")).status_code == 403
            assert await env.stages() == ["drafter", "reviewer"]

    _run(scenario)


def test_super_admin_is_no_exemption_from_separation_of_duties(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            # Super Admin may not sign off a draft it did not make.
            assert (await env.approve("superadmin", "drafter")).status_code == 403
            assert (await env.approve("drafter", "drafter")).status_code == 200
            # As an independent reviewer it may approve; it may not then approve again.
            review = await env.approve("superadmin", "reviewer")
            assert review.status_code == 200, review.text
            final = await env.approve("superadmin", "final")
            assert final.status_code == 403, final.text
            assert await env.stages() == ["drafter", "reviewer"]
            assert (await env.run())["status"] != "approved"
            # Nor may Super Admin approve a draft it made itself.
            await env.db.letter_draft_runs.insert_one(_run_doc("own-1", created_by="user-superadmin"))
            await env.db.letter_position_boards.update_one({"letter_id": LETTER}, {"$set": {"draft_run_id": "own-1"}})
            assert (await env.approve("superadmin", "drafter", "own-1")).status_code == 200
            assert (await env.approve("superadmin", "reviewer", "own-1")).status_code == 403
            assert await env.stages("own-1") == ["drafter"]

    _run(scenario)


# --------------------------------------------------------------------------- #
# Authorship follows the letter, not the run
# --------------------------------------------------------------------------- #
async def _write_run(env: Env, run_id: str, author: str, **kwargs: Any) -> Dict[str, Any]:
    """Store a new draft of the letter the way every drafting route does."""
    from rbac_backend.models.letter_drafting import DraftRun
    from rbac_backend.services.letter_drafting.repository import DraftRunRepository

    kwargs.setdefault("board_version", None)
    await DraftRunRepository(env.db).create(DraftRun(**_run_doc(run_id, created_by=f"user-{author}", **kwargs)))
    return await env.run(run_id)


async def _outside_the_bench(env: Env) -> None:
    await env.db.letter_position_boards.delete_many({})
    await env.db.letter_draft_runs.delete_many({})


async def _board_with_content(env: Env) -> None:
    from rbac_backend.models.letter_bench import Assertion, ReplyParagraph

    await env.db.letter_position_boards.update_one({"letter_id": LETTER}, {"$set": {
        "assertions": [Assertion(assertion_id="a1", quoted_text="The Employer caused the delay.", verdict="none",
                                 state="decided").model_dump()],
        "reply_paragraphs": [ReplyParagraph(paragraph_id="p1", assertion_id="a1", text="We disagree.").model_dump()],
    }})


async def _recompose(env: Env, run_id: str, author: str) -> None:
    """The drafter locks the positions and composes the board, as it stands now, into a new run."""
    board = await env.db.letter_position_boards.find_one({"letter_id": LETTER})
    await env.db.letter_position_boards.update_one({"letter_id": LETTER}, {"$set": {
        "stage": "composed", "draft_run_id": run_id, "assertions.$[].state": "locked",
        "reply_paragraphs.$[].stale": False}})
    await _write_run(env, run_id, author, board_version=board["board_version"])


@pytest.mark.parametrize("action", ["make_firmer", "regenerate"])
def test_the_author_of_a_revised_draft_cannot_review_or_approve_the_revision(monkeypatch, action) -> None:
    """The real revise path, then real approvals. Only the language-model call is stubbed."""
    from types import SimpleNamespace

    from rbac_backend.models.letter_drafting import DraftRun, ReviseDraftRequest
    from rbac_backend.services.letter_drafting.repository import DraftRunRepository
    from rbac_backend.services.letter_drafting.service import DraftRunService

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            await env.db.letter_draft_runs.insert_one(
                _run_doc("wizard-1", created_by="user-reviewer_a", board_version=None))
            source = DraftRun(**await env.run("wizard-1"))
            service = DraftRunService(env.db)

            async def get_run(*_a: Any) -> DraftRun:
                return source

            async def create_run(_letter: str, _request: Any, user: Any, **kwargs: Any) -> DraftRun:
                doc = _run_doc("wizard-2", created_by=user.id, board_version=None)
                doc.update(kwargs.get("engine_metadata") or {})
                return await DraftRunRepository(env.db).create(DraftRun(**doc))

            monkeypatch.setattr(service, "get_run", get_run)
            monkeypatch.setattr(service, "create_run", create_run)
            await service.revise_run(
                LETTER, "wizard-1", ReviseDraftRequest(revision_action=action), SimpleNamespace(id="user-drafter"))
            assert (await env.approve("drafter", "drafter", "wizard-2")).status_code == 200
            review = await env.approve("reviewer_a", "reviewer", "wizard-2")
            assert review.status_code == 403, review.text
            assert (await env.approve("reviewer_b", "reviewer", "wizard-2")).status_code == 200
            final = await env.approve("reviewer_a", "final", "wizard-2")
            assert final.status_code == 403, final.text
            assert (await env.approve("approver", "final", "wizard-2")).status_code == 200

    _run(scenario)


def test_authorship_survives_several_revisions_by_several_people(monkeypatch) -> None:
    """Including a plain new draft, which names no run it revises."""

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            for number, author in enumerate(("reviewer_a", "reviewer_b", "drafter"), 1):
                await _write_run(env, f"rev-{number}", author)
            assert (await env.approve("drafter", "drafter", "rev-3")).status_code == 200
            for earlier in ("reviewer_a", "reviewer_b"):
                refused = await env.approve(earlier, "reviewer", "rev-3")
                assert refused.status_code == 403, refused.text
            assert (await env.approve("approver", "reviewer", "rev-3")).status_code == 200

    _run(scenario)


def test_drafts_made_before_authorship_was_recorded_still_name_their_authors(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            for run_id, author in (("old-1", "user-reviewer_a"), ("old-2", "user-drafter")):
                doc = _run_doc(run_id, created_by=author, board_version=None)
                doc.pop("contributors", None)
                await env.db.letter_draft_runs.insert_one(doc)
            assert (await env.approve("drafter", "drafter", "old-2")).status_code == 200
            assert (await env.approve("reviewer_a", "reviewer", "old-2")).status_code == 403
            # A later draft by someone else is not a reason to refuse them this one.
            await _write_run(env, "new-3", "reviewer_b")
            assert (await env.approve("reviewer_b", "reviewer", "old-2")).status_code == 200

    _run(scenario)


@pytest.mark.parametrize(("path", "body"), [
    ("paragraphs/p1", {"text": "The site was handed over on 4 March 2025."}),
    ("paragraphs/p1", {"text": "Handed over on 4 March 2025.", "confirmation_basis": "Site diary"}),
    ("assertions/a1", {"verdict": "partial", "user_direction": "Argue concurrent delay under Clause 8.4."}),
])
def test_a_reviewer_who_changes_facts_or_argument_becomes_an_author(monkeypatch, path, body) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _board_with_content(env)
            edit = await env.call("reviewer_a", "PATCH", f"/api/letters/{LETTER}/bench/{path}",
                                  json={"board_version": 1, **body})
            assert edit.status_code == 200, edit.text
            await _recompose(env, "bench-2", "drafter")
            drafter = await env.approve("drafter", "drafter", "bench-2")
            assert drafter.status_code == 200, drafter.text
            review = await env.approve("reviewer_a", "reviewer", "bench-2")
            assert review.status_code == 403, review.text

    _run(scenario)


def test_confirming_evidence_for_unchanged_text_is_review(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _board_with_content(env)
            confirm = await env.call("reviewer_a", "PATCH", f"/api/letters/{LETTER}/bench/paragraphs/p1", json={
                "board_version": 1, "text": "We disagree.", "confirmation_basis": "Site diary, 4 March"})
            assert confirm.status_code == 200, confirm.text
            await _recompose(env, "bench-2", "drafter")
            assert (await env.approve("drafter", "drafter", "bench-2")).status_code == 200
            review = await env.approve("reviewer_a", "reviewer", "bench-2")
            assert review.status_code == 200, review.text

    _run(scenario)


def test_a_review_comment_is_not_authorship(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            comment = await env.call("reviewer_a", "POST", f"/api/letters/{LETTER}/drafting/runs/bench-1/comments",
                                     json={"body": "Please check the date in the second paragraph."})
            assert comment.status_code == 200, comment.text
            assert (await env.approve("drafter", "drafter")).status_code == 200
            review = await env.approve("reviewer_a", "reviewer")
            assert review.status_code == 200, review.text

    _run(scenario)


def test_changing_the_strategy_text_of_a_letter_is_authorship(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            saved = await env.call("reviewer_a", "PUT", f"/api/letters/{LETTER}",
                                   json={"strategy_plan": "Deny liability under Clause 20.1."})
            assert saved.status_code == 200, saved.text
            # An edit that leaves the text alone is not authorship.
            other = await env.call("reviewer_b", "PUT", f"/api/letters/{LETTER}", json={"recipient": "The Engineer"})
            assert other.status_code == 200, other.text
            await _write_run(env, "wizard-1", "drafter")
            assert (await env.approve("drafter", "drafter", "wizard-1")).status_code == 200
            assert (await env.approve("reviewer_a", "reviewer", "wizard-1")).status_code == 403
            assert (await env.approve("reviewer_b", "reviewer", "wizard-1")).status_code == 200

    _run(scenario)


def test_changing_the_plan_or_locking_new_wording_is_authorship_but_confirming_is_not(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            await _write_run(env, "wizard-1", "drafter", text="We do not accept the claim.")
            runs = f"/api/letters/{LETTER}/drafting/runs/wizard-1"
            for persona, path, body in (
                ("reviewer_b", "confirm-plan", {}),
                ("reviewer_b", "lock-paragraphs", {"locked_paragraphs": ["We do not accept the claim."]}),
                ("reviewer_a", "lock-paragraphs", {"locked_paragraphs": ["The Employer admits the delay in full."]}),
                ("approver", "confirm-plan", {"planning_sheet": {"factual_basis": ["The Employer caused the delay."]}}),
            ):
                response = await env.call(persona, "POST", f"{runs}/{path}", json=body)
                assert response.status_code == 200, (path, response.text)
            assert (await env.approve("drafter", "drafter", "wizard-1")).status_code == 200
            for author in ("reviewer_a", "approver"):
                assert (await env.approve(author, "reviewer", "wizard-1")).status_code == 403
            assert (await env.approve("reviewer_b", "reviewer", "wizard-1")).status_code == 200

    _run(scenario)


@pytest.mark.parametrize("persona", ["superadmin", "wildcard", "admin_drafter"])
def test_no_privilege_lets_an_earlier_author_approve(monkeypatch, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            await _write_run(env, "rev-1", persona)
            await _write_run(env, "rev-2", "drafter")
            assert (await env.approve("drafter", "drafter", "rev-2")).status_code == 200
            assert (await env.approve(persona, "reviewer", "rev-2")).status_code == 403
            assert (await env.approve("reviewer_a", "reviewer", "rev-2")).status_code == 200
            assert (await env.approve(persona, "final", "rev-2")).status_code == 403
            # The legacy routes walk the same gate.
            legacy = f"/api/letters/{LETTER}/drafting/runs/rev-2/approve"
            assert (await env.call(persona, "POST", legacy)).status_code == 403
            assert await env.stages("rev-2") == ["drafter", "reviewer"]
            await env.db.letters.update_one({"_id": ObjectId(LETTER)}, {"$set": {
                "graph_run_id": "rev-2", "content": "We do not accept the claim.", "status": "Approval"}})
            complete = await env.call(persona, "POST", f"/api/letters/{LETTER}/complete")
            assert complete.status_code >= 400, complete.text
            assert await _letter_status(env) == "Approval"

    _run(scenario)


def test_revisions_landing_together_with_an_approval_keep_every_author(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            await _write_run(env, "rev-1", "reviewer_a")
            assert (await env.approve("reviewer_a", "drafter", "rev-1")).status_code == 200
            *_, approval = await asyncio.gather(
                _write_run(env, "rev-2", "drafter"), _write_run(env, "rev-3", "reviewer_b"),
                env.approve("approver", "reviewer", "rev-1"),
            )
            assert approval.status_code == 200, approval.text
            for persona, run_id in (("drafter", "rev-2"), ("reviewer_b", "rev-3")):
                assert (await env.approve(persona, "drafter", run_id)).status_code == 200
                assert (await env.approve("reviewer_a", "reviewer", run_id)).status_code == 403

    _run(scenario)


def test_the_authorship_history_cannot_be_reset_through_the_api(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _outside_the_bench(env)
            await _write_run(env, "rev-1", "reviewer_a")
            await env.call("reviewer_a", "PUT", f"/api/letters/{LETTER}", json={"strategy_plan": "Deny liability."})
            reset = {"contributors": [], "draft_authors": [], "created_by": "user-drafter"}
            await env.call("reviewer_a", "PUT", f"/api/letters/{LETTER}", json={**reset, "recipient": "The Engineer"})
            await env.call("reviewer_a", "POST", f"/api/letters/{LETTER}/drafting/runs/rev-1/lock-paragraphs",
                           json={**reset, "locked_paragraphs": []})
            await env.db.letter_draft_runs.delete_one({"run_id": "rev-1"})  # leaves only the letter's own record
            await _write_run(env, "rev-2", "drafter")
            assert (await env.approve("drafter", "drafter", "rev-2")).status_code == 200
            assert (await env.approve("reviewer_a", "reviewer", "rev-2")).status_code == 403

    _run(scenario)


# --------------------------------------------------------------------------- #
# Alternate paths go through the same gate
# --------------------------------------------------------------------------- #
def test_the_legacy_approve_endpoint_walks_the_same_gate(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            path = f"/api/letters/{LETTER}/drafting/runs/bench-1/approve"
            assert (await env.call("drafter", "POST", path)).status_code == 200
            assert (await env.call("drafter", "POST", path)).status_code == 403
            await env.db.letter_draft_runs.update_one({"run_id": "bench-1"},
                                                      {"$set": {"plan": "1. Drafting posture: soft."}})
            assert (await env.call("reviewer_a", "POST", path)).status_code == 409
            assert await env.stages() == ["drafter"]

    _run(scenario)


# --------------------------------------------------------------------------- #
# Export and issue commit only against the approved revision
# --------------------------------------------------------------------------- #
async def _approve_chain(env: Env) -> None:
    for persona, stage in (("drafter", "drafter"), ("reviewer_a", "reviewer"), ("approver", "final")):
        response = await env.approve(persona, stage)
        assert response.status_code == 200, response.text


def _stub_export(monkeypatch) -> None:
    from rbac_backend.services.letter_drafting.service import DraftRunService

    async def export_artifacts(self: Any, letter_id: str, run: Any, current_user: Any) -> Dict[str, Any]:
        return {"docx_file_object_id": f"docx-{run.run_id}", "pdf_file_object_id": f"pdf-{run.run_id}"}

    monkeypatch.setattr(DraftRunService, "_export_artifacts", export_artifacts)


def test_export_refuses_a_draft_changed_after_approval(monkeypatch) -> None:
    async def scenario() -> None:
        _stub_export(monkeypatch)
        async with _env(monkeypatch) as env:
            await _approve_chain(env)
            await env.db.letter_draft_runs.update_one({"run_id": "bench-1"},
                                                      {"$set": {"plan": "1. Drafting posture: soft."}})
            export = await env.call("approver", "POST", f"/api/letters/{LETTER}/drafting/runs/bench-1/export")
            assert export.status_code == 409, export.text
            assert (await env.run())["status"] == "approved"

    _run(scenario)


def test_an_edit_landing_during_export_is_not_exported(monkeypatch) -> None:
    async def scenario() -> None:
        _stub_export(monkeypatch)
        async with _env(monkeypatch) as env:
            await _approve_chain(env)

            async def plan_edit(_db: Any, _run: Any) -> None:
                env.after_check = None
                await env.db.letter_draft_runs.update_one({"run_id": "bench-1"},
                                                          {"$set": {"plan": "1. Drafting posture: soft."}})

            env.after_check = plan_edit
            export = await env.call("approver", "POST", f"/api/letters/{LETTER}/drafting/runs/bench-1/export")
            assert export.status_code == 409, export.text
            assert (await env.run())["status"] == "approved"

    _run(scenario)


def test_an_approved_draft_exports_and_issues_once(monkeypatch) -> None:
    async def scenario() -> None:
        _stub_export(monkeypatch)
        async with _env(monkeypatch) as env:
            await _approve_chain(env)
            base = f"/api/letters/{LETTER}/drafting/runs/bench-1"
            export = await env.call("approver", "POST", f"{base}/export")
            assert export.status_code == 200 and export.json()["status"] == "exported", export.text

            async def plan_edit(_db: Any, _run: Any) -> None:
                env.after_check = None
                await env.db.letter_draft_runs.update_one({"run_id": "bench-1"},
                                                          {"$set": {"plan": "1. Drafting posture: soft."}})

            env.after_check = plan_edit
            refused = await env.call("approver", "POST", f"{base}/issue", json={})
            assert refused.status_code == 409, refused.text
            assert (await env.run())["status"] == "exported"
            assert await env.db.issued_letters.count_documents({}) == 0

            await env.db.letter_draft_runs.update_one({"run_id": "bench-1"},
                                                      {"$set": {"plan": "1. Drafting posture: firm."}})
            env.after_check = _barrier(2)
            first, second = await asyncio.gather(env.call("approver", "POST", f"{base}/issue", json={}),
                                                 env.call("approver", "POST", f"{base}/issue", json={}))
            assert sorted([first.status_code, second.status_code]) in ([200, 200], [200, 409]), (
                first.text, second.text)
            assert (await env.run())["status"] == "issued"
            assert await env.db.issued_letters.count_documents({}) == 1
            issued_events = await env.db.letter_draft_events.count_documents({"run_id": "bench-1",
                                                                              "event_type": "issued"})
            assert issued_events == 1

    _run(scenario)


# --------------------------------------------------------------------------- #
# accept-draft: the working-copy path holds the same line
# --------------------------------------------------------------------------- #
def _accept(env: Env, persona: str, run_id: str) -> Awaitable[httpx.Response]:
    return env.call(persona, "POST", f"/api/letters/{LETTER}/drafting/runs/{run_id}/accept-draft")


def test_accept_draft_cannot_repoint_a_letter_whose_approved_version_is_locked(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _approve_chain(env)
            before = await env.db.letters.find_one({"_id": ObjectId(LETTER)})
            assert before["approved_version_locked"] is True
            # Take the letter off the Bench and use a non-Bench run, so only the
            # lock can refuse it.
            await env.db.letter_position_boards.delete_many({"letter_id": LETTER})
            await env.db.letter_draft_runs.insert_one(
                _run_doc("other-1", board_version=None, text="We accept the claim in full."))
            response = await _accept(env, "reviewer_a", "other-1")
            assert response.status_code == 409 and "locked approved version" in response.text, response.text
            after = await env.db.letters.find_one({"_id": ObjectId(LETTER)})
            for field in ("graph_run_id", "draft_output", "governed_draft_hash", "current_draft_version",
                          "draft_versions"):
                assert after.get(field) == before.get(field), field

    _run(scenario)


def test_accept_draft_holds_a_bench_draft_whose_source_was_withdrawn(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.documents.update_one({"_id": DOC}, {"$set": {"lifecycle_state": "deleted"}})
            response = await _accept(env, "reviewer_a", "bench-1")
            assert response.status_code == 409 and "no longer available" in response.text, response.text
            letter = await env.db.letters.find_one({"_id": ObjectId(LETTER)})
            assert not letter.get("draft_versions") and not letter.get("graph_run_id")

    _run(scenario)


def test_two_accepts_landing_together_lose_no_draft_version(monkeypatch) -> None:
    from rbac_backend.services.letter_drafting.repository import DraftRunRepository

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            # A letter not on the Bench, so the Bench check passes non-Bench runs.
            await env.db.letter_position_boards.delete_many({"letter_id": LETTER})
            for run_id in ("other-1", "other-2"):
                await env.db.letter_draft_runs.insert_one(
                    _run_doc(run_id, board_version=None, text=f"Draft from {run_id}."))
            # Hold both requests once each has read its run, so both read the
            # letter's versions before either writes.
            hold = _barrier(2)
            real_get = DraftRunRepository.get

            async def held_get(self: Any, letter_id: str, run_id: str) -> Any:
                run = await real_get(self, letter_id, run_id)
                await hold(None, run)
                return run

            monkeypatch.setattr(DraftRunRepository, "get", held_get)
            first, second = await asyncio.gather(_accept(env, "reviewer_a", "other-1"),
                                                 _accept(env, "reviewer_b", "other-2"))
            codes = sorted([first.status_code, second.status_code])
            assert codes in ([200, 200], [200, 409]), (first.text, second.text)
            letter = await env.db.letters.find_one({"_id": ObjectId(LETTER)})
            versions = letter.get("draft_versions") or []
            # Every accept that answered 200 left its version; none was overwritten.
            assert len(versions) == codes.count(200), versions
            assert sorted(v["version"] for v in versions) == list(range(1, len(versions) + 1))
            assert letter["current_draft_version"] == max(v["version"] for v in versions)

    _run(scenario)


# --------------------------------------------------------------------------- #
# No path around the gate: generic update, notification actions, /complete
# --------------------------------------------------------------------------- #
async def _bind_letter_to_run(env: Env, status: str) -> None:
    """The letter as the legacy workflow leaves it: bound to bench-1, content = artifact."""
    run = await env.run()
    await env.db.letters.update_one({"_id": ObjectId(LETTER)}, {"$set": {
        "graph_run_id": "bench-1", "content": run["draft_artifact"]["draft_letter"], "status": status}})


async def _letter_status(env: Env) -> str:
    return (await env.db.letters.find_one({"_id": ObjectId(LETTER)}))["status"]


@pytest.mark.parametrize("persona", ["drafter", "approver", "superadmin"])
@pytest.mark.parametrize("target", ["Approval", "Completed"])
def test_the_generic_update_cannot_approve_or_complete_a_letter(monkeypatch, persona, target) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Review")
            response = await env.call(persona, "PUT", f"/api/letters/{LETTER}", json={"status": target})
            assert response.status_code == 409, response.text
            assert await _letter_status(env) == "Review"
            assert await env.stages() == []

    _run(scenario)


def test_the_generic_update_keeps_its_ordinary_edits(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            back = await env.call("approver", "PUT", f"/api/letters/{LETTER}", json={"status": "Review"})
            assert back.status_code == 200, back.text
            assert await _letter_status(env) == "Review"
            same = await env.call("approver", "PUT", f"/api/letters/{LETTER}",
                                  json={"status": "Review", "subject": "Re: delay (revised)"})
            assert same.status_code == 200, same.text
            to_draft = await env.call("drafter", "PUT", f"/api/letters/{LETTER}", json={"status": "Draft"})
            assert to_draft.status_code == 200, to_draft.text
            forward = await env.call("drafter", "PUT", f"/api/letters/{LETTER}", json={"status": "Review"})
            assert forward.status_code == 409, forward.text
            assert await _letter_status(env) == "Draft"

    _run(scenario)


def test_a_completed_letter_cannot_be_reopened_by_the_generic_update(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Completed")
            response = await env.call("approver", "PUT", f"/api/letters/{LETTER}", json={"status": "Draft"})
            assert response.status_code == 409, response.text
            assert await _letter_status(env) == "Completed"

    _run(scenario)


@pytest.mark.parametrize("action", ["approve", "complete", "mark_done"])
@pytest.mark.parametrize("persona", ["drafter", "approver"])
def test_a_notification_action_cannot_finalize_a_letter(monkeypatch, action, persona) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            # A notification raised for an earlier revision: its action must
            # not approve or complete what the letter holds now.
            inserted = await env.db.notifications.insert_one({
                "type": "approval_assigned", "category": "approvals", "resource_type": "letter",
                "resource_id": LETTER, "organization_id": ORG, "project_id": PROJ,
                "recipients": [f"user-{persona}"], "read_by": [], "archived_by": [], "actions": [],
                "action_state": {}, "created_at": datetime.utcnow(), "title": "Approve the reply",
            })
            response = await env.call(persona, "POST", f"/api/notifications/{inserted.inserted_id}/action",
                                      json={"action": action})
            assert response.status_code == 409, response.text
            assert await _letter_status(env) == "Approval"
            assert await env.stages() == []

    _run(scenario)


def test_complete_rechecks_a_final_approval_already_given(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            await _approve_chain(env)
            await env.db.letter_draft_runs.update_one({"run_id": "bench-1"},
                                                      {"$set": {"plan": "1. Drafting posture: soft."}})
            response = await env.call("approver", "POST", f"/api/letters/{LETTER}/complete")
            assert response.status_code == 409, response.text
            assert await _letter_status(env) == "Approval"

    _run(scenario)


def test_complete_rechecks_the_board_of_a_final_approval(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            await _approve_chain(env)
            await env.db.letter_position_boards.update_one({"letter_id": LETTER}, {"$inc": {"board_version": 1}})
            response = await env.call("approver", "POST", f"/api/letters/{LETTER}/complete")
            assert response.status_code == 409, response.text
            assert await _letter_status(env) == "Approval"

    _run(scenario)


def test_an_independently_approved_letter_completes(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            await _approve_chain(env)
            response = await env.call("approver", "POST", f"/api/letters/{LETTER}/complete")
            assert response.status_code == 200, response.text
            assert await _letter_status(env) == "Completed"
            assert await env.stages() == ["drafter", "reviewer", "final"]

    _run(scenario)


def test_the_drafter_cannot_complete_their_own_letter(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            await _approve_chain(env)
            response = await env.call("drafter", "POST", f"/api/letters/{LETTER}/complete")
            assert response.status_code == 403, response.text
            assert await _letter_status(env) == "Approval"

    _run(scenario)


def test_a_wildcard_permission_cannot_finalize_outside_the_chain(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            put = await env.call("wildcard", "PUT", f"/api/letters/{LETTER}", json={"status": "Completed"})
            assert put.status_code == 409, put.text
            complete = await env.call("wildcard", "POST", f"/api/letters/{LETTER}/complete")
            assert complete.status_code in (403, 409), complete.text
            assert await _letter_status(env) == "Approval"
            assert await env.stages() == []

    _run(scenario)


def test_complete_holds_a_letter_whose_source_was_withdrawn(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            await _approve_chain(env)
            await env.db.documents.update_one({"_id": DOC}, {"$set": {"lifecycle_state": "deleted"}})
            response = await env.call("approver", "POST", f"/api/letters/{LETTER}/complete")
            assert response.status_code == 409, response.text
            assert await _letter_status(env) == "Approval"

    _run(scenario)


def test_complete_racing_the_final_approval_never_completes_an_unapproved_letter(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _bind_letter_to_run(env, "Approval")
            assert (await env.approve("drafter", "drafter")).status_code == 200
            assert (await env.approve("reviewer_a", "reviewer")).status_code == 200
            final, complete = await asyncio.gather(
                env.approve("approver", "final"),
                env.call("reviewer_b", "POST", f"/api/letters/{LETTER}/complete"),
            )
            assert final.status_code in (200, 409), final.text
            run = await env.run()
            stages = [step["stage"] for step in run.get("approvals") or []]
            actors = [step["approved_by"] for step in run.get("approvals") or []]
            if await _letter_status(env) == "Completed":
                # Completed only behind a whole chain from three different people.
                assert stages == ["drafter", "reviewer", "final"], (final.text, complete.text)
                assert len(set(actors)) == 3
            else:
                assert complete.status_code in (403, 409), complete.text

    _run(scenario)
