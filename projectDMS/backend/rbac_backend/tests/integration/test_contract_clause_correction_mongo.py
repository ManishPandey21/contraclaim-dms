"""A clause record is corrected, reviewed and classified on the record.

Real HTTP, real JWT, real Mongo and the real policy chain; no dependency is
overridden except the search-index client, which records what it is asked to
remove and to write. What it pins:

* a correction keeps what the reader extracted, the corrected wording and a
  history row saying who, when, why, before and after; the stored page text
  (the PDF's text) is never changed;
* a material correction withdraws verification and AI authorisation and takes
  the clause out of the search index; a non-material one does not;
* verifying and authorising are separate decisions of a Super Admin, each
  recorded with who made it; a corrected clause cannot be authorised before
  it is verified as it now reads, and whole-document authorisation leaves
  corrected, flagged and withheld clauses out;
* an authorised clause is written to the search index from its corrected
  wording; a failed index write is reported, not hidden; vector search drops
  a stale hit for a corrected clause;
* a write made against an older revision is refused and changes nothing, and
  of two concurrent writers exactly one succeeds;
* split, merge and boundary changes lose no wording, delete no record and
  put every touched clause back to review;
* a clause the readers missed can be added; a re-index does not undo a
  person's correction, and a re-confirmed structure does not undo a person's
  classification;
* a person outside the project, or without the permissions, is refused, and a
  clause of another project cannot be reached by its identifier;
* a Special Conditions provision gets an explicit classification and the
  exact clause, paragraph or sentence it affects; a whole clause is replaced
  or deleted only on the provision's own quoted words; Part 1 and Part 2 are
  separate records and separate answers; a corrected or added provision
  survives a re-confirmation of the structure.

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

ORG, OTHER_ORG = "org-correction-a", "org-correction-b"
PROJECT, SECOND_PROJECT, OTHER_PROJECT = "proj-correction-a1", "proj-correction-a2", "proj-correction-b1"
DOC, SECOND_DOC = str(ObjectId()), str(ObjectId())
REASON = "Compared with the printed page of the volume"
EDITOR_ROLE, READER_ROLE = ObjectId(), ObjectId()

PAGES: Dict[int, str] = {
    1: "TENDER DOCUMENTS\nVOLUME 2\nGENERAL CONDITIONS OF CONTRACT",
    2: "GENERAL CONDITIONS OF CONTRACT\n8.5 If the Contractor fails to complete, he shall pay liquidated damages.\n"
       "9.1 The Works shall be taken over when completed.\n13.2.1 The Engineer may instruct a variation.\n"
       "j) any other change.\n13.2.2 The Contractor shall execute each variation.",
    3: "TENDER DOCUMENTS\nVOLUME 2\nSPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 1: for Civil works",
    4: "Special Conditions of Contract (SCC)\n1. Preamble SCC is to be read in conjunction with GCC.\n"
       "2. Clause 8.5 Liquidated Damages for Delay\nFirst paragraph of Clause 8.5 of GCC is replaced by the following:\n"
       "The Contractor shall pay 0.05 percent per day.\n"
       "3. Clause 9.1 Taking Over Certificate\nThe Contractor shall give 14 days notice of readiness.",
    5: "TENDER DOCUMENTS\nVOLUME 2\nSPECIAL CONDITIONS OF CONTRACT (SCC)\nPart 2: for E&M works",
    6: "Special Conditions of Contract (SCC)\n1. Sub-Clause 8.5 Liquidated Damages\nGCC clause is replaced with\n"
       "The Contractor shall pay 0.1 percent per week.\n"
       "2. Sub-Clause 9.1 Taking Over\nGCC clause 9.1 stands deleted.",
}
WORDING = {
    "8.5": "If the Contractor fails to complete, he shall pay liquidated damages.",
    "9.1": "The Works shall be taken over when completed.",
    "13.2.1": "The Engineer may instruct a variation.",
    "13.2.2": "j) any other change. The Contractor shall execute each variation.",
}
SECTIONS = [
    {"kind": "cover", "page_start": 1, "page_end": 1},
    {"kind": "general_conditions", "page_start": 2, "page_end": 2},
    {"kind": "cover", "page_start": 3, "page_end": 3},
    {"kind": "special_conditions", "page_start": 4, "page_end": 4, "part": "1", "part_scope": "for Civil works"},
    {"kind": "cover", "page_start": 5, "page_end": 5},
    {"kind": "special_conditions", "page_start": 6, "page_end": 6, "part": "2", "part_scope": "for E&M works"},
]


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


def uid(number: str, document_id: str = DOC) -> str:
    return f"{document_id}-{number}"


def _clause(number: str, *, document_id: str = DOC, project: str = PROJECT, org: str = ORG, page: int = 2,
            **extra: Any) -> Dict[str, Any]:
    from rbac_backend.services.contract_clause.storage_service import ClauseStorageService

    text = WORDING.get(number, f"Wording of clause {number}.")
    return {"clause_uid": uid(number, document_id), "org_id": org, "project_id": project, "contract_id": "ct-1",
            "document_id": document_id, "clause_no": number, "clause_title": f"Clause {number}",
            "page_start": page, "page_end": page, "text": text, "cleaned_text": text,
            "checksum": ClauseStorageService.checksum(text), "document_type": "GCC",
            "chunk_type": "clause", "chunk_index": int(float(number.split(".")[0])), "chunk_part": 1,
            "chunk_total": 1, "confidence": "high", "extraction_method": "text",
            "is_current": True, "is_superseded": False, "is_authorised_for_ai": True,
            "quality_status": "validated", "human_review_required": False,
            "verified_by": "user-superadmin", "verified_at": datetime(2026, 12, 1), "embedding_status": "done",
            "qdrant_point_id": uid(number, document_id), **extra}


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_many([
        {"_id": EDITOR_ROLE, "name": "Clause Editor", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now,
         "permissions": ["dms.document.view", "dms.contract.read", "dms.contract.update",
                         "dms.contract.clause.read", "dms.contract.clause.create"]},
        {"_id": READER_ROLE, "name": "Clause Reader", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now,
         "permissions": ["dms.document.view", "dms.contract.read", "dms.contract.clause.read"]},
    ])
    await db.organizations.insert_many([{"_id": ORG, "name": "A"}, {"_id": OTHER_ORG, "name": "B"}])
    await db.projects.insert_many([
        {"_id": PROJECT, "name": "A1", "organization_id": ORG},
        {"_id": SECOND_PROJECT, "name": "A2", "organization_id": ORG},
        {"_id": OTHER_PROJECT, "name": "B1", "organization_id": OTHER_ORG},
    ])
    await db.subscriptions.insert_many([
        {"_id": f"sub-{org}", "organization_id": org, "project_id": None, "package_id": None, "status": "active",
         "billing_status": "active", "plan_code": "claims_commercial_desk", "updated_at": now}
        for org in (ORG, OTHER_ORG)
    ])

    def user(name: str, roles: List[Any], org: Optional[str], projects: List[str]) -> Dict[str, Any]:
        return {"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
                "first_name": name.capitalize(), "last_name": "Tester",
                "account_type": "client_user", "roles": roles, "organization_id": org,
                "organizations": [org] if org else [], "projects": projects}

    await db.users.insert_many([
        user("superadmin", ["superadmin"], None, []),
        user("editor", [str(EDITOR_ROLE), "admin"], ORG, [PROJECT, SECOND_PROJECT]),
        user("second", [str(EDITOR_ROLE), "admin"], ORG, [PROJECT]),
        user("reader", [str(READER_ROLE), "user"], ORG, [PROJECT]),
        user("outsider", [str(EDITOR_ROLE), "admin"], OTHER_ORG, [OTHER_PROJECT]),
    ])
    await db.documents.insert_many([
        {"_id": ObjectId(DOC), "organization_id": ORG, "project_id": PROJECT, "uploadType": "contract",
         "subject": "Volume 2", "processing_status": "metadata_extracted", "contract_id": "ct-1"},
        {"_id": ObjectId(SECOND_DOC), "organization_id": ORG, "project_id": SECOND_PROJECT,
         "uploadType": "contract", "subject": "Other project volume", "processing_status": "metadata_extracted",
         "contract_id": "ct-2"},
    ])
    await db.contract_ocr_pages.insert_many(
        [{"document_id": DOC, "page_number": number, "cleaned_text": text} for number, text in PAGES.items()]
    )
    await db.contract_clauses.insert_many(
        [_clause(number) for number in WORDING]
        + [_clause("8.5", document_id=SECOND_DOC, project=SECOND_PROJECT)]
    )


def _token(name: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{name}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


class RecordingIndex:
    """Stands in for the vector store: what was removed, what was written."""

    def __init__(self) -> None:
        self.removed: List[str] = []
        self.written: Dict[str, str] = {}
        self.fail_writes = False

    async def remove(self, clause_uids) -> str:
        self.removed.extend(clause_uids)
        for clause_uid in clause_uids:
            self.written.pop(clause_uid, None)
        return "removed"

    async def index(self, rows) -> str:
        if self.fail_writes:
            return "indexing_failed"
        for row in rows:
            self.written[row["clause_uid"]] = row["cleaned_text"]
        return "indexed"


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient, index: RecordingIndex) -> None:
        self.db, self._client, self.index = db, client, index

    async def call(self, method: str, path: str, name: Optional[str] = "editor", *, json: Any = None,
                   org: str = ORG, project: str = PROJECT, params: Any = None) -> httpx.Response:
        headers = {"X-Org-Id": org, "X-Proj-Id": project}
        if name:
            headers["Authorization"] = f"Bearer {_token(name)}"
        return await self._client.request(method, f"/api{path}", headers=headers, json=json, params=params)

    async def row(self, number: str, document_id: str = DOC) -> Dict[str, Any]:
        return await self.db.contract_clauses.find_one({"clause_uid": uid(number, document_id)})

    async def rev(self, number: str) -> int:
        return int((await self.row(number)).get("record_revision") or 0)

    async def correct(self, number: str, name: str = "editor", **changes: Any) -> httpx.Response:
        body = {"reason": REASON, "expected_revision": await self.rev(number), **changes}
        return await self.call("POST", f"/contracts/clauses/{uid(number)}/corrections", name, json=body)

    async def review(self, number: str, decision: str, name: str = "superadmin") -> httpx.Response:
        body = {"decision": decision, "reason": REASON, "expected_revision": await self.rev(number)}
        return await self.call("POST", f"/contracts/clauses/{uid(number)}/review", name, json=body)

    async def history(self, clause_uid: str) -> List[Dict[str, Any]]:
        rows = self.db.contract_clause_revisions.find({"resource_id": clause_uid})
        return sorted([r async for r in rows], key=lambda r: r["revision"])

    async def confirm_structure(self) -> None:
        response = await self.call("POST", f"/contracts/{DOC}/structure/confirm", "superadmin",
                                   json={"reason": REASON, "sections": SECTIONS})
        assert response.status_code == 200, response.text


@asynccontextmanager
async def _env(monkeypatch) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.core.database import get_db
    from rbac_backend.routers import contract_clauses
    from rbac_backend.services.contract_clause.correction_service import ClauseCorrectionService
    from rbac_backend.services.contract_clause.index_service import ClauseIndexService
    from rbac_backend.services.policy_service import PolicyService

    mongo: Any = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"clause_correction_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    index = RecordingIndex()

    # Only the search-index client is replaced: the real services, the real
    # policy chain and the real database answer every request.
    async def correction_service(db=__import__("fastapi").Depends(get_db)) -> ClauseCorrectionService:
        return ClauseCorrectionService(db=db, policy_service=PolicyService(db=db), index_sync=index)

    async def index_service(db=__import__("fastapi").Depends(get_db)) -> ClauseIndexService:
        return ClauseIndexService(db=db, policy_service=PolicyService(db=db), index_sync=index)

    app = FastAPI()
    # The application's own mapping of domain errors to responses, as in main.py.
    from rbac_backend.core.errors import register_domain_error_handler

    register_domain_error_handler(app)
    app.include_router(contract_clauses.router, prefix="/api")
    app.dependency_overrides[contract_clauses.get_clause_correction_service] = correction_service
    app.dependency_overrides[contract_clauses.get_clause_index_service] = index_service
    try:
        await _seed(db)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(db, client, index)
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


def _run(scenario) -> Any:
    return asyncio.run(scenario())


CORRECTED = "If the Contractor fails to complete within the Time for Completion, he shall pay liquidated damages."


# --------------------------------------------------------------------------- #
# Versioning and audit trail
# --------------------------------------------------------------------------- #
def test_a_correction_keeps_the_original_the_corrected_wording_and_who_when_why(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            pages_before = [p async for p in env.db.contract_ocr_pages.find({}, {"_id": 0}).sort("page_number", 1)]
            response = await env.correct("8.5", text=CORRECTED, clause_title="Liquidated Damages")
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["review_state"] == "corrected_awaiting_verification"
            assert body["record_revision"] == 1 and body["content_revision"] == 1

            row = await env.row("8.5")
            assert row["text"] == CORRECTED and row["cleaned_text"] == CORRECTED
            assert row["clause_title"] == "Liquidated Damages"
            # What the reader extracted is kept beside the corrected wording.
            assert row["original_extraction"]["text"] == WORDING["8.5"]
            assert row["original_extraction"]["clause_title"] == "Clause 8.5"
            assert row["last_corrected_by"] == "user-editor" and row["manually_edited"] is True

            history = await env.history(uid("8.5"))
            assert len(history) == 1
            entry = history[0]
            assert (entry["action"], entry["material"], entry["reason"]) == ("corrected", True, REASON)
            assert entry["actor_id"] == "user-editor" and entry["actor_label"] == "Editor Tester"
            assert isinstance(entry["at"], datetime)
            assert entry["before"]["text"] == WORDING["8.5"] and entry["after"]["text"] == CORRECTED
            # The earlier verification is on the record of what was withdrawn.
            assert entry["before"]["verified_by"] == "user-superadmin" and entry["after"]["verified_by"] is None

            # A second correction: the original is still the reader's, and history grows.
            again = await env.correct("8.5", text=CORRECTED + " Extra.")
            assert again.status_code == 200
            row = await env.row("8.5")
            assert row["original_extraction"]["text"] == WORDING["8.5"] and row["record_revision"] == 2
            assert [h["revision"] for h in await env.history(uid("8.5"))] == [1, 2]

            # The source is untouched: the stored page text reads as it did.
            assert pages_before == [
                p async for p in env.db.contract_ocr_pages.find({}, {"_id": 0}).sort("page_number", 1)
            ]
            audit = await env.db.audit_events.find_one({"action": "contract_clause.corrected"})
            assert audit and audit["actor_id"] == "user-editor" and audit["reason"] == REASON

            shown = await env.call("GET", f"/contracts/clauses/{uid('8.5')}/history", "reader")
            assert shown.status_code == 200
            assert [h["revision"] for h in shown.json()["history"]] == [2, 1]

    _run(scenario)


def test_a_reason_is_required_and_an_empty_change_is_refused(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            short = await env.call("POST", f"/contracts/clauses/{uid('8.5')}/corrections",
                                   json={"reason": "typo", "expected_revision": 0, "text": CORRECTED})
            assert short.status_code == 422
            same = await env.correct("8.5", text=WORDING["8.5"])
            assert same.status_code == 422 and "Nothing was changed" in same.json()["detail"]
            empty = await env.correct("8.5", text="   ")
            assert empty.status_code == 422
            pages = await env.correct("8.5", page_start=5, page_end=99)
            assert pages.status_code == 422 and "outside the document" in pages.json()["detail"]
            assert (await env.row("8.5")).get("record_revision") is None
            assert await env.db.contract_clause_revisions.count_documents({}) == 0

    _run(scenario)


# --------------------------------------------------------------------------- #
# AI authorisation invalidation and search-index synchronisation
# --------------------------------------------------------------------------- #
def test_a_material_correction_withdraws_verification_and_authorisation_until_reviewed(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            env.index.written = {uid(n): WORDING[n] for n in WORDING}
            assert (await env.row("8.5"))["is_authorised_for_ai"] is True

            response = await env.correct("8.5", text=CORRECTED)
            assert response.status_code == 200 and response.json()["search_index_state"] == "removed"
            row = await env.row("8.5")
            assert row["is_authorised_for_ai"] is False and row["verified_by"] is None
            assert row["quality_status"] == "needs_review" and row["human_review_required"] is True
            assert row["correction_pending_review"] is True and row["embedding_status"] == "pending"
            # Out of the search index at once; the other clauses are untouched.
            assert env.index.removed == [uid("8.5")] and uid("8.5") not in env.index.written
            assert (await env.row("9.1"))["is_authorised_for_ai"] is True

            # What drafting and the clause check read no longer offers it.
            offered = [r["clause_no"] async for r in env.db.contract_clauses.find(
                {"org_id": ORG, "project_id": PROJECT, "is_current": True, "is_authorised_for_ai": True})]
            assert "8.5" not in offered and "9.1" in offered

            # It cannot be authorised before it is verified as it now reads.
            early = await env.review("8.5", "authorise")
            assert early.status_code == 422 and "Verify the clause" in early.json()["detail"]
            # Nor swept in with a whole-document authorisation.
            whole = await env.call("POST", f"/contracts/{DOC}/clauses/authorise", "superadmin",
                                   json={"reason": REASON})
            assert whole.status_code == 200, whole.text
            assert whole.json()["clauses_awaiting_review_of_correction"] == 1
            assert (await env.row("8.5"))["is_authorised_for_ai"] is False

            # Verifying is its own decision and does not authorise.
            verified = await env.review("8.5", "verify")
            assert verified.status_code == 200 and verified.json()["review_state"] == "verified"
            row = await env.row("8.5")
            assert row["verified_by"] == "user-superadmin" and row["verified_content_revision"] == 1
            assert row["is_authorised_for_ai"] is False and uid("8.5") not in env.index.written

            authorised = await env.review("8.5", "authorise")
            assert authorised.status_code == 200, authorised.text
            assert authorised.json()["review_state"] == "approved_for_ai"
            assert authorised.json()["search_index_state"] == "indexed"
            # The index now holds the corrected wording, not the extracted one.
            assert env.index.written[uid("8.5")] == CORRECTED
            actions = [h["action"] for h in await env.history(uid("8.5"))]
            assert actions == ["corrected", "review:verify", "review:authorise"]
            who = {h["action"]: h["actor_id"] for h in await env.history(uid("8.5"))}
            assert who == {"corrected": "user-editor", "review:verify": "user-superadmin",
                           "review:authorise": "user-superadmin"}

            # A further material correction withdraws it all again.
            assert (await env.correct("8.5", clause_no="8.5.1")).status_code == 200
            row = await env.row("8.5")
            assert row["is_authorised_for_ai"] is False and row["verified_by"] is None
            assert row["clause_path"] == ["8", "8.5", "8.5.1"] and row["parent_clause_no"] == "8.5"
            assert uid("8.5") not in env.index.written

    _run(scenario)


def test_a_non_material_correction_leaves_the_review_standing(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            related = await env.correct("8.5", related_clause_nos=["8.4", "9.1"])
            assert related.status_code == 200 and related.json()["review_state"] == "approved_for_ai"
            spaced = await env.correct("8.5", text=WORDING["8.5"].replace(" ", "  "))
            assert spaced.status_code == 200
            row = await env.row("8.5")
            assert row["is_authorised_for_ai"] is True and row["verified_by"] == "user-superadmin"
            assert row["related_clause_nos"] == ["8.4", "9.1"] and not row.get("correction_pending_review")
            assert env.index.removed == []
            assert [h["material"] for h in await env.history(uid("8.5"))] == [False, False]

    _run(scenario)


def test_a_failed_index_write_is_reported_and_withheld_and_flagged_clauses_leave_the_index(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.correct("8.5", text=CORRECTED)
            env.index.fail_writes = True
            both = await env.review("8.5", "verify_and_authorise")
            assert both.status_code == 200 and both.json()["search_index_state"] == "indexing_failed"
            row = await env.row("8.5")
            # Authorised on the record, and the record says the index does not have it.
            assert row["is_authorised_for_ai"] is True and row["search_index_state"] == "indexing_failed"
            assert row["embedding_status"] == "failed"

            withheld = await env.review("9.1", "withhold")
            assert withheld.status_code == 200 and withheld.json()["review_state"] == "withheld_from_ai"
            assert (await env.row("9.1"))["is_authorised_for_ai"] is False and uid("9.1") in env.index.removed
            refused = await env.review("9.1", "authorise")
            assert refused.status_code == 422 and "withheld" in refused.json()["detail"]
            assert (await env.review("9.1", "release")).json()["review_state"] == "verified"

            flagged = await env.review("13.2.1", "require_correction")
            assert flagged.json()["review_state"] == "correction_required"
            row = await env.row("13.2.1")
            assert row["is_authorised_for_ai"] is False and row["verified_by"] is None
            assert uid("13.2.1") in env.index.removed

            summary = await env.call("GET", f"/contracts/{DOC}/clauses/review-summary", "reader")
            assert summary.status_code == 200
            states = summary.json()["by_state"]
            assert states["approved_for_ai"] == 2 and states["verified"] == 1
            assert states["correction_required"] == 1 and summary.json()["total"] == 4

    _run(scenario)


def test_vector_search_drops_a_stale_hit_for_a_corrected_clause(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.retrieval.service import RetrievalService
        from rbac_backend.services.contract_clause.storage_service import ClauseStorageService

        async with _env(monkeypatch) as env:
            def hit(number: str, checksum: Optional[str]) -> Dict[str, Any]:
                return {"score": 0.9, "payload": {"clause_id": uid(number), "chunk_id": uid(number),
                                                  "text": WORDING[number], "checksum": checksum}}

            hits = [hit("8.5", ClauseStorageService.checksum(WORDING["8.5"])),
                    hit("9.1", ClauseStorageService.checksum(WORDING["9.1"])),
                    hit("13.2.1", None),
                    {"score": 0.5, "payload": {"clause_id": "gone", "chunk_id": "gone"}}]
            service = RetrievalService.__new__(RetrievalService)
            service.db = env.db
            kept = await service._current_clause_hits(list(hits))
            assert [h["payload"]["clause_id"] for h in kept] == [uid("8.5"), uid("9.1"), uid("13.2.1")]

            # Corrected: even if its old vector were still in the store, it does not answer.
            await env.correct("8.5", text=CORRECTED)
            kept = await service._current_clause_hits(list(hits))
            assert [h["payload"]["clause_id"] for h in kept] == [uid("9.1"), uid("13.2.1")]

            # Reviewed again: only a vector made from the corrected wording answers.
            await env.review("8.5", "verify_and_authorise")
            kept = await service._current_clause_hits(list(hits))
            assert uid("8.5") not in [h["payload"]["clause_id"] for h in kept]
            fresh = hit("8.5", ClauseStorageService.checksum(CORRECTED))
            assert await service._current_clause_hits([fresh]) == [fresh]

            # An older vector with no checksum cannot vouch for a corrected record.
            await env.correct("13.2.1", clause_title="Right to vary")
            await env.review("13.2.1", "verify_and_authorise")
            assert await service._current_clause_hits([hit("13.2.1", None)]) == []

    _run(scenario)


def test_the_index_synchroniser_removes_and_writes_through_the_vector_client() -> None:
    async def scenario() -> None:
        from rbac_backend.services.contract_clause.correction_service import ClauseIndexSync

        class Vectors:
            def __init__(self) -> None:
                self.deleted: List[Any] = []
                self.upserted: List[Any] = []

            async def delete(self, ids, namespace=None, point_id_for=None):
                self.deleted.append((list(ids), namespace))
                return len(ids)

            async def upsert(self, vectors, chunks, namespace=None, point_id_for=None):
                self.upserted.append((chunks, namespace))
                return len(chunks)

        class Embedder:
            async def embed(self, texts):
                self.texts = texts
                return [[0.1, 0.2] for _ in texts]

        vectors, embedder = Vectors(), Embedder()
        sync = ClauseIndexSync(None, embedder, vectors)
        assert await sync.remove(["a", "b"]) == "removed"
        assert vectors.deleted == [(["a", "b"], "contract_clauses")]
        row = _clause("8.5", text=CORRECTED, cleaned_text=CORRECTED)
        assert await sync.index([row]) == "indexed"
        chunks, namespace = vectors.upserted[0]
        assert namespace == "contract_clauses" and chunks[0]["text"] == CORRECTED
        assert chunks[0]["metadata"]["checksum"] == row["checksum"]
        assert CORRECTED in embedder.texts[0]

        class Broken(Vectors):
            async def delete(self, ids, namespace=None, point_id_for=None):
                raise RuntimeError("store down")

        assert await ClauseIndexSync(None, embedder, Broken()).remove(["a"]) == "removal_failed"

    _run(scenario)


# --------------------------------------------------------------------------- #
# Concurrent editing
# --------------------------------------------------------------------------- #
def test_a_write_against_an_older_revision_is_refused_and_changes_nothing(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            first = await env.call("POST", f"/contracts/clauses/{uid('8.5')}/corrections", "editor",
                                   json={"reason": REASON, "expected_revision": 0, "text": CORRECTED})
            assert first.status_code == 200
            # A second person still holds the record as it was first read.
            stale = await env.call("POST", f"/contracts/clauses/{uid('8.5')}/corrections", "second",
                                   json={"reason": REASON, "expected_revision": 0, "text": "Their own version."})
            assert stale.status_code == 409 and stale.headers["X-Current-Revision"] == "1"
            assert "changed by someone else" in stale.json()["detail"]
            row = await env.row("8.5")
            assert row["text"] == CORRECTED and row["record_revision"] == 1
            assert len(await env.history(uid("8.5"))) == 1

            stale_review = await env.call("POST", f"/contracts/clauses/{uid('8.5')}/review", "superadmin",
                                          json={"decision": "verify", "reason": REASON, "expected_revision": 0})
            assert stale_review.status_code == 409
            assert (await env.row("8.5"))["verified_by"] is None

    _run(scenario)


def test_of_two_concurrent_writers_exactly_one_succeeds(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            def write(name: str, text: str):
                return env.call("POST", f"/contracts/clauses/{uid('9.1')}/corrections", name,
                                json={"reason": REASON, "expected_revision": 0, "text": text})

            texts = [f"Version {index} of the taking-over clause." for index in range(6)]
            responses = await asyncio.gather(*[
                write("editor" if index % 2 else "second", text) for index, text in enumerate(texts)
            ])
            codes = sorted(r.status_code for r in responses)
            assert codes == [200, 409, 409, 409, 409, 409], codes
            winner = next(r for r in responses if r.status_code == 200).json()["text"]
            row = await env.row("9.1")
            assert row["text"] == winner and row["record_revision"] == 1
            history = await env.history(uid("9.1"))
            assert len(history) == 1 and history[0]["after"]["text"] == winner

            # A merge racing a correction of one of its fragments: one of them loses.
            revisions = {uid("13.2.1"): await env.rev("13.2.1"), uid("13.2.2"): await env.rev("13.2.2")}
            merge, edit = await asyncio.gather(
                env.call("POST", "/contracts/clauses/merge", "editor",
                         json={"clause_uids": list(revisions), "reason": REASON, "expected_revisions": revisions}),
                env.call("POST", f"/contracts/clauses/{uid('13.2.2')}/corrections", "second",
                         json={"reason": REASON, "expected_revision": 0, "clause_title": "Execution"}),
            )
            assert sorted([merge.status_code, edit.status_code]) == [200, 409]
            first, second = await env.row("13.2.1"), await env.row("13.2.2")
            if merge.status_code == 200:
                assert second["is_current"] is False and second.get("clause_title") == "Clause 13.2.2"
            else:
                # The merge wrote nothing at all: not even its first record.
                assert first.get("record_revision") is None and first["text"] == WORDING["13.2.1"]
                assert second["is_current"] is True and second["clause_title"] == "Execution"

    _run(scenario)


# --------------------------------------------------------------------------- #
# Split, merge, boundary, add
# --------------------------------------------------------------------------- #
def test_split_merge_and_boundary_changes_lose_no_wording_and_delete_no_record(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            # 13.2.2 wrongly begins with item j) of 13.2.1: move it back.
            source = WORDING["13.2.2"]
            cut = len("j) any other change.")
            moved = await env.call("POST", "/contracts/clauses/boundary", json={
                "source_uid": uid("13.2.2"), "target_uid": uid("13.2.1"), "take": "start", "split_at": cut,
                "reason": REASON, "expected_revisions": {uid("13.2.2"): 0, uid("13.2.1"): 0}})
            assert moved.status_code == 200, moved.text
            first, second = await env.row("13.2.1"), await env.row("13.2.2")
            assert first["text"] == WORDING["13.2.1"] + "\nj) any other change."
            assert second["text"] == "The Contractor shall execute each variation."
            before = (WORDING["13.2.1"] + " " + source).split()
            assert (first["text"] + " " + second["text"]).split() == before
            for row in (first, second):
                assert row["is_authorised_for_ai"] is False and row["correction_pending_review"] is True
                assert row["original_extraction"]["text"] in (WORDING["13.2.1"], WORDING["13.2.2"])
            assert set(env.index.removed) == {uid("13.2.1"), uid("13.2.2")}
            stale = await env.call("POST", "/contracts/clauses/boundary", json={
                "source_uid": uid("13.2.2"), "target_uid": uid("13.2.1"), "take": "start", "split_at": 3,
                "reason": REASON, "expected_revisions": {uid("13.2.2"): 0, uid("13.2.1"): 1}})
            assert stale.status_code == 409 and (await env.row("13.2.1"))["record_revision"] == 1

            # Split 8.5 into two clauses.
            text = WORDING["8.5"]
            at = text.index("he shall")
            split = await env.call("POST", f"/contracts/clauses/{uid('8.5')}/split", json={
                "split_at": at, "reason": REASON, "expected_revision": 0, "second_clause_no": "8.6",
                "second_clause_title": "Payment of damages"})
            assert split.status_code == 200, split.text
            parts = split.json()["parts"]
            assert [p["clause_no"] for p in parts] == ["8.5", "8.6"]
            assert parts[0]["text"] + " " + parts[1]["text"] == text
            new = await env.db.contract_clauses.find_one({"clause_uid": parts[1]["clause_uid"]})
            assert new["split_from"] == uid("8.5") and new["origin"] == "split"
            assert new["is_authorised_for_ai"] is False and new["correction_pending_review"] is True
            assert (new["org_id"], new["project_id"], new["document_id"]) == (ORG, PROJECT, DOC)
            assert [h["action"] for h in await env.history(new["clause_uid"])] == ["created_by_split"]
            outside = await env.call("POST", f"/contracts/clauses/{uid('9.1')}/split", json={
                "split_at": 9999, "reason": REASON, "expected_revision": 0})
            assert outside.status_code == 422

            # Merge the two parts back: the second is retired, not deleted.
            merged = await env.call("POST", "/contracts/clauses/merge", json={
                "clause_uids": [uid("8.5"), new["clause_uid"]], "reason": REASON, "separator": "space",
                "expected_revisions": {uid("8.5"): 1, new["clause_uid"]: 1}})
            assert merged.status_code == 200, merged.text
            assert merged.json()["text"] == text
            retired = await env.db.contract_clauses.find_one({"clause_uid": new["clause_uid"]})
            assert retired is not None and retired["is_current"] is False
            assert retired["merged_into"] == uid("8.5") and retired["text"] == parts[1]["text"]
            assert [h["action"] for h in await env.history(uid("8.5"))] == ["split", "merged"]
            assert await env.db.contract_clauses.count_documents({"document_id": DOC}) == 5
            restore = await env.call("POST", f"/contracts/clauses/{new['clause_uid']}/review", "superadmin",
                                     json={"decision": "restore", "reason": REASON, "expected_revision": 2})
            assert restore.status_code == 422 and "merged into another" in restore.json()["detail"]

            # Clauses of two documents cannot be merged.
            cross = await env.call("POST", "/contracts/clauses/merge", "superadmin", json={
                "clause_uids": [uid("9.1"), uid("8.5", SECOND_DOC)], "reason": REASON})
            assert cross.status_code in (403, 404, 422)
            assert (await env.row("9.1")).get("record_revision") is None

    _run(scenario)


def test_a_missing_clause_is_added_and_a_reindex_or_reconfirmation_does_not_undo_a_person(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.contract_clause.storage_service import ClauseStorageService

        async with _env(monkeypatch) as env:
            await env.confirm_structure()
            added = await env.call("POST", f"/contracts/{DOC}/clauses", json={
                "clause_no": "13.2", "clause_title": "Variations", "page_start": 2, "reason": REASON,
                "text": "The Engineer may vary the Works at any time."})
            assert added.status_code == 201, added.text
            body = added.json()
            assert body["origin"] == "added_by_person" and body["contract_section"] == "general_conditions"
            assert body["review_state"] == "corrected_awaiting_verification"
            assert body["is_authorised_for_ai"] is False and body["clause_path"] == ["13", "13.2"]
            assert [h["action"] for h in await env.history(body["clause_uid"])] == ["added"]
            bad_page = await env.call("POST", f"/contracts/{DOC}/clauses", json={
                "clause_no": "99", "page_start": 40, "reason": REASON, "text": "x"})
            assert bad_page.status_code == 422

            # A person corrects the wording and reclassifies a clause.
            assert (await env.correct("8.5", text=CORRECTED)).status_code == 200
            moved = await env.correct("9.1", contract_section="special_conditions", special_conditions_part="1")
            assert moved.status_code == 200, moved.text

            # The reader runs again and offers its own reading of 8.5.
            storage = ClauseStorageService(env.db)
            record = storage.build_record(org_id=ORG, project_id=PROJECT, contract_id="ct-1", document_id=DOC,
                                          clause_no="8.5", text="Reader text again", document_type="GCC")
            record.clause_uid = uid("8.5")
            assert await storage.save_clause(record) == "preserved"
            row = await env.row("8.5")
            assert row["text"] == CORRECTED and row["record_revision"] == 1
            assert row["is_authorised_for_ai"] is False

            # The structure is confirmed again: the person's classification stands.
            await env.confirm_structure()
            row = await env.row("9.1")
            assert (row["contract_section"], row["special_conditions_part"]) == ("special_conditions", "1")
            assert (await env.row("8.5"))["contract_section"] == "general_conditions"

    _run(scenario)


# --------------------------------------------------------------------------- #
# Authorization and project isolation
# --------------------------------------------------------------------------- #
def test_only_permitted_people_of_the_project_correct_and_only_a_super_admin_reviews(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            body = {"reason": REASON, "expected_revision": 0, "text": CORRECTED}
            path = f"/contracts/clauses/{uid('8.5')}/corrections"
            assert (await env.call("POST", path, None, json=body)).status_code == 401
            # May read, may not correct.
            assert (await env.call("POST", path, "reader", json=body)).status_code == 403
            assert (await env.call("GET", f"/contracts/clauses/{uid('8.5')}/review", "reader")).status_code == 200
            # Another organisation's editor, under their own selection and under ours.
            assert (await env.call("POST", path, "outsider", json=body, org=OTHER_ORG,
                                   project=OTHER_PROJECT)).status_code in (403, 404)
            assert (await env.call("POST", path, "outsider", json=body)).status_code in (403, 404)
            assert (await env.call("GET", f"/contracts/clauses/{uid('8.5')}/review", "outsider",
                                   org=OTHER_ORG, project=OTHER_PROJECT)).status_code in (403, 404)
            for route, payload in (
                ("/contracts/clauses/merge", {"clause_uids": [uid("8.5"), uid("9.1")], "reason": REASON}),
                ("/contracts/clauses/boundary", {"source_uid": uid("8.5"), "target_uid": uid("9.1"),
                                                 "take": "end", "split_at": 5, "reason": REASON}),
                (f"/contracts/clauses/{uid('8.5')}/split", {"split_at": 5, "reason": REASON,
                                                              "expected_revision": 0}),
                (f"/contracts/{DOC}/clauses", {"clause_no": "1", "text": "x", "page_start": 2, "reason": REASON}),
            ):
                assert (await env.call("POST", route, "reader", json=payload)).status_code == 403, route
                assert (await env.call("POST", route, "outsider", json=payload, org=OTHER_ORG,
                                       project=OTHER_PROJECT)).status_code in (403, 404), route

            # An editor of the project corrects; reviewing is a Super Admin's.
            assert (await env.call("POST", path, "editor", json=body)).status_code == 200
            for decision in ("verify", "authorise", "verify_and_authorise", "withhold", "supersede",
                             "require_correction"):
                refused = await env.review("8.5", decision, name="editor")
                assert refused.status_code == 403, decision
                assert "Super Admin" in refused.json()["detail"]
            quick = await env.call("PATCH", f"/contracts/clauses/{uid('8.5')}", "editor",
                                   json={"mark_verified": True})
            assert quick.status_code == 403
            assert (await env.row("8.5"))["is_authorised_for_ai"] is False
            assert await env.db.contract_clauses.count_documents({"record_revision": {"$gt": 1}}) == 0

    _run(scenario)


def test_a_clause_of_another_project_cannot_be_reached_by_its_identifier(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            other = uid("8.5", SECOND_DOC)
            body = {"reason": REASON, "expected_revision": 0, "text": CORRECTED}
            # The editor belongs to both projects, and has PROJECT selected.
            for name in ("editor", "superadmin"):
                held = await env.call("POST", f"/contracts/clauses/{other}/corrections", name, json=body)
                assert held.status_code in (403, 404), (name, held.status_code)
                assert (await env.call("GET", f"/contracts/clauses/{other}/review", name)).status_code in (403, 404)
                assert (await env.call("GET", f"/contracts/clauses/{other}/history", name)).status_code in (403, 404)
            # A member of PROJECT only, selecting the other project.
            reach = await env.call("POST", f"/contracts/clauses/{other}/corrections", "second", json=body,
                                   project=SECOND_PROJECT)
            assert reach.status_code in (403, 404)
            assert (await env.row("8.5", SECOND_DOC))["text"] == WORDING["8.5"]
            # With that project selected, its own member reaches it; the first project's clause is then out of reach.
            own = await env.call("POST", f"/contracts/clauses/{other}/corrections", "editor", json=body,
                                 project=SECOND_PROJECT)
            assert own.status_code == 200, own.text
            crossed = await env.call("POST", f"/contracts/clauses/{uid('8.5')}/corrections", "editor", json=body,
                                     project=SECOND_PROJECT)
            assert crossed.status_code in (403, 404)
            assert (await env.row("8.5"))["text"] == WORDING["8.5"]
            missing = await env.call("POST", "/contracts/clauses/nope/corrections", json=body)
            assert missing.status_code == 404

    _run(scenario)


# --------------------------------------------------------------------------- #
# The review screen's data
# --------------------------------------------------------------------------- #
def test_the_review_view_sets_the_record_beside_its_source_pages_amendments_and_history(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.confirm_structure()
            profile = await env.call("PUT", "/contract-structure/precedence-profile", "superadmin", json={
                "contract_id": "primary", "source_reference": "GCC Sub-Clause 1.5, Volume 2, page 2",
                "entries": [
                    {"label": "(a)", "name": "Contract Agreement", "document_classes": []},
                    {"label": "(k)", "name": "Special Conditions of Contract",
                     "document_classes": ["special_conditions"]},
                    {"label": "(l)", "name": "General Conditions of Contract",
                     "document_classes": ["general_conditions"]},
                ],
                "discipline_rules": [
                    {"discipline": "civil", "special_conditions_part": "1", "description": "civil works"},
                    {"discipline": "e&m", "special_conditions_part": "2", "description": "E&M works"},
                ],
                "confirmed": True, "reason": REASON})
            assert profile.status_code == 200, profile.text
            await env.correct("8.5", text=CORRECTED)

            view = await env.call("GET", f"/contracts/clauses/{uid('8.5')}/review", "reader")
            assert view.status_code == 200, view.text
            body = view.json()
            assert body["clause"]["text"] == CORRECTED and body["review_state"] == "corrected_awaiting_verification"
            assert body["original_extraction"]["text"] == WORDING["8.5"]
            assert [p["page_number"] for p in body["source_pages"]] == [2]
            assert body["source_pages"][0]["text"] == PAGES[2]
            assert body["document"]["page_count"] == 6 and body["document"]["title"] == "Volume 2"
            assert body["next_clause"]["clause_no"] == "9.1" and body["previous_clause"] is None
            assert body["precedence"]["this_clause_stands_at"] == {
                "rank": 3, "label": "(l)", "name": "General Conditions of Contract"}
            assert body["precedence"]["problem"] is None
            # One answer per part; the parts are never joined.
            parts = {e["special_conditions_part"]: e for e in body["effective_by_part"]}
            assert set(parts) == {"1", "2"}
            assert parts["1"]["status"] == "partially_modified" and parts["1"]["disciplines"] == ["civil"]
            assert parts["2"]["status"] == "substituted" and parts["2"]["disciplines"] == ["e&m"]
            assert parts["1"]["general_conditions_wording_applies"] is True
            assert parts["2"]["general_conditions_wording_applies"] is False
            assert all("has not been verified" in " ".join(e["review_reasons"]) for e in parts.values())
            assert sorted((a["special_conditions_part"], a["item_no"]) for a in body["amendments"]) == [
                ("1", "2"), ("2", "1")]
            assert [h["action"] for h in body["history"]] == ["corrected"]
            assert body["permissions"] == {"can_correct": False, "can_review": False}
            editor = await env.call("GET", f"/contracts/clauses/{uid('8.5')}/review", "editor")
            assert editor.json()["permissions"] == {"can_correct": True, "can_review": False}

            listed = await env.call("GET", f"/contracts/{DOC}/clauses", "reader")
            row = next(r for r in listed.json()["clauses"] if r["clause_uid"] == uid("8.5"))
            assert row["review_state"] == "corrected_awaiting_verification" and row["record_revision"] == 1
            text = await env.call("GET", f"/contracts/{DOC}/page-text", "reader", params={"start": 4, "end": 6})
            assert [p["page_number"] for p in text.json()["pages"]] == [4, 5, 6]

    _run(scenario)


# --------------------------------------------------------------------------- #
# Special Conditions amendment classification
# --------------------------------------------------------------------------- #
def _item(part: str, number: str) -> str:
    return f"{DOC}:scc:{part}:{number}"


def test_a_special_conditions_provision_is_classified_against_the_exact_wording_it_affects(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.confirm_structure()
            items = {i["modification_id"]: i async for i in env.db.contract_clause_modifications.find({})}
            # The reader proposes; nothing is classified or verified until a person says so.
            assert items[_item("1", "2")]["proposed_classification"] == "partial_modification"
            assert items[_item("2", "1")]["proposed_classification"] == "full_substitution"
            assert items[_item("1", "3")]["proposed_classification"] == "applicability_requires_review"
            assert all(i["amendment_classification"] is None and not i["verified"] for i in items.values())

            def classify(modification_id: str, classification: str, name: str = "superadmin", **extra: Any):
                return env.call("POST", "/contract-structure/items/classify", name, json={
                    "modification_id": modification_id, "classification": classification, "reason": REASON,
                    "expected_revision": extra.pop("expected_revision", 0), **extra})

            whole = [{"base_clause_no": "8.5", "scope": "clause"}]
            # A whole clause is not taken as replaced without the provision's own words.
            assumed = await classify(_item("1", "2"), "full_substitution", targets=whole)
            assert assumed.status_code == 409 and "expressly" in assumed.json()["detail"]
            invented = await classify(_item("1", "2"), "full_substitution", targets=whole,
                                      express_basis="Clause 8.5 is replaced in its entirety")
            assert invented.status_code == 409 and "not in this provision" in invented.json()["detail"]
            part_only = await classify(_item("1", "2"), "full_substitution",
                                       targets=[{"base_clause_no": "8.5", "scope": "paragraph",
                                                 "locator": "first paragraph"}],
                                       express_basis="First paragraph of Clause 8.5 of GCC is replaced")
            assert part_only.status_code == 409 and "partial modification" in part_only.json()["detail"]
            vague = await classify(_item("1", "2"), "partial_modification",
                                   targets=[{"base_clause_no": "8.5", "scope": "paragraph"}])
            assert vague.status_code == 409 and "which paragraph" in vague.json()["detail"]
            assert (await env.call("POST", "/contract-structure/items/classify", "editor", json={
                "modification_id": _item("1", "2"), "classification": "supplement", "reason": REASON,
                "expected_revision": 0, "targets": whole})).status_code == 409
            assert (await classify(_item("1", "2"), "rewrites", targets=whole)).status_code == 409
            assert await env.db.contract_clause_modifications.count_documents({"verified": True}) == 0

            # Part 1: the first paragraph only, quoted.
            partial = await classify(
                _item("1", "2"), "partial_modification", disciplines=["Civil"],
                targets=[{"base_clause_no": "8.5", "scope": "paragraph", "locator": "first paragraph",
                          "affected_text": WORDING["8.5"]}],
                effective_text="The Contractor shall pay 0.05 percent per day.")
            assert partial.status_code == 200, partial.text
            body = partial.json()
            assert body["amendment_classification"] == "partial_modification" and body["verified"] is True
            assert body["effect"] == "partially_modifies" and body["disciplines"] == ["civil"]
            assert body["targets"][0]["locator"] == "first paragraph" and body["record_revision"] == 1
            assert body["verified_by"] == "user-superadmin"

            # Part 2: the whole clause, on the provision's own words.
            full = await classify(_item("2", "1"), "full_substitution", targets=whole,
                                  express_basis="GCC clause is replaced with", disciplines=["e&m"],
                                  effective_text="The Contractor shall pay 0.1 percent per week.")
            assert full.status_code == 200, full.text
            deleted = await classify(_item("2", "2"), "deletion",
                                     targets=[{"base_clause_no": "9.1", "scope": "clause"}],
                                     express_basis="GCC clause 9.1 stands deleted")
            assert deleted.status_code == 200, deleted.text
            # Not decided: recorded as needing a contractual reading, never verified.
            open_item = await classify(_item("1", "3"), "applicability_requires_review",
                                       targets=[{"base_clause_no": "9.1", "scope": "clause"}])
            assert open_item.status_code == 200
            assert open_item.json()["verified"] is False and open_item.json()["requires_contractual_review"] is True
            independent = await classify(_item("1", "3"), "new_independent_provision", expected_revision=1,
                                         targets=[{"base_clause_no": "9.1", "scope": "clause"}])
            assert independent.status_code == 409

            # A stale classification is refused.
            stale = await classify(_item("1", "2"), "supplement", targets=whole, expected_revision=0)
            assert stale.status_code == 409 and stale.headers["X-Current-Revision"] == "1"

            # The clause view: each part's amendment and wording apart, with the GCC wording.
            view = (await env.call("GET", f"/contracts/clauses/{uid('8.5')}/review", "reader")).json()
            assert view["clause"]["text"] == WORDING["8.5"]
            by_part = {a["special_conditions_part"]: a for a in view["amendments"]}
            assert by_part["1"]["text"] != by_part["2"]["text"]
            assert by_part["1"]["amendment_classification"] == "partial_modification"
            assert by_part["2"]["amendment_classification"] == "full_substitution"
            effective = {e["special_conditions_part"]: e for e in view["effective_by_part"]}
            assert effective["1"]["effective_wording"] == "The Contractor shall pay 0.05 percent per day."
            assert effective["2"]["effective_wording"] == "The Contractor shall pay 0.1 percent per week."
            assert effective["1"]["status"] == "partially_modified" and effective["1"]["review_reasons"] == []
            assert effective["2"]["status"] == "substituted" and effective["2"]["items"] == ["1"]
            nine = (await env.call("GET", f"/contracts/clauses/{uid('9.1')}/review", "reader")).json()
            nine_parts = {e["special_conditions_part"]: e for e in nine["effective_by_part"]}
            assert nine_parts["2"]["status"] == "deleted"
            assert nine_parts["1"]["status"] == "needs_review" and nine_parts["1"]["review_reasons"]

            history = await env.call("GET", "/contract-structure/items/history", "reader",
                                     params={"modification_id": _item("1", "2")})
            assert [h["action"] for h in history.json()["history"]] == ["classified"]
            assert history.json()["history"][0]["actor_id"] == "user-superadmin"

    _run(scenario)


def test_a_corrected_or_added_provision_survives_reconfirmation_and_loses_its_verification(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.confirm_structure()
            verify = await env.call("POST", "/contract-structure/items/classify", "superadmin", json={
                "modification_id": _item("2", "2"), "classification": "deletion", "reason": REASON,
                "expected_revision": 0, "express_basis": "stands deleted",
                "targets": [{"base_clause_no": "9.1", "scope": "clause"}]})
            assert verify.status_code == 200 and verify.json()["verified"] is True

            fixed = "GCC clause 9.1 stands deleted and replaced by Schedule 3."
            corrected = await env.call("POST", "/contract-structure/items/correct", "editor", json={
                "modification_id": _item("2", "2"), "reason": REASON, "expected_revision": 1, "text": fixed})
            assert corrected.status_code == 200, corrected.text
            item = await env.db.contract_clause_modifications.find_one({"modification_id": _item("2", "2")})
            assert item["text"] == fixed and item["verified"] is False and item["verified_by"] is None
            assert item["original_extraction"]["text"].endswith("stands deleted.")
            assert item["corrected_by_person"] is True and item["record_revision"] == 2
            reader = await env.call("POST", "/contract-structure/items/correct", "reader", json={
                "modification_id": _item("2", "2"), "reason": REASON, "expected_revision": 2, "title": "x"})
            assert reader.status_code == 403
            outsider = await env.call("POST", "/contract-structure/items/correct", "outsider", json={
                "modification_id": _item("2", "2"), "reason": REASON, "expected_revision": 2, "title": "x"},
                org=OTHER_ORG, project=OTHER_PROJECT)
            assert outsider.status_code in (403, 404)

            # An item the reader did not find, added from the printed page.
            added = await env.call("POST", f"/contracts/{DOC}/structure/items", "editor", json={
                "special_conditions_part": "1", "item_no": "4", "title": "Clause 14.1 Indemnity",
                "text": "The Contractor shall indemnify the Employer.", "page_start": 4, "reason": REASON})
            assert added.status_code == 201, added.text
            assert added.json()["verified"] is False and added.json()["origin"] == "added_by_person"
            twice = await env.call("POST", f"/contracts/{DOC}/structure/items", "editor", json={
                "special_conditions_part": "1", "item_no": "4", "title": "", "text": "x", "page_start": 4,
                "reason": REASON})
            assert twice.status_code == 409
            wrong_page = await env.call("POST", f"/contracts/{DOC}/structure/items", "editor", json={
                "special_conditions_part": "1", "item_no": "5", "title": "", "text": "x", "page_start": 6,
                "reason": REASON})
            assert wrong_page.status_code == 409 and "outside that part" in wrong_page.json()["detail"]

            await env.confirm_structure()
            kept = await env.db.contract_clause_modifications.find_one({"modification_id": _item("2", "2")})
            assert kept["text"] == fixed and kept["record_revision"] == 2
            assert await env.db.contract_clause_modifications.find_one({"modification_id": _item("1", "4")})
            actions = [h["action"] async for h in env.db.contract_clause_revisions.find(
                {"resource_id": _item("2", "2")}).sort("revision", 1)]
            assert actions == ["classified", "corrected"]

    _run(scenario)


def test_a_misprint_is_noted_not_corrected_and_a_lost_character_can_be_restored(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            noted = await env.correct("8.5", source_note="Printed 'R = Cost Coefficient of Cement'; kept as printed.")
            assert noted.status_code == 200, noted.text
            row = await env.row("8.5")
            # The note changes no wording, so the review stands.
            assert row["source_note"].startswith("Printed") and row["is_authorised_for_ai"] is True
            assert row["text"] == WORDING["8.5"]

            restored = WORDING["8.5"] + " P = 0.85 \u00d7 R \uf0b4 Q"
            fixed = await env.correct("8.5", text=restored)
            assert fixed.status_code == 200, fixed.text
            row = await env.row("8.5")
            assert row["text"] == restored and row["is_authorised_for_ai"] is False
            assert row["original_extraction"]["text"] == WORDING["8.5"]

    _run(scenario)


def test_an_item_holding_two_provisions_is_split_without_losing_a_word(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.confirm_structure()
            before = await env.db.contract_clause_modifications.find_one({"modification_id": _item("2", "2")})
            text = before["text"]
            at = len(text) // 2
            while text[at] != " ":
                at += 1
            payload = {"modification_id": _item("2", "2"), "split_at": at, "new_item_no": "2(b)",
                       "new_title": "Sub-Clause 13.3.4", "reason": REASON, "expected_revision": 0}
            reader = await env.call("POST", "/contract-structure/items/split", "reader", json=payload)
            assert reader.status_code == 403
            done = await env.call("POST", "/contract-structure/items/split", "editor", json=payload)
            assert done.status_code == 200, done.text
            first = await env.db.contract_clause_modifications.find_one({"modification_id": _item("2", "2")})
            second = await env.db.contract_clause_modifications.find_one({"modification_id": _item("2", "2(b)")})
            assert (first["text"] + " " + second["text"]).split() == text.split()
            assert first["verified"] is False and second["verified"] is False
            assert first["original_extraction"]["text"] == text and second["split_from"] == _item("2", "2")
            assert second["amendment_classification"] is None
            # The review screen still loads, with the new label after its own number.
            screen = await env.call("GET", f"/contracts/{DOC}/structure", "reader")
            assert screen.status_code == 200, screen.text
            assert [item["item_no"] for item in screen.json()["special_condition_items"]
                    if item["special_conditions_part"] == "2"] == ["1", "2", "2(b)"]
            stale = await env.call("POST", "/contract-structure/items/split", "editor", json={
                **payload, "new_item_no": "2(c)", "split_at": 3})
            assert stale.status_code == 409
            again = await env.call("POST", "/contract-structure/items/split", "editor", json={
                **payload, "expected_revision": 1, "split_at": 3})
            assert again.status_code == 409 and "already has an item" in again.json()["detail"]

            # Each provision is then classified on its own; a note keeps a verification.
            classified = await env.call("POST", "/contract-structure/items/classify", "superadmin", json={
                "modification_id": _item("2", "2(b)"), "classification": "clarification", "reason": REASON,
                "expected_revision": 1, "targets": [{"base_clause_no": "9.1", "scope": "clause"}]})
            assert classified.status_code == 200 and classified.json()["verified"] is True
            noted = await env.call("POST", "/contract-structure/items/correct", "editor", json={
                "modification_id": _item("2", "2(b)"), "reason": REASON, "expected_revision": 2,
                "source_note": "Heading not printed; number given by the reviewer."})
            assert noted.status_code == 200 and noted.json()["verified"] is True

            await env.confirm_structure()
            assert await env.db.contract_clause_modifications.find_one({"modification_id": _item("2", "2(b)")})
            kept = await env.db.contract_clause_modifications.find_one({"modification_id": _item("2", "2")})
            assert kept["text"] == first["text"]

    _run(scenario)
