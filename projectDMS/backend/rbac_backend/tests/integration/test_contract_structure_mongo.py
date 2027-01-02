"""A conditions-of-contract file is divided, and its division confirmed, on the record.

One uploaded file binds the General Conditions, the parts of the Special
Conditions and their schedules. Real HTTP, real JWT, real Mongo and the real
policy chain; no dependency is overridden. What it pins:

* a proposal is stored and changes no clause record;
* only a Super Admin confirms it, with a reason; then every clause record of
  that document carries its section and part, cover and contents lines are
  shut out of AI use and lose any authorisation, and nothing of another
  document changes;
* a corrected section map can be confirmed instead of the proposal, and a map
  that places a page twice is refused;
* each Special Conditions item is its own record with its wording and pages,
  unverified until a Super Admin verifies it; an item that does not say what it
  does cannot be verified without a person stating the effect;
* a document whose structure is proposed but not confirmed cannot be
  authorised for AI as a whole; once confirmed, contents lines stay out;
* a project's order of priority is recorded per project, keeps the contract's
  own markers with their gaps, refuses a class placed twice, and is refused
  to anyone but a Super Admin;
* the clause check then reports each part's amendment separately, names an
  unverified reading, states the recorded order of priority and asks for
  review; a re-index keeps the confirmed sections;
* drafting is offered a verified item as its own source, per part, and is
  warned by name about an unverified one; a contents line cannot be marked
  verified.

* a recorded order is confirmed by the Super Admin or an Organisation Admin of
  the organisation and is then in force; once in force it is not edited in
  place: a change is proposed with its contractual reference and
  justification, changes nothing until it is approved under the role rules
  (who approves follows who proposed), and can be rejected or withdrawn; supporting documents must be held for
  the same project; every step is a row of a history that only grows;
* the executed Contract Agreement's verification is its own record: confirming
  the order never marks it verified, it is verified only against a linked
  document or an express confirmation, and the order is in force without it;
* contract question answering and the arbitration context apply the order in
  force and never a proposal awaiting review.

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
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, OTHER_ORG = "org-structure-a", "org-structure-b"
PROJECT, OTHER_PROJECT = "proj-structure-a1", "proj-structure-b1"
UNALLOCATED_PROJECT = "proj-structure-a2"
DOC, OTHER_DOC = str(ObjectId()), str(ObjectId())
REASON = "Checked against the printed volume, page by page"
CLIENT_ROLE = ObjectId()
STAFF_ROLE = ObjectId()
STAFF_PERMISSIONS = ["dms.document.view", "dms.contract.read", "dms.contract.clause.read",
                     "dms.contract.master.view", "dms.contract.master.manage"]

# A small bound volume in the shape of a real one: cover, GCC divider, GCC
# contents, GCC text, a divider and text for each of two parts, a schedule.
PAGES: Dict[int, str] = {
    1: "METRO RAIL CORPORATION\nTENDER DOCUMENTS\nVOLUME 2\nGENERAL CONDITIONS OF CONTRACT\n"
       "SPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 1: for Civil works\nPart 2: for E&M works",
    2: "TENDER DOCUMENTS\nVOLUME 2\nGENERAL CONDITIONS OF CONTRACT",
    3: "CONTENTS\n1 Definitions ........ 1\n1.5 Priority of Documents ........ 1\n8.5 Liquidated Damages ........ 2\n"
       "9.1 Taking Over ........ 2\n17.7 Conciliation ........ 2",
    4: "GENERAL CONDITIONS OF CONTRACT\n1 DEFINITIONS\nPriority of 1.5 The documents forming the Contract are to be taken as "
       "mutually explanatory.\nDocuments",
    5: "returned as specified in the\nSpecial Conditions of Contract.\nLiquidated 8.5 If the Contractor fails to complete, "
       "he shall pay liquidated damages.\nTaking Over 9.1 The Works shall be taken over when completed.\n"
       "Conciliation 17.7 Disputes shall first be referred to conciliation.",
    6: "TENDER DOCUMENTS\nVOLUME 2\nSPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 1: for Civil works (including Tunnel,\n"
       "Underground Stations etc.)",
    7: "Special Conditions of Contract (SCC)\n1. Preamble SCC is to be read in conjunction with GCC.\n"
       "2. Clause 8.5 Liquidated Damages for Delay\nFirst paragraph of Clause 8.5 of GCC is replaced by the following:\n"
       "The Contractor shall pay 0.05 percent per day.\n"
       "3. Clause 9.1 Taking Over Certificate\nFollowing is added in the last of Clause 9.1 of GCC\nA joint survey is required.\n"
       "4. Clause 14.1 Indemnity\nThe Contractor shall indemnify the Employer against all third party claims.",
    8: "Schedule 1\nCONTRACT AGREEMENT\n(refer Sub Clause 1.4 of GCC)",
    9: "TENDER DOCUMENTS\nVOLUME 2\nSPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 2: for E&M works",
    10: "Special Conditions of Contract (SCC)\n1. Sub-Clause 8.5 Liquidated Damages\nGCC clause is replaced with\n"
        "The Contractor shall pay 0.1 percent per week.\n"
        "2. Sub-Clause 17.7 Conciliation Procedure\nGCC clause 17.7 stands deleted.",
}
# (clause number, page it starts on)
CLAUSE_ROWS = [("1", 3), ("1.5", 3), ("8.5", 3), ("1.5", 4), ("8.5", 5), ("9.1", 5), ("17.7", 5),
               ("8.5", 7), ("9.1", 7), ("14.1", 7), ("1.4", 8), ("8.5", 10), ("17.7", 10)]


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


def _document(document_id: str, **extra: Any) -> Dict[str, Any]:
    return {"_id": ObjectId(document_id), "organization_id": ORG, "project_id": PROJECT, "uploadType": "contract",
            "subject": "Volume 2", "processing_status": "metadata_extracted", "contract_id": "ct-1", **extra}


def _clause(document_id: str, number: str, page: int, **extra: Any) -> Dict[str, Any]:
    return {"clause_uid": f"{document_id}-{number}-p{page}", "org_id": ORG, "project_id": PROJECT,
            "contract_id": "ct-1", "document_id": document_id, "clause_no": number,
            "clause_title": f"Clause {number}", "page_start": page, "page_end": page,
            "cleaned_text": f"Wording of clause {number} on liquidated damages for delay in completion.",
            "is_current": True, "is_authorised_for_ai": False, "quality_status": "incomplete_metadata",
            "human_review_required": True, **extra}


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_one(
        {"_id": CLIENT_ROLE, "name": "Clause Editor", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now,
         "permissions": ["dms.document.view", "dms.contract.read", "dms.contract.update",
                         "dms.contract.clause.read", "dms.contract.clause.create",
                         "dms.ai.contract_processing.run", "dms.contract.master.manage"]})
    await db.organizations.insert_many([{"_id": ORG, "name": "A"}, {"_id": OTHER_ORG, "name": "B"}])
    await db.projects.insert_many([
        {"_id": PROJECT, "name": "A1", "organization_id": ORG},
        {"_id": OTHER_PROJECT, "name": "B1", "organization_id": OTHER_ORG},
        {"_id": UNALLOCATED_PROJECT, "name": "A2", "organization_id": ORG},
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
        # The four roles that may propose a change to the order of priority.
        *[{"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
           "account_type": "client_user", "roles": [role], "organization_id": org, "organizations": [org],
           "projects": [project]}
          for name, role, org, project in (
              ("orgadmin", "orgadmin", ORG, PROJECT), ("orgadmin2", "orgadmin", ORG, PROJECT),
              ("projectadmin", "projectadmin", ORG, PROJECT), ("otherorgadmin", "orgadmin", OTHER_ORG, OTHER_PROJECT))],
        *[{"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
           "account_type": "contraclaim_staff", "roles": [str(STAFF_ROLE)], "organization_id": None,
           "organizations": [], "projects": []} for name in ("staff", "staff2", "staffelsewhere", "staffboth")],
    ])
    await db.roles.insert_one(
        {"_id": STAFF_ROLE, "name": "Contract Expert", "scope": "system", "is_active": True, "is_system": False,
         "created_at": now, "updated_at": now, "permissions": STAFF_PERMISSIONS})
    await db.expert_allocations.insert_many([
        {"_id": f"alloc-{name}-{project}", "expert_user_id": f"user-{name}", "status": "active", "organization_id": org,
         "project_id": project, "assignment_role": "reviewer", "permissions_granted": STAFF_PERMISSIONS}
        for name, org, project in (("staff", ORG, PROJECT), ("staff2", ORG, PROJECT),
                                   ("staffelsewhere", OTHER_ORG, OTHER_PROJECT),
                                   # One staff account, two projects in two organisations.
                                   ("staffboth", ORG, PROJECT), ("staffboth", OTHER_ORG, OTHER_PROJECT))])
    await db.documents.insert_many([_document(DOC), _document(OTHER_DOC)])
    await db.contract_ocr_pages.insert_many(
        [{"document_id": DOC, "page_number": number, "cleaned_text": text} for number, text in PAGES.items()]
    )
    await db.contract_clauses.insert_many(
        [_clause(DOC, number, page) for number, page in CLAUSE_ROWS] + [_clause(OTHER_DOC, "8.5", 3)]
    )


def _token(name: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{name}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        self.db, self._client = db, client

    async def call(self, method: str, path: str, name: Optional[str] = "superadmin", *, json: Any = None,
                   org: str = ORG, project: str = PROJECT, params: Any = None) -> httpx.Response:
        headers = {"X-Org-Id": org, "X-Proj-Id": project}
        if name:
            headers["Authorization"] = f"Bearer {_token(name)}"
        return await self._client.request(method, f"/api{path}", headers=headers, json=json, params=params)

    async def sections_of_rows(self, document_id: str = DOC) -> List[tuple]:
        rows = self.db.contract_clauses.find({"document_id": document_id})
        return sorted([(r["clause_no"], r["page_start"], r.get("contract_section"), r.get("special_conditions_part"),
                        bool(r.get("excluded_from_ai"))) async for r in rows], key=lambda r: (r[1], r[0]))


@asynccontextmanager
async def _env(monkeypatch) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.routers import contract_clauses, contract_precedence

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"contract_structure_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    app = FastAPI()
    app.include_router(contract_clauses.router, prefix="/api")
    app.include_router(contract_precedence.router, prefix="/api")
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


EXPECTED_SECTIONS = [
    ("cover", None, 1, 1), ("cover", None, 2, 2), ("contents", None, 3, 3), ("general_conditions", None, 4, 5),
    ("cover", None, 6, 6), ("special_conditions", "1", 7, 7), ("schedule", None, 8, 8), ("cover", None, 9, 9),
    ("special_conditions", "2", 10, 10),
]
PROFILE = {
    "contract_id": "primary",
    "source_reference": "GCC Sub-Clause 1.5, Volume 2, page 4",
    "entries": [
        {"label": "(a)", "name": "Contract Agreement", "document_classes": []},
        {"label": "(b)", "name": "Letter of Acceptance", "document_classes": []},
        {"label": "(g)", "name": "Instructions to Tenderers", "document_classes": []},
        {"label": "(k)", "name": "Special Conditions of Contract", "document_classes": ["special_conditions"]},
        {"label": "(l)", "name": "General Conditions of Contract", "document_classes": ["general_conditions"]},
    ],
    "discrepancy_rule": "The documents are mutually explanatory; the Engineer clarifies an ambiguity.",
    "discipline_rules": [
        {"discipline": "civil", "special_conditions_part": "1", "description": "civil works"},
        {"discipline": "e&m", "special_conditions_part": "2", "description": "E&M works"},
    ],
    "confirmed": True,
    "reason": REASON,
}


def test_a_proposal_is_stored_and_changes_no_clause_record(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            response = await env.call("POST", f"/contracts/{DOC}/structure/propose")
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["status"] == "proposed" and body["page_count"] == 10
            assert [(s["kind"], s["part"], s["page_start"], s["page_end"]) for s in body["sections"]] == EXPECTED_SECTIONS
            assert body["sections"][4]["part_scope"] == "for Civil works (including Tunnel, Underground Stations etc.)"
            assert [(i["special_conditions_part"], i["item_no"], i["base_clause_no"], i["effect"])
                    for i in body["proposed_items"]] == [
                ("1", "1", None, "preamble"), ("1", "2", "8.5", "partially_modifies"),
                ("1", "3", "9.1", "supplements"), ("1", "4", "14.1", "unstated"),
                ("2", "1", "8.5", "substitutes"), ("2", "2", "17.7", "deletes"),
            ]
            assert all(row[2] is None and not row[4] for row in await env.sections_of_rows())
            assert await env.db.contract_clause_modifications.count_documents({}) == 0

            # Proposed, not confirmed: the document cannot be authorised as a whole.
            refused = await env.call("POST", f"/contracts/{DOC}/clauses/authorise", json={"reason": REASON})
            assert refused.status_code == 409 and "not confirmed" in refused.json()["detail"]
            assert await env.db.contract_clauses.count_documents({"is_authorised_for_ai": True}) == 0

    _run(scenario)


def test_only_a_super_admin_confirms_and_the_clause_records_then_carry_their_section(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.contract_clauses.update_one(
                {"document_id": DOC, "clause_no": "1.5", "page_start": 3}, {"$set": {"is_authorised_for_ai": True}})
            assert (await env.call("POST", f"/contracts/{DOC}/structure/propose")).status_code == 200

            for name in ("client", None):
                refused = await env.call("POST", f"/contracts/{DOC}/structure/confirm", name, json={"reason": REASON})
                assert refused.status_code in (401, 403, 409), refused.text
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": "short"})
                    ).status_code == 422
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON},
                                   org=OTHER_ORG, project=OTHER_PROJECT)).status_code in (403, 404)
            assert all(row[2] is None for row in await env.sections_of_rows())

            response = await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["clause_records_by_section"] == {
                "contents": 3, "general_conditions": 4, "special_conditions": 5, "schedule": 1}
            assert body["clause_records_excluded_from_ai"] == 3 and body["authorisations_withdrawn"] == 1
            assert body["special_condition_items"] == 6 and body["special_condition_items_unverified"] == 6
            assert body["item_numbers_not_found"] == {"1": [], "2": []}

            assert await env.sections_of_rows() == [
                ("1", 3, "contents", None, True), ("1.5", 3, "contents", None, True), ("8.5", 3, "contents", None, True),
                ("1.5", 4, "general_conditions", None, False), ("17.7", 5, "general_conditions", None, False),
                ("8.5", 5, "general_conditions", None, False), ("9.1", 5, "general_conditions", None, False),
                ("14.1", 7, "special_conditions", "1", False), ("8.5", 7, "special_conditions", "1", False),
                ("9.1", 7, "special_conditions", "1", False), ("1.4", 8, "schedule", "1", False),
                ("17.7", 10, "special_conditions", "2", False), ("8.5", 10, "special_conditions", "2", False),
            ]
            assert all(row[2] is None for row in await env.sections_of_rows(OTHER_DOC))
            event = await env.db.audit_events.find_one({"action": "contract_structure.confirmed"})
            assert event and event["actor_id"] == "user-superadmin" and event["reason"] == REASON

            # Now the document can be authorised, and contents lines stay out.
            done = await env.call("POST", f"/contracts/{DOC}/clauses/authorise", json={"reason": REASON})
            assert done.status_code == 200, done.text
            assert done.json()["clauses_excluded"] == 3 and done.json()["clauses_authorised"] == 10
            assert await env.db.contract_clauses.count_documents(
                {"document_id": DOC, "excluded_from_ai": True, "is_authorised_for_ai": True}) == 0

            # A second proposal does not silently replace a confirmed structure.
            again = await env.call("POST", f"/contracts/{DOC}/structure/propose")
            assert again.status_code == 409

    _run(scenario)


def test_a_corrected_map_is_confirmed_and_a_page_placed_twice_is_refused(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            twice = [{"kind": "general_conditions", "page_start": 1, "page_end": 6},
                     {"kind": "special_conditions", "part": "1", "page_start": 6, "page_end": 10}]
            refused = await env.call("POST", f"/contracts/{DOC}/structure/confirm",
                                     json={"reason": REASON, "sections": twice})
            assert refused.status_code == 409 and "two sections" in refused.json()["detail"]
            beyond = [{"kind": "general_conditions", "page_start": 1, "page_end": 40}]
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm",
                                   json={"reason": REASON, "sections": beyond})).status_code == 409
            unknown = [{"kind": "annexure", "page_start": 1, "page_end": 2}]
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm",
                                   json={"reason": REASON, "sections": unknown})).status_code == 409
            assert all(row[2] is None for row in await env.sections_of_rows())

            corrected = [{"kind": "contents", "page_start": 1, "page_end": 3},
                         {"kind": "general_conditions", "page_start": 4, "page_end": 5},
                         {"kind": "special_conditions", "part": "1", "part_scope": "civil works",
                          "page_start": 7, "page_end": 8}]
            response = await env.call("POST", f"/contracts/{DOC}/structure/confirm",
                                      json={"reason": REASON, "sections": corrected})
            assert response.status_code == 200, response.text
            rows = {(r[0], r[1]): r for r in await env.sections_of_rows()}
            assert rows[("1.4", 8)][2:4] == ("special_conditions", "1")
            # Pages 9 and 10 are in no section: unclassified, not guessed.
            assert rows[("8.5", 10)][2:4] == ("unclassified", None)
            stored = (await env.call("GET", f"/contracts/{DOC}/structure")).json()
            assert stored["structure"]["status"] == "confirmed" and len(stored["structure"]["sections"]) == 3
            assert {i["special_conditions_part"] for i in stored["special_condition_items"]} == {"1"}

    _run(scenario)


def test_an_item_is_evidence_only_once_a_super_admin_has_verified_its_reading(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
                    ).status_code == 200
            item = await env.db.contract_clause_modifications.find_one(
                {"special_conditions_part": "1", "base_clause_no": "8.5"})
            assert item["verified"] is False and item["page_start"] == 7
            assert "0.05 percent per day" in item["text"]
            assert item["effect_phrase"] == "First paragraph of Clause 8.5 of GCC is replaced by the following:"

            body = {"modification_id": item["modification_id"], "reason": REASON}
            assert (await env.call("POST", "/contract-structure/items/verify", "client", json=body)
                    ).status_code in (403, 409)
            assert (await env.call("POST", "/contract-structure/items/verify", json=body,
                                   org=OTHER_ORG, project=OTHER_PROJECT)).status_code in (403, 404)
            done = await env.call("POST", "/contract-structure/items/verify", json=body)
            assert done.status_code == 200, done.text
            assert done.json()["verified"] is True and done.json()["verified_by"] == "user-superadmin"

            # Item 4 gives wording and no word for what it does to Clause 14.1.
            unstated = await env.db.contract_clause_modifications.find_one({"base_clause_no": "14.1"})
            body = {"modification_id": unstated["modification_id"], "reason": REASON}
            refused = await env.call("POST", "/contract-structure/items/verify", json=body)
            assert refused.status_code == 409 and "does not say" in refused.json()["detail"]
            assert (await env.call("POST", "/contract-structure/items/verify", json={**body, "effect": "rewrites"})
                    ).status_code == 409
            stated = await env.call("POST", "/contract-structure/items/verify", json={**body, "effect": "supplements"})
            assert stated.status_code == 200 and stated.json()["effect_set_by_person"] is True
            assert (await env.call("POST", "/contract-structure/items/verify",
                                   json={"modification_id": "no-such-item", "reason": REASON})).status_code == 404

            # Confirming again keeps a verification whose item is unchanged.
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
                    ).status_code == 200
            kept = await env.db.contract_clause_modifications.find_one({"modification_id": item["modification_id"]})
            assert kept["verified"] is True
            assert await env.db.contract_clause_modifications.count_documents({"verified": True}) == 2

    _run(scenario)


def test_the_order_of_priority_is_recorded_per_project_as_the_contract_states_it(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.call("GET", "/contract-structure/precedence-profile")).json() == {"profile": None}
            assert (await env.call("PUT", "/contract-structure/precedence-profile", "client", json=PROFILE)
                    ).status_code in (403, 409)
            assert (await env.call("PUT", "/contract-structure/precedence-profile", None, json=PROFILE)
                    ).status_code == 401
            placed_twice = {**PROFILE, "entries": [
                {"label": "(k)", "name": "SCC", "document_classes": ["special_conditions"]},
                {"label": "(l)", "name": "GCC", "document_classes": ["special_conditions"]}]}
            refused = await env.call("PUT", "/contract-structure/precedence-profile", json=placed_twice)
            assert refused.status_code == 409 and "placed twice" in refused.json()["detail"]
            two_rules = {**PROFILE, "discipline_rules": [
                {"discipline": "civil", "special_conditions_part": "1"},
                {"discipline": "Civil", "special_conditions_part": "2"}]}
            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=two_rules)).status_code == 409
            assert await env.db.contract_precedence_profiles.count_documents({}) == 0

            saved = await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)
            assert saved.status_code == 200, saved.text
            profile = (await env.call("GET", "/contract-structure/precedence-profile")).json()["profile"]
            assert [e["label"] for e in profile["entries"]] == ["(a)", "(b)", "(g)", "(k)", "(l)"]
            assert profile["confirmed"] is True and profile["confirmed_by"] == "user-superadmin"
            assert profile["revision"] == 1 and profile["project_id"] == PROJECT
            # Another project has none: the order is this project's, not a rule for all.
            assert await env.db.contract_precedence_profiles.count_documents({"project_id": OTHER_PROJECT}) == 0
            event = await env.db.audit_events.find_one({"action": "contract_structure.precedence_profile_saved"})
            assert event and event["after"]["entries"] == ["(a)", "(b)", "(g)", "(k)", "(l)"]

    _run(scenario)


def test_the_clause_check_reports_each_part_separately_and_asks_for_review(monkeypatch) -> None:
    from rbac_backend.models.letter_drafting import CitedClauseEvaluation, IncomingLetterAnalysis
    from rbac_backend.services.letter_drafting.clause_checker import ClauseCheckingAgent

    async def check(env: Env, *numbers: str) -> Dict[str, Any]:
        analysis = IncomingLetterAnalysis(
            subject="Liquidated damages for delay", main_request="Levy of liquidated damages for delay in completion",
            cited_clause_evaluations=[CitedClauseEvaluation(clause_number=n) for n in numbers])
        result = await ClauseCheckingAgent(env.db).enrich(analysis, ORG, PROJECT)
        return {e.clause_number: e for e in result.cited_clause_evaluations}

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            # Proposed only: nothing of the proposal reaches the clause check.
            await env.db.contract_clauses.update_many({"document_id": DOC}, {"$set": {"is_authorised_for_ai": True}})
            before = (await check(env, "GCC 8.5"))["GCC 8.5"]
            assert before.special_conditions == []

            await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
            await env.db.contract_clauses.update_many(
                {"document_id": DOC, "excluded_from_ai": {"$ne": True}}, {"$set": {"is_authorised_for_ai": True}})
            part1 = await env.db.contract_clause_modifications.find_one(
                {"special_conditions_part": "1", "base_clause_no": "8.5"})
            await env.call("POST", "/contract-structure/items/verify",
                           json={"modification_id": part1["modification_id"], "reason": REASON})

            found = await check(env, "GCC 8.5", "17.7", "1.5")
            ld = found["GCC 8.5"]
            assert ld.exists_in_contract is True and ld.legal_or_commercial_review_required is True
            # The quote is the General Conditions wording, not a contents line.
            assert [(e["part"], e["status"], e["base_text_applies"]) for e in ld.special_conditions] == [
                ("1", "partially_modified", True), ("2", "substituted", False)]
            assert ld.special_conditions[0]["items"][0]["verified"] is True
            assert ld.special_conditions[1]["items"][0]["verified"] is False
            assert "item 1 has not been verified" in ld.special_conditions[1]["review_reasons"]
            assert "0.05 percent per day" in ld.special_conditions[0]["items"][0]["wording"]
            assert "0.1 percent per week" in ld.special_conditions[1]["items"][0]["wording"]
            comment = ld.drafter_comment or ""
            assert "SCC Part 1" in comment and "SCC Part 2" in comment and "not verified" in comment
            assert "no order of priority is configured" in comment

            deleted = found["17.7"]
            assert [(e["part"], e["status"]) for e in deleted.special_conditions] == [("2", "deleted")]
            assert found["1.5"].special_conditions == [] and found["1.5"].exists_in_contract is True

            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)).status_code == 200
            ld = (await check(env, "GCC 8.5"))["GCC 8.5"]
            assert ("Order of priority (GCC Sub-Clause 1.5, Volume 2, page 4): (k) Special Conditions of Contract "
                    "rank above (l) General Conditions of Contract.") in (ld.drafter_comment or "")
            assert [e["part_scope"] for e in ld.special_conditions] == ["civil works", "E&M works"]

    _run(scenario)


def test_a_cancelled_or_replaced_clause_takes_its_sub_clauses_with_it(monkeypatch) -> None:
    """Part 2 deletes Clause 17.7 and replaces 8.5; Part 1 changes only part of 8.5."""
    from rbac_backend.models.letter_drafting import CitedClauseEvaluation, IncomingLetterAnalysis
    from rbac_backend.services.letter_drafting.clause_checker import ClauseCheckingAgent
    from rbac_backend.services.letter_drafting.context import DraftContextBuilder

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
            builder = DraftContextBuilder.__new__(DraftContextBuilder)
            builder.db = env.db

            async def drafted(*numbers: str) -> tuple:
                warnings: List[str] = []
                sources = await builder._special_condition_sources(list(numbers), ORG, PROJECT, [DOC], warnings)
                return sources, warnings

            # Unverified: the sub-clause carries the same warning as its clause.
            sources, warnings = await drafted("17.7.1")
            assert sources == [] and len(warnings) == 1
            assert "Clause 17.7.1" in warnings[0] and "has not been verified" in warnings[0]

            async for item in env.db.contract_clause_modifications.find(
                {"base_clause_no": {"$in": ["8.5", "17.7"]}}
            ):
                done = await env.call("POST", "/contract-structure/items/verify",
                                      json={"modification_id": item["modification_id"], "reason": REASON})
                assert done.status_code == 200, done.text

            sources, warnings = await drafted("17.7.1", "8.5.2", "17.70")
            assert warnings == []
            assert [(s.clause_number, s.metadata["special_conditions_part"], s.metadata["effect"]) for s in sources] == [
                ("17.7.1", "2", "deletes"), ("8.5.2", "2", "substitutes")]
            assert (sources[0].label or "").endswith("deletes GCC Clause 17.7, which contains 17.7.1")
            # The item is one source, however many of the selected clauses it reaches.
            sources, _ = await drafted("17.7", "17.7.1")
            assert [s.clause_number for s in sources] == ["17.7"]

            analysis = IncomingLetterAnalysis(
                subject="Conciliation", main_request="Referral to conciliation",
                cited_clause_evaluations=[
                    CitedClauseEvaluation(clause_number=n) for n in ("GCC 17.7.1", "8.5.2", "17.7.1(a)", "17.70")])
            result = await ClauseCheckingAgent(env.db).enrich(analysis, ORG, PROJECT)
            found = {e.clause_number: e for e in result.cited_clause_evaluations}
            for number in ("GCC 17.7.1", "17.7.1(a)"):
                assert [(e["part"], e["status"], e["base_text_applies"]) for e in found[number].special_conditions] == [
                    ("2", "deleted", False)]
                assert "stated for Clause 17.7" in (found[number].drafter_comment or "")
            assert [(e["part"], e["status"]) for e in found["8.5.2"].special_conditions] == [("2", "substituted")]
            assert found["17.70"].special_conditions == []

    _run(scenario)


def test_a_reindex_keeps_the_sections_a_person_confirmed(monkeypatch) -> None:
    from rbac_backend.services.contract_clause.structure_service import reapply_confirmed_structure

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert await reapply_confirmed_structure(env.db, DOC) is None
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            assert await reapply_confirmed_structure(env.db, DOC) is None  # a proposal is not applied
            await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
            # A re-index writes records afresh, without sections.
            await env.db.contract_clauses.update_many(
                {"document_id": DOC}, {"$unset": {"contract_section": "", "special_conditions_part": "",
                                                  "excluded_from_ai": ""}})
            counts = await reapply_confirmed_structure(env.db, DOC)
            assert counts == {"contents": 3, "general_conditions": 4, "special_conditions": 5, "schedule": 1}
            assert await env.db.contract_clauses.count_documents({"document_id": DOC, "excluded_from_ai": True}) == 3

    _run(scenario)


def test_a_reindex_of_a_confirmed_document_keeps_every_record_and_authorises_nothing(monkeypatch) -> None:
    """Production, 21 Dec 2026: a Re-index of a confirmed volume re-read the
    flat text over reviewed records and authorised 289 of them for AI with no
    person behind it. Once the structure is confirmed, a re-index keeps every
    record exactly as it is and only writes the vectors owed for records a
    person authorised, under a point id the vector store accepts."""
    import uuid as _uuid

    from rbac_backend.services.contract_clause.agent import ClauseChunkingAgent
    from rbac_backend.services.contract_clause.embedding_service import ClauseEmbeddingService

    class Embedder:
        async def embed(self, texts):
            return [[0.1, 0.2] for _ in texts]

    class Vectors:
        def __init__(self) -> None:
            self.points: List[str] = []

        async def upsert(self, vectors, chunks, namespace=None, point_id_for=None):
            assert point_id_for is not None
            self.points.extend(point_id_for(str(chunk["chunk_id"])) for chunk in chunks)
            return len(chunks)

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm",
                                   json={"reason": REASON})).status_code == 200
            target = await env.db.contract_clauses.find_one(
                {"document_id": DOC, "contract_section": "general_conditions"})
            await env.db.contract_clauses.update_one(
                {"_id": target["_id"]},
                {"$set": {"is_authorised_for_ai": True, "verified_by": "user-superadmin",
                          "embedding_status": "pending", "qdrant_point_id": None}})
            before = {r["clause_uid"]: r async for r in env.db.contract_clauses.find({"document_id": DOC})}

            vectors = Vectors()
            agent = ClauseChunkingAgent(
                env.db, embedding_service=ClauseEmbeddingService(env.db, Embedder(), vectors))
            summary = await agent.process_document(None, DOC)

            after = {r["clause_uid"]: r async for r in env.db.contract_clauses.find({"document_id": DOC})}
            assert set(after) == set(before)  # no record added, none removed
            for uid, row in after.items():
                for field in ("text", "checksum", "clause_no", "page_start", "is_current", "verified_by"):
                    assert row.get(field) == before[uid].get(field), (uid, field)
            authorised = [r for r in after.values() if r.get("is_authorised_for_ai")]
            assert [r["clause_uid"] for r in authorised] == [target["clause_uid"]]
            assert summary.records_written["embedded"] == 1
            assert len(vectors.points) == 1 and _uuid.UUID(vectors.points[0])
            assert after[target["clause_uid"]]["embedding_status"] == "done"
            assert after[target["clause_uid"]]["qdrant_point_id"] == vectors.points[0]

    _run(scenario)


def test_drafting_gets_verified_items_per_part_and_a_warning_for_the_rest(monkeypatch) -> None:
    from rbac_backend.services.letter_drafting.context import DraftContextBuilder

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
            builder = DraftContextBuilder.__new__(DraftContextBuilder)
            builder.db = env.db

            warnings: List[str] = []
            sources = await builder._special_condition_sources(["8.5", "1.5"], ORG, PROJECT, [DOC], warnings)
            assert sources == []  # nothing verified yet: nothing is evidence
            assert len(warnings) == 2 and all("has not been verified" in w and "Clause 8.5" in w for w in warnings)
            assert {w.split(" item")[0] for w in warnings} == {"SCC Part 1", "SCC Part 2"}

            for part in ("1", "2"):
                item = await env.db.contract_clause_modifications.find_one(
                    {"special_conditions_part": part, "base_clause_no": "8.5"})
                done = await env.call("POST", "/contract-structure/items/verify",
                                      json={"modification_id": item["modification_id"], "reason": REASON})
                assert done.status_code == 200, done.text
            warnings = []
            sources = await builder._special_condition_sources(["8.5"], ORG, PROJECT, [DOC], warnings)
            assert [(s.metadata["special_conditions_part"], s.metadata["effect"], s.page_numbers) for s in sources] == [
                ("1", "partially_modifies", [7]), ("2", "substitutes", [10])]
            assert "0.05 percent per day" in sources[0].text and "0.1 percent per week" in sources[1].text
            assert sources[0].label.startswith("SCC Part 1 (for Civil works")
            # Two parts amend the clause: kept apart, and the drafter is told so.
            assert len(warnings) == 1 and "evaluate each part separately" in warnings[0]

            # A document outside the eligible set contributes nothing.
            assert await builder._special_condition_sources(["8.5"], ORG, PROJECT, [OTHER_DOC], []) == []

            # A contents line is not a provision and cannot be marked verified.
            contents_row = await env.db.contract_clauses.find_one({"document_id": DOC, "page_start": 3})
            refused = await env.call("PATCH", f"/contracts/clauses/{contents_row['clause_uid']}",
                                     json={"mark_verified": True})
            assert refused.status_code == 409 and "not a provision" in refused.json()["detail"]

    _run(scenario)


# --------------------------------------------------------------------------- #
# General Conditions rebuilt from the page layout of the stored PDF
# --------------------------------------------------------------------------- #
def _margin_pdf(path: str) -> None:
    """A ten-page PDF whose pages 4 and 5 are printed like real General
    Conditions: a running header, bold margin titles, bold numbers, wording."""
    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(path, pagesize=(595.22, 842))

    def header() -> None:
        pdf.setFont("Helvetica", 9)
        for i in range(4):
            pdf.drawString(64.9, 812 - 11 * i, "KNPCC-00 Design and Construction of a Tunnel and four stations")

    def line(y: float, wording: str = "", number: str = "", title: str = "", bold_wording: bool = False) -> None:
        if title:
            pdf.setFont("Helvetica-Bold", 10)
            pdf.drawString(62.2, y, title)
        if number:
            pdf.setFont("Helvetica-Bold", 10)
            pdf.drawString(150.7, y, number)
        if wording:
            pdf.setFont("Helvetica-Bold" if bold_wording else "Helvetica", 10)
            pdf.drawString(196.2, y, wording)

    for _ in range(3):
        pdf.setFont("Helvetica", 10)
        pdf.drawString(200, 600, "front matter")
        pdf.showPage()
    header()
    line(750, "DEFINITIONS", number="1", bold_wording=True)
    line(724, "The documents forming the Contract are to be taken as", number="1.5", title="Priority of")
    line(710, "mutually explanatory of one another. If there is an", title="Documents")
    line(696, "ambiguity the Engineer shall issue a clarification.")
    line(670, "The priority of the documents shall be as stated in")
    line(656, "the Contract Agreement and its attachments,")
    pdf.showPage()
    header()
    line(750, "returned as specified in the")
    line(736, "Special Conditions of Contract.")
    line(710, "If the Contractor fails to complete within the Time for", number="8.5", title="Liquidated")
    line(696, "Completion, he shall pay liquidated damages for the delay.", title="Damages")
    line(670, "The Works shall be taken over by the Employer when they", number="9.1", title="Taking Over")
    line(656, "have been completed in accordance with the Contract.")
    line(630, "Disputes shall first be referred to conciliation before", number="17.7", title="Conciliation")
    line(616, "any reference to arbitration is made by either Party.")
    pdf.showPage()
    for _ in range(5):
        pdf.setFont("Helvetica", 10)
        pdf.drawString(200, 600, "later pages")
        pdf.showPage()
    pdf.save()


def test_general_conditions_are_rebuilt_from_the_page_layout_only_on_a_super_admins_word(
    monkeypatch, tmp_path
) -> None:
    pytest.importorskip("reportlab")
    pytest.importorskip("pdfplumber")
    pdf_path = str(tmp_path / "volume-2.pdf")
    _margin_pdf(pdf_path)
    url = f"/contracts/{DOC}/structure/rebuild-general-conditions"

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.documents.update_one(
                {"_id": ObjectId(DOC)}, {"$set": {"filepath_local": pdf_path, "filename": "volume-2.pdf"}})
            # A person verified one General Conditions record: it is theirs.
            await env.db.contract_clauses.update_one(
                {"document_id": DOC, "clause_no": "9.1", "page_start": 5},
                {"$set": {"verified_by": "user-superadmin", "manually_edited": True}})

            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            early = await env.call("POST", url, json={"reason": REASON})
            assert early.status_code == 409 and "Confirm" in early.text  # proposed is not confirmed
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
                    ).status_code == 200
            before = await env.db.contract_clauses.count_documents({"document_id": DOC})

            for name in ("client", None):
                refused = await env.call("POST", url, name, json={"reason": REASON})
                assert refused.status_code in (401, 403, 409), refused.text
            assert (await env.call("POST", url, json={"reason": "short"})).status_code == 422
            assert await env.db.contract_clauses.count_documents({"document_id": DOC}) == before
            assert await env.db.contract_clauses.count_documents({"text_reader": "margin_layout"}) == 0

            response = await env.call("POST", url, json={"reason": REASON})
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["reader"] == "margin_layout" and body["pages"] == [[4, 5]]
            assert body["clauses_read"] == 5
            assert body["records"]["inserted"] == 5 and body["records"]["kept_human_reviewed"] == 0
            # Earlier flat-text records of pages 4-5: three retired, the verified one kept.
            assert body["earlier_records_retired"] == 3 and body["earlier_records_kept_human_reviewed"] == 1
            assert body["unplaced_words_by_page"] == {}

            new = {row["clause_no"]: row async for row in env.db.contract_clauses.find(
                {"document_id": DOC, "text_reader": "margin_layout"})}
            assert sorted(new) == ["1", "1.5", "17.7", "8.5", "9.1"]
            priority = new["1.5"]
            assert priority["clause_title"] == "Priority of Documents"
            assert priority["margin_title"] == "Priority of Documents"
            assert priority["cleaned_text"].startswith("The documents forming the Contract are to be taken as\nmutually")
            assert "Priority of" not in priority["cleaned_text"] and "Documents" not in priority["cleaned_text"]
            # The wording runs over the page; the running header is not in it.
            assert priority["cleaned_text"].endswith("returned as specified in the\nSpecial Conditions of Contract.")
            assert (priority["page_start"], priority["page_end"]) == (4, 5)
            assert "KNPCC-00" not in priority["cleaned_text"]
            assert new["8.5"]["clause_title"] == "Liquidated Damages"
            assert new["1"]["clause_title"] == "DEFINITIONS"
            for row in new.values():
                assert row["contract_section"] == "general_conditions" and row["is_current"] is True
                assert row["is_authorised_for_ai"] is False and row["excluded_from_ai"] is False

            retired = [row async for row in env.db.contract_clauses.find({"retired_by_reader": "margin_layout"})]
            assert sorted((r["clause_no"], r["page_start"]) for r in retired) == [("1.5", 4), ("17.7", 5), ("8.5", 5)]
            assert all(r["is_current"] is False and r["is_authorised_for_ai"] is False for r in retired)
            kept = await env.db.contract_clauses.find_one({"clause_uid": f"{DOC}-9.1-p5"})
            assert kept["is_current"] is True and "retired_by_reader" not in kept
            # Contents, Special Conditions and schedule records, and another document, are untouched.
            assert await env.db.contract_clauses.count_documents(
                {"document_id": DOC, "page_start": {"$nin": [4, 5]}, "is_current": True}) == 9
            assert await env.db.contract_clauses.count_documents(
                {"document_id": OTHER_DOC, "is_current": True, "text_reader": {"$exists": False}}) == 1

            event = await env.db.audit_events.find_one({"action": "contract_structure.general_conditions_rebuilt"})
            assert event and event["actor_id"] == "user-superadmin" and event["reason"] == REASON
            structure = await env.db.contract_document_structures.find_one({"document_id": DOC})
            assert structure["general_conditions_rebuild"]["reader"] == "margin_layout"

            # A later re-index leaves these pages to the rebuild, and the
            # rebuild run again after it changes nothing.
            from rbac_backend.services.contract_clause.agent import ClauseChunkingAgent
            from rbac_backend.services.contract_clause.structure_service import (
                rebuilt_general_conditions_ranges,
                rerun_general_conditions_rebuild,
            )

            assert await rebuilt_general_conditions_ranges(env.db, DOC) == [(4, 5)]
            assert await rebuilt_general_conditions_ranges(env.db, OTHER_DOC) == []
            agent = ClauseChunkingAgent(env.db)
            document = await env.db.documents.find_one({"_id": ObjectId(DOC)})
            rerun = await rerun_general_conditions_rebuild(
                env.db, agent, document, agent.scope_for_document(document, DOC))
            assert rerun and rerun["records"]["unchanged"] == 5 and rerun["earlier_records_retired"] == 0
            other = await env.db.documents.find_one({"_id": ObjectId(OTHER_DOC)})
            assert await rerun_general_conditions_rebuild(
                env.db, agent, other, agent.scope_for_document(other, OTHER_DOC)) is None

            # A person authorises the document; a second rebuild of unchanged
            # pages then changes no wording and leaves the authorisation.
            # A clause whose start the reader could not settle is not
            # authorised with the document; a person verifies it by itself.
            doubtful = await env.db.contract_clauses.find_one(
                {"document_id": DOC, "text_reader": "margin_layout", "clause_no": "17.7"})
            await env.db.contract_clauses.update_one(
                {"clause_uid": doubtful["clause_uid"]}, {"$set": {"start_needs_review": True}})
            done = await env.call("POST", f"/contracts/{DOC}/clauses/authorise", json={"reason": REASON})
            assert done.status_code == 200, done.text
            assert done.json()["clauses_awaiting_start_check"] == 1
            held = await env.db.contract_clauses.find_one({"clause_uid": doubtful["clause_uid"]})
            assert held["is_authorised_for_ai"] is False and held["start_needs_review"] is True
            listed = await env.call("GET", f"/contracts/{DOC}/clauses")
            assert [r["clause_no"] for r in listed.json()["clauses"] if r.get("start_needs_review")] == ["17.7"]
            checked = await env.call(
                "PATCH", f"/contracts/clauses/{doubtful['clause_uid']}", json={"mark_verified": True})
            assert checked.status_code == 200, checked.text
            held = await env.db.contract_clauses.find_one({"clause_uid": doubtful["clause_uid"]})
            assert held["is_authorised_for_ai"] is True and held["start_needs_review"] is False
            assert held["start_reviewed_by"] == "user-superadmin"
            again = await env.call("POST", url, json={"reason": REASON})
            assert again.status_code == 200, again.text
            assert again.json()["records"]["unchanged"] == 5 and again.json()["earlier_records_retired"] == 0
            assert await env.db.contract_clauses.count_documents(
                {"document_id": DOC, "text_reader": "margin_layout", "is_authorised_for_ai": True}) == 5
            assert await env.db.contract_clauses.count_documents(
                {"document_id": DOC, "retired_by_reader": "margin_layout", "is_authorised_for_ai": True}) == 0

    _run(scenario)


def test_the_rebuild_never_writes_over_a_contents_or_special_conditions_record_of_the_same_number(
    monkeypatch, tmp_path
) -> None:
    """Contents lines and Special Conditions items print the same numbers as
    the General Conditions.  With the identity every reader used before, the
    first record of a number in a document shared one identity whatever its
    section, so the rebuild wrote the General Conditions wording over them
    (production, 20 Dec 2026).  Here those records carry that real identity."""
    pytest.importorskip("reportlab")
    pytest.importorskip("pdfplumber")
    from rbac_backend.services.contract_clause.storage_service import ClauseStorageService

    pdf_path = str(tmp_path / "volume-2.pdf")
    _margin_pdf(pdf_path)

    def legacy_uid(number: str) -> str:
        return ClauseStorageService.clause_uid(ORG, PROJECT, "ct-1", DOC, number, 1, 0, 1)

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.db.documents.update_one(
                {"_id": ObjectId(DOC)}, {"$set": {"filepath_local": pdf_path, "filename": "volume-2.pdf"}})
            # Contents line "1.5" (page 3) and Special Conditions "8.5", "9.1"
            # (page 7) hold the identity a General Conditions record of the
            # same number would have had.
            for number, page in (("1.5", 3), ("8.5", 7), ("9.1", 7)):
                await env.db.contract_clauses.update_one(
                    {"document_id": DOC, "clause_no": number, "page_start": page},
                    {"$set": {"clause_uid": legacy_uid(number)}})
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            assert (await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
                    ).status_code == 200
            before = {uid: await env.db.contract_clauses.find_one({"clause_uid": uid})
                      for uid in (legacy_uid("1.5"), legacy_uid("8.5"), legacy_uid("9.1"))}
            assert {row["contract_section"] for row in before.values()} == {"contents", "special_conditions"}

            response = await env.call(
                "POST", f"/contracts/{DOC}/structure/rebuild-general-conditions", json={"reason": REASON})
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["records"]["inserted"] == 5 and body["records"]["refused_other_section"] == 0

            for uid, earlier in before.items():
                after = await env.db.contract_clauses.find_one({"clause_uid": uid})
                for field in ("cleaned_text", "page_start", "page_end", "contract_section", "is_current",
                              "clause_title", "checksum"):
                    assert after.get(field) == earlier.get(field), (uid, field)
                assert "text_reader" not in after and "retired_by_reader" not in after

            new = [row async for row in env.db.contract_clauses.find(
                {"document_id": DOC, "text_reader": "margin_layout"})]
            assert len(new) == 5
            assert not {row["clause_uid"] for row in new} & set(before)
            assert all(row["contract_section"] == "general_conditions" for row in new)
            assert ClauseStorageService.clause_uid(
                ORG, PROJECT, "ct-1", DOC, "8.5", 1, 0, 1, namespace="general_conditions"
            ) in {row["clause_uid"] for row in new}

            # A record of another section that somehow holds the rebuild's own
            # identity is still never written over.
            gcc_85 = ClauseStorageService.clause_uid(
                ORG, PROJECT, "ct-1", DOC, "8.5", 1, 0, 1, namespace="general_conditions")
            await env.db.contract_clauses.update_one(
                {"clause_uid": gcc_85}, {"$set": {"contract_section": "special_conditions",
                                                  "cleaned_text": "Special wording"}})
            again = await env.call(
                "POST", f"/contracts/{DOC}/structure/rebuild-general-conditions", json={"reason": REASON})
            assert again.status_code == 200, again.text
            assert again.json()["records"]["refused_other_section"] == 1
            held = await env.db.contract_clauses.find_one({"clause_uid": gcc_85})
            assert held["cleaned_text"] == "Special wording" and held["contract_section"] == "special_conditions"
            assert held.get("is_current") is True and "retired_by_reader" not in held

    _run(scenario)


def test_a_file_without_a_text_layer_or_without_margin_titles_is_left_as_it_is(monkeypatch, tmp_path) -> None:
    pytest.importorskip("reportlab")
    from reportlab.pdfgen import canvas

    plain = str(tmp_path / "plain.pdf")
    pdf = canvas.Canvas(plain, pagesize=(595.22, 842))
    for _ in range(10):
        pdf.setFont("Helvetica", 10)
        for i in range(6):
            pdf.drawString(72, 760 - 14 * i, "8.5 An ordinary paragraph page without any margin column.")
        pdf.showPage()
    pdf.save()
    url = f"/contracts/{DOC}/structure/rebuild-general-conditions"

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.call("POST", f"/contracts/{DOC}/structure/propose")
            await env.call("POST", f"/contracts/{DOC}/structure/confirm", json={"reason": REASON})
            snapshot = [row async for row in env.db.contract_clauses.find({"document_id": DOC}).sort("clause_uid", 1)]

            missing = await env.call("POST", url, json={"reason": REASON})
            assert missing.status_code == 409 and "not available" in missing.text

            await env.db.documents.update_one(
                {"_id": ObjectId(DOC)}, {"$set": {"filepath_local": plain, "filename": "plain.pdf"}})
            refused = await env.call("POST", url, json={"reason": REASON})
            assert refused.status_code == 409, refused.text

            after = [row async for row in env.db.contract_clauses.find({"document_id": DOC}).sort("clause_uid", 1)]
            assert after == snapshot
            assert await env.db.audit_events.count_documents(
                {"action": "contract_structure.general_conditions_rebuilt"}) == 0

    _run(scenario)


# ---------------------------------------------------------------------- #
# Governance of the order of priority: confirm, change under review, history
# ---------------------------------------------------------------------- #
BASE = "/contract-structure/precedence"
PROVISIONAL = {**PROFILE, "confirmed": False}
SWAPPED = {
    "contract_id": "primary",
    "source_reference": "Contract Agreement dated 1 March, Article 3",
    "entries": [
        {"label": "(a)", "name": "Contract Agreement", "document_classes": []},
        {"label": "(b)", "name": "Letter of Acceptance", "document_classes": []},
        {"label": "(c)", "name": "Addendum No. 1", "document_classes": []},
        {"label": "(k)", "name": "Special Conditions of Contract", "document_classes": ["special_conditions"]},
        {"label": "(l)", "name": "General Conditions of Contract", "document_classes": ["general_conditions"]},
    ],
    "discrepancy_rule": PROFILE["discrepancy_rule"],
    "discipline_rules": PROFILE["discipline_rules"],
    "contractual_reference": "Contract Agreement, Article 3; Addendum No. 1, paragraph 2",
    "justification": "The executed agreement places Addendum No. 1 above the Special Conditions.",
    "supporting_document_ids": [DOC],
}


async def _standing(env: "Env") -> Any:
    from rbac_backend.services.contract_clause.precedence_governance import read_approved_precedence

    return await read_approved_precedence(env.db, ORG, PROJECT)


async def _events(env: "Env") -> List[str]:
    rows = env.db.contract_precedence_history.find({"project_id": PROJECT}).sort("sequence", 1)
    return [row["event"] async for row in rows]


def test_a_recorded_order_is_in_force_only_once_a_super_admin_confirms_it(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            empty = (await env.call("GET", BASE)).json()
            assert empty["profile"] is None and empty["in_force"] is False and empty["history"] == []
            assert empty["agreement"]["status"] == "not_uploaded" and empty["agreement"]["verified"] is False
            assert (await env.call("POST", f"{BASE}/confirm", json={"expected_revision": 1, "reason": REASON})
                    ).status_code == 404

            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROVISIONAL)).status_code == 200
            standing = await _standing(env)
            assert standing.status == "unconfirmed" and not standing.approved

            # Not a reviewer, no reason, a stale reading, no project selected.
            refused = await env.call("POST", f"{BASE}/confirm", "client", json={"expected_revision": 1, "reason": REASON})
            assert refused.status_code == 403, refused.text
            assert (await env.call("POST", f"{BASE}/confirm", None, json={"expected_revision": 1, "reason": REASON})
                    ).status_code == 401
            assert (await env.call("POST", f"{BASE}/confirm", json={"expected_revision": 1, "reason": "ok"})
                    ).status_code == 422
            assert (await env.call("POST", f"{BASE}/confirm", json={"expected_revision": 7, "reason": REASON})
                    ).status_code == 409
            assert (await _standing(env)).status == "unconfirmed"

            done = await env.call("POST", f"{BASE}/confirm", json={"expected_revision": 1, "reason": REASON})
            assert done.status_code == 200, done.text
            assert done.json()["confirmed"] is True and done.json()["confirmed_by"] == "user-superadmin"
            assert done.json()["revision"] == 1
            standing = await _standing(env)
            assert standing.approved and standing.agreement_verified is False and not standing.pending_change

            # Confirming the order says nothing about the executed agreement.
            view = (await env.call("GET", BASE, "projectadmin")).json()
            assert view["in_force"] is True and view["agreement"]["verified"] is False
            assert view["can_review"] is False and view["can_propose"] is True
            assert view["your_role"] == "Project Admin"
            # Holding the permission is not holding one of the four roles.
            ordinary = (await env.call("GET", BASE, "client")).json()
            assert ordinary["can_manage"] is True and ordinary["can_propose"] is False
            assert [row["event"] for row in view["history"]] == ["order_confirmed", "order_recorded"]
            assert view["history"][0]["order"]["entries"][0]["label"] == "(a)"
            assert view["history"][0]["reason"] == REASON and view["history"][0]["actor_id"] == "user-superadmin"

            # In force: no longer edited in place, even by a Super Admin.
            edited = await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)
            assert edited.status_code == 409 and "Propose a change" in edited.json()["detail"]

            # Confirming again is recorded and changes nothing.
            again = await env.call("POST", f"{BASE}/confirm", json={"expected_revision": 1, "reason": REASON})
            assert again.status_code == 200 and again.json()["revision"] == 1
            assert await _events(env) == ["order_recorded", "order_confirmed", "order_reconfirmed"]
            event = await env.db.audit_events.find_one({"action": "contract_precedence.confirmed"})
            assert event and event["actor_id"] == "user-superadmin" and event["project_id"] == PROJECT

            # "All Projects" in the navbar owns no order of priority.
            unscoped = await env.call("POST", f"{BASE}/confirm", json={"expected_revision": 1, "reason": REASON},
                                      project="")
            assert unscoped.status_code == 400, unscoped.text

    _run(scenario)


def test_a_change_to_the_order_in_force_takes_effect_only_when_a_reviewer_approves_it(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)).status_code == 200

            # A proposal needs its contractual reference and its justification.
            for missing in ("contractual_reference", "justification"):
                body = {k: v for k, v in SWAPPED.items() if k != missing}
                assert (await env.call("POST", f"{BASE}/changes", "projectadmin", json=body)).status_code == 422
            same = {**SWAPPED, **{k: PROFILE[k] for k in ("source_reference", "entries")}}
            refused = await env.call("POST", f"{BASE}/changes", "projectadmin", json=same)
            assert refused.status_code == 422 and "same as the order" in refused.json()["detail"]
            # A supporting document must be held for this project.
            foreign = str(ObjectId())
            await env.db.documents.insert_one({**_document(foreign), "organization_id": OTHER_ORG,
                                               "project_id": OTHER_PROJECT})
            for bad in (foreign, str(ObjectId())):
                refused = await env.call("POST", f"{BASE}/changes", "projectadmin",
                                         json={**SWAPPED, "supporting_document_ids": [bad]})
                assert refused.status_code == 404, refused.text
            assert await env.db.contract_precedence_changes.count_documents({}) == 0

            proposed = await env.call("POST", f"{BASE}/changes", "projectadmin", json=SWAPPED)
            assert proposed.status_code == 201, proposed.text
            change = proposed.json()
            assert change["status"] == "pending_review" and change["base_revision"] == 1
            assert change["proposed_by"] == "user-projectadmin"
            assert change["supporting_documents"][0]["document_id"] == DOC

            # Nothing has taken effect: the order in force is the approved one.
            standing = await _standing(env)
            assert standing.approved and standing.pending_change
            assert [e["label"] for e in standing.record["entries"]] == ["(a)", "(b)", "(g)", "(k)", "(l)"]
            view = (await env.call("GET", BASE)).json()
            assert view["pending_change"]["change_id"] == change["change_id"] and view["profile"]["revision"] == 1

            # One proposal at a time; the proposer does not approve their own.
            assert (await env.call("POST", f"{BASE}/changes", "projectadmin", json=SWAPPED)).status_code == 422
            decide = f"{BASE}/changes/{change['change_id']}/decision"
            refused = await env.call("POST", decide, "projectadmin", json={"approve": True, "reason": REASON})
            assert refused.status_code == 403, refused.text
            assert (await env.call("POST", decide, json={"approve": True, "reason": "ok"})).status_code == 422
            assert (await env.call("POST", decide, json={"approve": True, "reason": REASON},
                                   org=OTHER_ORG, project=OTHER_PROJECT)).status_code == 404
            assert (await _standing(env)).record["revision"] == 1

            approved = await env.call("POST", decide, json={"approve": True, "reason": REASON})
            assert approved.status_code == 200, approved.text
            profile = approved.json()["profile"]
            assert profile["revision"] == 2 and profile["confirmed"] is True
            assert [e["label"] for e in profile["entries"]] == ["(a)", "(b)", "(c)", "(k)", "(l)"]
            assert profile["approved_change_id"] == change["change_id"]
            assert profile["contractual_reference"] == SWAPPED["contractual_reference"]
            assert [d["document_id"] for d in profile["supporting_documents"]] == [DOC]
            standing = await _standing(env)
            assert standing.approved and not standing.pending_change and standing.record["revision"] == 2

            # Decided once; the history keeps the order that was replaced.
            assert (await env.call("POST", decide, json={"approve": False, "reason": REASON})).status_code == 422
            assert await _events(env) == ["order_confirmed", "change_proposed", "change_approved"]
            last = await env.db.contract_precedence_history.find_one({"event": "change_approved"})
            assert [e["label"] for e in last["details"]["previous_order"]["entries"]] == ["(a)", "(b)", "(g)", "(k)", "(l)"]
            assert last["details"]["proposed_by"] == "user-projectadmin" and last["actor_id"] == "user-superadmin"
            assert last["order"]["revision"] == 2
            for action in ("contract_precedence.change_proposed", "contract_precedence.change_approved"):
                assert await env.db.audit_events.find_one({"action": action, "project_id": PROJECT})
            assert await env.db.contract_precedence_profiles.count_documents({"project_id": OTHER_PROJECT}) == 0

    _run(scenario)


def test_a_proposed_change_can_be_rejected_or_withdrawn_and_a_stale_one_is_not_applied(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)).status_code == 200
            body = {**SWAPPED, "supporting_document_ids": []}

            first = (await env.call("POST", f"{BASE}/changes", "projectadmin", json=body)).json()
            rejected = await env.call("POST", f"{BASE}/changes/{first['change_id']}/decision",
                                      json={"approve": False, "reason": REASON})
            assert rejected.status_code == 200 and rejected.json()["change"]["status"] == "rejected"
            assert rejected.json()["profile"]["revision"] == 1

            second = (await env.call("POST", f"{BASE}/changes", json=body)).json()
            refused = await env.call("POST", f"{BASE}/changes/{second['change_id']}/withdraw", "orgadmin",
                                     json={"reason": REASON})
            assert refused.status_code == 403, refused.text  # someone else's proposal
            third_before = await env.call("POST", f"{BASE}/changes/{second['change_id']}/withdraw",
                                          json={"reason": REASON})
            assert third_before.status_code == 200 and third_before.json()["status"] == "withdrawn"

            # Written against revision 1; the order moves on before the decision.
            third = (await env.call("POST", f"{BASE}/changes", "projectadmin", json=body)).json()
            await env.db.contract_precedence_profiles.update_one({"project_id": PROJECT}, {"$set": {"revision": 5}})
            stale = await env.call("POST", f"{BASE}/changes/{third['change_id']}/decision",
                                   json={"approve": True, "reason": REASON})
            assert stale.status_code == 409 and "propose the change again" in stale.json()["detail"]
            standing = await _standing(env)
            assert [e["label"] for e in standing.record["entries"]] == ["(a)", "(b)", "(g)", "(k)", "(l)"]
            own = await env.call("POST", f"{BASE}/changes/{third['change_id']}/withdraw", "projectadmin",
                                 json={"reason": REASON})
            assert own.status_code == 200
            assert await _events(env) == ["order_confirmed", "change_proposed", "change_rejected", "change_proposed",
                                          "change_withdrawn", "change_proposed", "change_withdrawn"]

    _run(scenario)


def test_supporting_documents_are_linked_from_the_same_project_and_the_history_keeps_them(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            link = {"document_ids": [DOC], "note": "Volume 2 states the order at Sub-Clause 1.5"}
            assert (await env.call("POST", f"{BASE}/documents", "client", json=link)).status_code == 404
            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)).status_code == 200
            foreign = str(ObjectId())
            await env.db.documents.insert_one({**_document(foreign), "organization_id": OTHER_ORG,
                                               "project_id": OTHER_PROJECT})
            assert (await env.call("POST", f"{BASE}/documents", "client",
                                   json={**link, "document_ids": [foreign]})).status_code == 404

            linked = await env.call("POST", f"{BASE}/documents", "client", json=link)
            assert linked.status_code == 200, linked.text
            document = linked.json()["supporting_documents"][0]
            assert document["document_id"] == DOC and document["name"] == "Volume 2"
            assert document["linked_by"] == "user-client" and document["note"] == link["note"]
            assert linked.json()["revision"] == 1  # the order itself is untouched
            assert (await env.call("POST", f"{BASE}/documents", "client", json=link)).status_code == 422

            unlink = {"document_id": DOC, "reason": "Linked to the wrong volume by mistake"}
            assert (await env.call("POST", f"{BASE}/documents/unlink", "client", json=unlink)).status_code == 403
            removed = await env.call("POST", f"{BASE}/documents/unlink", json=unlink)
            assert removed.status_code == 200 and removed.json()["supporting_documents"] == []
            assert await _events(env) == ["order_confirmed", "document_linked", "document_unlinked"]
            kept = await env.db.contract_precedence_history.find_one({"event": "document_unlinked"})
            assert kept["details"]["documents"][0]["document_id"] == DOC

    _run(scenario)


def test_the_executed_agreement_is_verified_on_its_own_record_and_never_by_the_order(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            url = f"{BASE}/agreement"
            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)).status_code == 200
            assert (await _standing(env)).approved and (await _standing(env)).agreement_verified is False

            # Not verified without an uploaded document or an express confirmation.
            nothing = await env.call("POST", url, json={"action": "verify_reviewed", "effect_on_order": "none",
                                                        "statement": "Read in full against Volume 2.",
                                                        "reason": REASON})
            assert nothing.status_code == 422 and "Upload it and link it first" in nothing.json()["detail"]
            for action in ("verify_reviewed", "confirm_provisions", "withdraw"):
                refused = await env.call("POST", url, "client", json={
                    "action": action, "document_id": DOC, "effect_on_order": "none",
                    "statement": "The agreement adopts the order of GCC 1.5.", "reason": REASON})
                assert refused.status_code == 403, refused.text
            assert await env.db.contract_agreement_verifications.count_documents({"verified": True}) == 0

            # Uploaded and linked is not verified.
            linked = await env.call("POST", url, "client", json={"action": "link_document", "document_id": DOC,
                                                                 "reason": REASON})
            assert linked.status_code == 200, linked.text
            assert linked.json()["status"] == "uploaded_not_reviewed" and linked.json()["verified"] is False
            assert (await _standing(env)).agreement_verified is False
            unassessed = await env.call("POST", url, json={"action": "verify_reviewed",
                                                           "statement": "Read in full against Volume 2.",
                                                           "reason": REASON})
            assert unassessed.status_code == 422

            verified = await env.call("POST", url, json={
                "action": "verify_reviewed", "effect_on_order": "none",
                "statement": "Read in full; Article 3 adopts GCC Sub-Clause 1.5 unchanged.", "reason": REASON})
            assert verified.status_code == 200, verified.text
            body = verified.json()
            assert body["status"] == "verified" and body["verified"] is True and body["basis"] == "document_review"
            assert body["verified_by"] == "user-superadmin" and body["document"]["document_id"] == DOC
            assert "next_step" not in body
            standing = await _standing(env)
            assert standing.agreement_verified is True and standing.record["revision"] == 1

            withdrawn = await env.call("POST", url, json={"action": "withdraw", "reason": REASON})
            assert withdrawn.status_code == 200 and withdrawn.json()["status"] == "uploaded_not_reviewed"
            assert withdrawn.json()["verified"] is False

            # An express confirmation verifies without the document; an agreement
            # that changes the order still changes nothing by itself.
            confirmed = await env.call("POST", url, json={
                "action": "confirm_provisions", "effect_on_order": "changes_order",
                "statement": "Article 3 of the executed agreement places Addendum No. 1 above the SCC.",
                "reason": REASON})
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["basis"] == "express_confirmation" and "Propose the change" in confirmed.json()["next_step"]
            standing = await _standing(env)
            assert [e["label"] for e in standing.record["entries"]] == ["(a)", "(b)", "(g)", "(k)", "(l)"]
            assert await _events(env) == [
                "order_confirmed", "agreement_document_linked", "agreement_verified_by_review",
                "agreement_verification_withdrawn", "agreement_provisions_confirmed"]
            assert await env.db.audit_events.find_one({"action": "contract_agreement.verified_by_review"})

    _run(scenario)


def test_question_answering_and_arbitration_apply_the_order_in_force_and_no_proposal(monkeypatch) -> None:
    async def scenario() -> None:
        from types import SimpleNamespace

        from rbac_backend.retrieval.service import RetrievalService
        from rbac_backend.services.arbitration_drafting.context import ArbitrationContextBuilder
        from rbac_backend.services.arbitration_drafting.service import stable_generation_input_hash

        async with _env(monkeypatch) as env:
            holder = SimpleNamespace(db=env.db)
            request = SimpleNamespace(filters=SimpleNamespace(org_id=ORG, project_id=PROJECT))
            draft = {"organization_id": ORG, "project_id": PROJECT}

            async def prompt() -> str:
                rule = await RetrievalService._approved_precedence_rule(holder, request)
                return RetrievalService._build_iterative_prompt(
                    holder, question="Which document prevails?", answer_style=None, citation_map={},
                    require_citations=True, precedence_rule=rule)

            # No order recorded: the general wording, and nothing invented.
            before = await prompt()
            assert "SCC supersedes GCC" in before and "approved for this project" not in before
            warnings: List[str] = []
            summary = await ArbitrationContextBuilder(env.db)._contract_precedence(draft, warnings)
            assert summary["status"] == "not_configured" and summary["entries"] == [] and warnings == []
            bare_hash = stable_generation_input_hash({"draft": draft})
            assert stable_generation_input_hash({"draft": draft, "contract_precedence": summary}) == bare_hash

            # Recorded but not confirmed: not applied, and arbitration says so.
            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROVISIONAL)).status_code == 200
            assert "SCC supersedes GCC" in await prompt()
            summary = await ArbitrationContextBuilder(env.db)._contract_precedence(draft, warnings)
            assert summary["status"] == "unconfirmed" and summary["entries"] == []
            assert len(warnings) == 1 and "not been confirmed" in warnings[0]

            assert (await env.call("POST", f"{BASE}/confirm", json={"expected_revision": 1, "reason": REASON})
                    ).status_code == 200
            in_force = await prompt()
            assert "SCC supersedes GCC" not in in_force and "Use SCC requirements over GCC" not in in_force
            assert ("(a) Contract Agreement; (b) Letter of Acceptance; (g) Instructions to Tenderers; "
                    "(k) Special Conditions of Contract; (l) General Conditions of Contract") in in_force
            assert "GCC Sub-Clause 1.5, Volume 2, page 4" in in_force
            assert "executed Contract Agreement has not been verified" in in_force
            warnings = []
            summary = await ArbitrationContextBuilder(env.db)._contract_precedence(draft, warnings)
            assert summary["status"] == "approved" and summary["revision"] == 1 and warnings == []
            assert [e["label"] for e in summary["entries"]] == ["(a)", "(b)", "(g)", "(k)", "(l)"]
            first_hash = stable_generation_input_hash({"draft": draft, "contract_precedence": summary})
            assert first_hash != bare_hash

            # A proposal awaiting review is announced and not applied.
            change = (await env.call("POST", f"{BASE}/changes", "projectadmin", json=SWAPPED)).json()
            assert "Addendum No. 1" not in await prompt()
            summary = await ArbitrationContextBuilder(env.db)._contract_precedence(draft, warnings)
            assert summary["pending_change"] is True and len(warnings) == 1 and "awaits review" in warnings[0]
            assert stable_generation_input_hash({"draft": draft, "contract_precedence": summary}) == first_hash

            assert (await env.call("POST", f"{BASE}/changes/{change['change_id']}/decision",
                                   json={"approve": True, "reason": REASON})).status_code == 200
            assert "(c) Addendum No. 1" in await prompt()
            summary = await ArbitrationContextBuilder(env.db)._contract_precedence(draft, [])
            assert summary["revision"] == 2
            assert stable_generation_input_hash({"draft": draft, "contract_precedence": summary}) != first_hash

    _run(scenario)


def test_who_may_approve_a_change_depends_on_who_proposed_it(monkeypatch) -> None:
    """Owner decision of 22 Dec 2026, one row per proposer."""

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE)).status_code == 200
            body = {**SWAPPED, "supporting_document_ids": []}
            approve = {"approve": True, "reason": REASON}

            async def propose(name: str) -> str:
                response = await env.call("POST", f"{BASE}/changes", name, json=body)
                assert response.status_code == 201, (name, response.text)
                return response.json()["change_id"]

            async def decide(change_id: str, name: str, **scope: str) -> httpx.Response:
                return await env.call("POST", f"{BASE}/changes/{change_id}/decision", name, json=approve, **scope)

            async def reset(change_id: str) -> None:
                # Back to the first order, so the next row starts from the same place.
                await env.db.contract_precedence_changes.delete_many({})
                await env.db.contract_precedence_profiles.update_one(
                    {"project_id": PROJECT}, {"$set": {"entries": PROFILE["entries"],
                                                       "source_reference": PROFILE["source_reference"]}})

            # Not one of the four roles, or outside their own scope: no proposal.
            assert (await env.call("POST", f"{BASE}/changes", "client", json=body)).status_code == 403
            for outsider in ("otherorgadmin", "staffelsewhere"):
                refused = await env.call("POST", f"{BASE}/changes", outsider, json=body)
                assert refused.status_code in (403, 404), (outsider, refused.text)
            assert await env.db.contract_precedence_changes.count_documents({}) == 0

            # A Project Admin's change: an Organisation Admin approves it.
            change = await propose("projectadmin")
            stored = await env.db.contract_precedence_changes.find_one({"change_id": change})
            assert stored["proposed_by_role"] == "project_admin"
            for name in ("projectadmin", "staff", "client"):
                refused = await decide(change, name)
                assert refused.status_code == 403, (name, refused.text)
            assert "Organisation Admin" in (await decide(change, "projectadmin")).json()["detail"]
            assert (await decide(change, "otherorgadmin", org=OTHER_ORG, project=OTHER_PROJECT)).status_code == 404
            assert (await decide(change, "otherorgadmin")).status_code in (403, 404)
            view = (await env.call("GET", BASE, "projectadmin")).json()["pending_change"]
            assert view["can_decide"] is False and view["can_withdraw"] is True
            assert (await env.call("GET", BASE, "orgadmin")).json()["pending_change"]["can_decide"] is True
            done = await decide(change, "orgadmin")
            assert done.status_code == 200, done.text
            assert done.json()["profile"]["revision"] == 2 and done.json()["profile"]["confirmed_by"] == "user-orgadmin"
            row = await env.db.contract_precedence_history.find_one({"change_id": change, "event": "change_approved"})
            assert row["details"]["proposed_by_role"] == "project_admin"
            assert row["details"]["decided_by_role"] == "organisation_admin"
            await reset(change)

            # An Organisation Admin's change: they may approve it themselves.
            change = await propose("orgadmin")
            for name in ("projectadmin", "staff"):
                assert (await decide(change, name)).status_code == 403, name
            assert (await decide(change, "orgadmin")).status_code == 200
            await reset(change)

            # A staff member's change: another staff member allocated here, never themselves.
            change = await propose("staff")
            for name in ("staff", "orgadmin", "projectadmin"):
                refused = await decide(change, name)
                assert refused.status_code == 403, (name, refused.text)
            assert "Another ContraClaim Staff" in (await decide(change, "staff")).json()["detail"]
            assert (await decide(change, "staffelsewhere")).status_code in (403, 404)
            assert (await env.call("GET", BASE, "staff")).json()["pending_change"]["can_decide"] is False
            assert (await decide(change, "staff2")).status_code == 200
            await reset(change)

            # A Super Admin's change: a Super Admin, themselves included; and a
            # Super Admin may approve anyone's.
            change = await propose("superadmin")
            for name in ("orgadmin", "staff2", "projectadmin"):
                assert (await decide(change, name)).status_code == 403, name
            assert (await decide(change, "superadmin")).status_code == 200
            await reset(change)
            for name in ("projectadmin", "orgadmin", "staff"):
                change = await propose(name)
                assert (await decide(change, "superadmin")).status_code == 200, name
                await reset(change)

            # Confirming the order, verifying the agreement and removing a link: the
            # Super Admin, and an Organisation Admin for their own organisation only.
            confirm = {"expected_revision": 1, "reason": REASON}
            agreement = {"action": "confirm_provisions", "reason": REASON, "effect_on_order": "none",
                         "statement": "Article 3 of the agreement repeats the order of Sub-Clause 1.5."}
            for name in ("staff", "projectadmin", "client"):
                refused = await env.call("POST", f"{BASE}/confirm", name, json=confirm)
                assert refused.status_code == 403, (name, refused.text)
                refused = await env.call("POST", f"{BASE}/agreement", name, json=agreement)
                assert refused.status_code == 403, (name, refused.text)
            for call in (confirm, agreement):
                path = f"{BASE}/confirm" if call is confirm else f"{BASE}/agreement"
                outside = await env.call("POST", path, "otherorgadmin", json=call)
                assert outside.status_code in (403, 404), outside.text
            assert (await env.call("GET", BASE, "orgadmin")).json()["can_review"] is True
            assert (await env.call("GET", BASE, "projectadmin")).json()["can_review"] is False
            revision = (await env.call("GET", BASE, "orgadmin")).json()["profile"]["revision"]
            done = await env.call("POST", f"{BASE}/confirm", "orgadmin", json={**confirm, "expected_revision": revision})
            assert done.status_code == 200 and done.json()["confirmed_by"] == "user-orgadmin", done.text
            verified = await env.call("POST", f"{BASE}/agreement", "orgadmin", json=agreement)
            assert verified.status_code == 200 and verified.json()["verified_by"] == "user-orgadmin", verified.text

    _run(scenario)


def test_a_staff_account_acts_project_by_project_from_the_allocation_of_each(monkeypatch) -> None:
    """A staff account may be allocated to several projects, in different organisations.

    What it may do is answered for the project the request names, from the
    allocation for that project, never from an allocation held elsewhere.
    """

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            here = {"org": ORG, "project": PROJECT}
            there = {"org": OTHER_ORG, "project": OTHER_PROJECT}
            for scope in (here, there):
                assert (await env.call("PUT", "/contract-structure/precedence-profile", json=PROFILE,
                                       **scope)).status_code == 200
            body = {**SWAPPED, "supporting_document_ids": []}
            approve = {"approve": True, "reason": REASON}

            # Allocated to both: proposes in both, each proposal stored for its own project.
            ids = {}
            for label, scope in (("here", here), ("there", there)):
                made = await env.call("POST", f"{BASE}/changes", "staffboth", json=body, **scope)
                assert made.status_code == 201, (label, made.text)
                ids[label] = made.json()["change_id"]
                stored = await env.db.contract_precedence_changes.find_one({"change_id": ids[label]})
                assert stored["project_id"] == scope["project"] and stored["org_id"] == scope["org"]
                assert stored["proposed_by_role"] == "contraclaim_staff"

            # Not their own, in either project.
            for label, scope in (("here", here), ("there", there)):
                own = await env.call("POST", f"{BASE}/changes/{ids[label]}/decision", "staffboth", json=approve, **scope)
                assert own.status_code == 403, (label, own.text)

            # A colleague allocated only to the other project cannot approve this one,
            # under either selection; the colleague allocated here can.
            url = f"{BASE}/changes/{ids['here']}/decision"
            assert (await env.call("POST", url, "staffelsewhere", json=approve, **here)).status_code in (403, 404)
            assert (await env.call("POST", url, "staffelsewhere", json=approve, **there)).status_code == 404
            assert (await env.call("POST", url, "staff", json=approve, **here)).status_code == 200
            url = f"{BASE}/changes/{ids['there']}/decision"
            assert (await env.call("POST", url, "staff", json=approve, **there)).status_code in (403, 404)
            assert (await env.call("POST", url, "staffelsewhere", json=approve, **there)).status_code == 200

            # A project of the same organisation with no allocation, and a selection
            # that pairs an allocated project with the wrong organisation: refused.
            nowhere = await env.call("GET", BASE, "staffboth", org=ORG, project=UNALLOCATED_PROJECT)
            assert nowhere.status_code in (403, 404), nowhere.text
            crossed = await env.call("GET", BASE, "staffboth", org=ORG, project=OTHER_PROJECT)
            assert crossed.status_code in (403, 404), crossed.text

            # An allocation that does not name the permission gives no right to propose,
            # whatever the account's other allocation grants.
            await env.db.expert_allocations.update_one(
                {"_id": f"alloc-staffboth-{OTHER_PROJECT}"}, {"$set": {"permissions_granted": ["dms.document.view"]}})
            await env.db.contract_precedence_changes.delete_many({})
            assert (await env.call("POST", f"{BASE}/changes", "staffboth", json=body, **there)).status_code == 403
            view = await env.call("GET", BASE, "staffboth", **there)
            assert view.status_code != 200 or view.json()["can_propose"] is False

    _run(scenario)
