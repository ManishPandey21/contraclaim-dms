"""A Super Admin authorises one contract document's clauses for AI use, on the record.

Clause indexing authorises a clause by itself only when its quality rule passes,
and "mark verified" works one clause at a time. A contract volume carries
thousands of clauses, so a project could have every volume ingested and nothing
the drafting assistant may read. ``POST /contracts/{id}/clauses/authorise`` is
the person's decision for one document.

Real HTTP, real JWT, real Mongo and the real policy chain; no dependency is
overridden. What it pins:

* a Super Admin, with the document's organisation and project selected and a
  reason given, authorises every current clause of that document and nothing
  else: not another document's rows, not a superseded row;
* the decision is recorded on the rows and as an audit event;
* nobody else can: a client administrator holding the clause permission, a
  ContraClaim staff drafter, a caller with no sign-in;
* a document that may not publish is refused, and so are a missing reason, a
  selection of another organisation and a document with no clause rows;
* afterwards the clause check finds a cited clause of that document.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
Every test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, OTHER_ORG = "org-clause-a", "org-clause-b"
PROJECT, OTHER_PROJECT = "proj-clause-a1", "proj-clause-b1"
DOC, SECOND_DOC, HELD_DOC, EMPTY_DOC = (str(ObjectId()) for _ in range(4))
REASON = "GCC and SCC checked against the signed contract"
STAFF_ROLE, CLIENT_ROLE = ObjectId(), ObjectId()


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


def _document(document_id: str, **extra: Any) -> Dict[str, Any]:
    return {"_id": ObjectId(document_id), "organization_id": ORG, "project_id": PROJECT, "uploadType": "contract",
            "subject": "Volume", "processing_status": "metadata_extracted", **extra}


def _clause(document_id: str, number: str, **extra: Any) -> Dict[str, Any]:
    return {"clause_uid": f"{document_id}-{number}", "org_id": ORG, "project_id": PROJECT, "contract_id": "ct-1",
            "document_id": document_id, "clause_no": number, "clause_title": f"Clause {number}",
            "cleaned_text": f"Wording of clause {number} on extension of time for completion.",
            "is_current": True, "is_authorised_for_ai": False, "quality_status": "incomplete_metadata",
            "human_review_required": True, **extra}


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_many([
        {"_id": STAFF_ROLE, "name": "Letter Drafter - System", "scope": "system", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now,
         "permissions": ["dms.document.view", "drafting.request.view", "drafting.draft.edit"]},
        {"_id": CLIENT_ROLE, "name": "Clause Editor", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now,
         "permissions": ["dms.document.view", "dms.contract.clause.read", "dms.contract.clause.create"]},
    ])
    await db.organizations.insert_many([{"_id": ORG, "name": "A"}, {"_id": OTHER_ORG, "name": "B"}])
    await db.projects.insert_many([
        {"_id": PROJECT, "name": "A1", "organization_id": ORG},
        {"_id": OTHER_PROJECT, "name": "B1", "organization_id": OTHER_ORG},
    ])
    await db.subscriptions.insert_many([
        {"_id": f"sub-{org}", "organization_id": org, "project_id": None, "package_id": None, "status": "active",
         "billing_status": "active", "plan_code": "claims_commercial_desk", "updated_at": now}
        for org in (ORG, OTHER_ORG)
    ])
    await db.users.insert_many([
        {"_id": "user-superadmin", "email": "superadmin@example.com", "username": "superadmin", "disabled": False,
         "account_type": "client_user", "roles": ["superadmin"], "organization_id": None, "organizations": [],
         "projects": []},
        {"_id": "user-client", "email": "client@example.com", "username": "client", "disabled": False,
         "account_type": "client_user", "roles": [str(CLIENT_ROLE), "admin"], "organization_id": ORG,
         "organizations": [ORG], "projects": [PROJECT]},
        {"_id": "user-staff", "email": "staff@example.com", "username": "staff", "disabled": False,
         "account_type": "contraclaim_staff", "roles": [str(STAFF_ROLE)], "organization_id": None,
         "organizations": [], "projects": []},
    ])
    await db.expert_allocations.insert_one({
        "_id": "alloc-staff", "expert_user_id": "user-staff", "status": "active", "organization_id": ORG,
        "project_id": PROJECT, "assignment_role": "drafter",
        "permissions_granted": ["dms.document.view", "drafting.request.view", "drafting.draft.edit"],
    })
    await db.documents.insert_many([
        _document(DOC), _document(SECOND_DOC), _document(EMPTY_DOC),
        _document(HELD_DOC, processing_status="human_review_required"),
    ])
    await db.contract_clauses.insert_many(
        [_clause(DOC, f"8.{n}") for n in range(1, 451)]
        + [_clause(DOC, "99.1", is_current=False, is_superseded=True)]
        + [_clause(SECOND_DOC, "20.1"), _clause(HELD_DOC, "30.1")]
    )


def _token(name: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{name}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        self.db, self._client = db, client

    async def authorise(self, name: str, document_id: str = DOC, *, reason: Any = REASON, org: str = ORG,
                        project: str = PROJECT, signed_in: bool = True) -> httpx.Response:
        headers = {"X-Org-Id": org, "X-Proj-Id": project}
        if signed_in:
            headers["Authorization"] = f"Bearer {_token(name)}"
        return await self._client.post(f"/api/contracts/{document_id}/clauses/authorise",
                                       headers=headers, json={"reason": reason})

    async def authorised(self, document_id: str) -> List[str]:
        rows = self.db.contract_clauses.find({"document_id": document_id, "is_authorised_for_ai": True})
        return sorted([row["clause_no"] async for row in rows])


@asynccontextmanager
async def _env(monkeypatch) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.routers import contract_clauses

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"clause_authorise_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    app = FastAPI()
    app.include_router(contract_clauses.router, prefix="/api")
    assert not app.dependency_overrides
    try:
        await _seed(db)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(db, client)
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


def _run(scenario) -> Any:
    return asyncio.run(scenario())


def test_a_super_admin_authorises_every_current_clause_of_that_document_only(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.authorise("superadmin")
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["clauses_total"] == 451
            assert body["clauses_authorised_now"] == 450
            assert body["clauses_authorised"] == 450
            assert body["clauses_not_current"] == 1

            authorised = await env.authorised(DOC)
            assert len(authorised) == 450 and "99.1" not in authorised
            assert await env.authorised(SECOND_DOC) == []
            assert await env.authorised(HELD_DOC) == []

            row = await env.db.contract_clauses.find_one({"document_id": DOC, "clause_no": "8.450"})
            assert row["quality_status"] == "validated" and row["human_review_required"] is False
            assert row["verified_by"] == "user-superadmin" and row["verified_at"] is not None
            assert row["authorisation_basis"] == "document" and row["authorisation_reason"] == REASON

            event = await env.db.audit_events.find_one({"action": "contract_clause.document_authorised_for_ai"})
            assert event is not None, await env.db.list_collection_names()
            assert event["actor_id"] == "user-superadmin" and event["resource_id"] == DOC
            assert event["organization_id"] == ORG and event["project_id"] == PROJECT
            assert event["reason"] == REASON

            # Said twice, it changes nothing the second time.
            again = await env.authorise("superadmin")
            assert again.status_code == 200 and again.json()["clauses_authorised_now"] == 0

    _run(scenario)


def test_the_clause_check_then_finds_a_cited_clause_of_that_document(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.models.letter_drafting import CitedClauseEvaluation, IncomingLetterAnalysis
        from rbac_backend.services.letter_drafting.clause_checker import ClauseCheckingAgent

        async with _env(monkeypatch) as env:
            analysis = IncomingLetterAnalysis(
                subject="Extension of time for completion",
                main_request="Grant an extension of time for completion",
                cited_clause_evaluations=[CitedClauseEvaluation(clause_number="Clause 8.450"),
                                          CitedClauseEvaluation(clause_number="20.1")],
            )
            agent = ClauseCheckingAgent(env.db)
            before = await agent.enrich(analysis, ORG, PROJECT)
            assert [item.exists_in_contract for item in before.cited_clause_evaluations] == [None, None]

            assert (await env.authorise("superadmin")).status_code == 200
            after = {item.clause_number: item
                     for item in (await agent.enrich(analysis, ORG, PROJECT)).cited_clause_evaluations}
            # Row 450 of the volume: past the old 400-row window.
            assert after["Clause 8.450"].exists_in_contract is True
            assert "clause 8.450" in (after["Clause 8.450"].quoted_text or "")
            # The other volume was not authorised, so its clause is not vouched for.
            assert after["20.1"].exists_in_contract is False

    _run(scenario)


@pytest.mark.parametrize("name", ["client", "staff"])
def test_nobody_but_a_super_admin_can_authorise_a_document(monkeypatch, name) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.authorise(name)
            assert response.status_code in (403, 409), (name, response.status_code, response.text)
            assert await env.authorised(DOC) == []
            assert await env.db.audit_events.count_documents(
                {"action": "contract_clause.document_authorised_for_ai"}) == 0

    _run(scenario)


def test_without_a_sign_in_nothing_is_authorised(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.authorise("superadmin", signed_in=False)
            assert response.status_code == 401, response.text
            assert await env.authorised(DOC) == []

    _run(scenario)


@pytest.mark.parametrize("document_id,expected", [(HELD_DOC, 409), (EMPTY_DOC, 409)])
def test_a_held_document_and_a_document_without_clauses_are_refused(monkeypatch, document_id, expected) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.authorise("superadmin", document_id)
            assert response.status_code == expected, response.text
            assert await env.authorised(document_id) == []

    _run(scenario)


@pytest.mark.parametrize("reason", ["", "ok", None])
def test_a_reason_is_required(monkeypatch, reason) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.authorise("superadmin", reason=reason)
            assert response.status_code == 422, response.text
            assert await env.authorised(DOC) == []

    _run(scenario)


def test_a_selection_of_another_organisation_does_not_reach_the_document(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.authorise("superadmin", org=OTHER_ORG, project=OTHER_PROJECT)
            assert response.status_code in (403, 404), response.text
            assert await env.authorised(DOC) == []

    _run(scenario)
