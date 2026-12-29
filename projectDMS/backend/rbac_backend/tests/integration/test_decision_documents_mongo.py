"""Decision documents on a real database, through the real routes and policy chain.

Real HTTP, real JWT, real Mongo; no dependency is overridden. What it pins:

* an award, judgment, order or settlement is classified only by a Super Admin
  or an Organisation Admin of the organisation; an Engineer's determination
  also by a Project Admin; a staff allocation and an ordinary member classify
  nothing, and an administrator of another organisation does not reach the
  project at all;
* classifying changes nothing in the document record, makes nothing reliable,
  and writes one history row and one audit event;
* the source is verified by a different person, never by the classifier, and
  not when the stored file has changed since; only then may findings read from
  the document be relied on;
* the same document, the same file content, or the same authority, reference
  and date are refused a second time; a document of another project is
  answered as not held;
* a later order is recorded only once its own source is verified; a stay takes
  the decision out of reliance and lifting the stay brings it back, with both
  steps kept in the history;
* whether a decision is interim or final, and binding, is recorded as the
  document states it, at classification or later with a reason, apart from
  what later decisions did to it; a superseded decision is not relied on;
* a withdrawn classification is kept with its history and leaves the list,
  and the document can then be classified again;
* nothing of another project is listed or opened;
* a file declared as a decision document at the ordinary upload is refused
  before it is stored when the uploader's role may not classify that kind or
  the particulars are incomplete or already recorded; an accepted declaration
  is recorded unverified, by the uploader, and establishes nothing; the same
  file is not taken twice; an upload that declares nothing is unchanged;
* a letter the system noticed as a potential Engineer's determination is
  listed as a proposal with the wording that raised it, classifies nothing,
  is confirmed only by a role that may classify a determination and is then
  an unverified classification, or is dismissed with a reason and kept.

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
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, OTHER_ORG = "org-decision-a", "org-decision-b"
PROJECT, OTHER_PROJECT = "proj-decision-a1", "proj-decision-b1"
AWARD_DOC, ORDER_DOC, DETERMINATION_DOC, COPY_DOC, ELSEWHERE_DOC = (str(ObjectId()) for _ in range(5))
MEMBER_ROLE, STAFF_ROLE = ObjectId(), ObjectId()
STAFF_PERMISSIONS = ["dms.document.view", "dms.document.update"]
REASON = "Signed award received from the tribunal secretary"
CHECKED = "Compared page by page with the certified copy"
BASE = "/decision-documents"

AWARD = {
    "document_id": AWARD_DOC,
    "kind": "arbitral_award",
    "issuing_authority": "Arbitral Tribunal (Justice A, Mr B, Mr C)",
    "case_reference": "ARB/2025/114",
    "parties": ["Contractor JV", "Metro Rail Corporation"],
    "decision_date": "2026-03-14",
    "reason": REASON,
}
ORDER = {
    "document_id": ORDER_DOC,
    "kind": "court_order",
    "issuing_authority": "High Court, Commercial Division",
    "case_reference": "O.M.P. (COMM) 77/2026",
    "parties": ["Metro Rail Corporation", "Contractor JV"],
    "decision_date": "2026-06-02",
    "reason": "Certified copy of the order on the stay application",
}
DETERMINATION = {
    "document_id": DETERMINATION_DOC,
    "kind": "engineers_determination",
    "issuing_authority": "The Engineer",
    "case_reference": "ENG/DET/031",
    "parties": ["Contractor JV", "Metro Rail Corporation"],
    "decision_date": "2025-11-20",
    "reason": "Issued under the determinations clause, signed by the Engineer",
}


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


def _document(document_id: str, sha256: str, **extra: Any) -> Dict[str, Any]:
    return {"_id": ObjectId(document_id), "organization_id": ORG, "project_id": PROJECT, "uploadType": "received",
            "subject": f"Document {sha256}", "processing_status": "metadata_extracted", "sha256": sha256, **extra}


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_many([
        {"_id": MEMBER_ROLE, "name": "Document Reader", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now, "permissions": ["dms.document.view"]},
        {"_id": STAFF_ROLE, "name": "Contract Expert", "scope": "system", "is_active": True, "is_system": False,
         "created_at": now, "updated_at": now, "permissions": STAFF_PERMISSIONS},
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
        *[{"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
           "account_type": "client_user", "roles": [role], "organization_id": org, "organizations": [org],
           "projects": [project]}
          for name, role, org, project in (
              ("orgadmin", "orgadmin", ORG, PROJECT), ("orgadmin2", "orgadmin", ORG, PROJECT),
              ("projectadmin", "projectadmin", ORG, PROJECT), ("projectadmin2", "projectadmin", ORG, PROJECT),
              ("member", str(MEMBER_ROLE), ORG, PROJECT),
              ("otherorgadmin", "orgadmin", OTHER_ORG, OTHER_PROJECT))],
        {"_id": "user-staff", "email": "staff@example.com", "username": "staff", "disabled": False,
         "account_type": "contraclaim_staff", "roles": [str(STAFF_ROLE)], "organization_id": None,
         "organizations": [], "projects": []},
    ])
    await db.expert_allocations.insert_one(
        {"_id": "alloc-staff", "expert_user_id": "user-staff", "status": "active", "organization_id": ORG,
         "project_id": PROJECT, "assignment_role": "reviewer", "permissions_granted": STAFF_PERMISSIONS})
    await db.documents.insert_many([
        _document(AWARD_DOC, "sha-award"),
        _document(ORDER_DOC, "sha-order"),
        _document(DETERMINATION_DOC, "sha-determination"),
        _document(COPY_DOC, "sha-award"),  # the same file, uploaded a second time
        _document(ELSEWHERE_DOC, "sha-elsewhere", organization_id=OTHER_ORG, project_id=OTHER_PROJECT),
    ])


def _token(name: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{name}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient, tmp: Optional[Path] = None) -> None:
        self.db, self._client, self.tmp = db, client, tmp

    async def call(self, method: str, path: str, name: Optional[str] = "orgadmin", *, json: Any = None,
                   org: str = ORG, project: str = PROJECT, params: Any = None) -> httpx.Response:
        headers = {"X-Org-Id": org, "X-Proj-Id": project}
        if name:
            headers["Authorization"] = f"Bearer {_token(name)}"
        return await self._client.request(method, f"/api{path}", headers=headers, json=json, params=params)

    async def upload(self, name: str, text: str, letter_no: str, **declared: Any) -> httpx.Response:
        from rbac_backend.tests.fixtures.pdf_builders import build_text_pdf

        path = build_text_pdf(self.tmp / f"{uuid.uuid4().hex[:8]}.pdf", pages=1, text=text)
        form: Dict[str, Any] = {"organization_id": ORG, "project_id": PROJECT, "uploadType": "incoming",
                                "letterNo": letter_no, "date": "2026-03-20", "subject": text[:40],
                                "ocrEnabled": "0", **declared}
        return await self._client.post(
            "/api/documents", files={"file": (f"{letter_no}.pdf", path.read_bytes(), "application/pdf")}, data=form,
            headers={"X-Org-Id": ORG, "X-Proj-Id": PROJECT, "Authorization": f"Bearer {_token(name)}"})

    async def classified(self, body: Dict[str, Any], name: str = "orgadmin") -> Dict[str, Any]:
        made = await self.call("POST", BASE, name, json=body)
        assert made.status_code == 201, made.text
        return made.json()

    async def verified(self, body: Dict[str, Any], by: str = "orgadmin2") -> Dict[str, Any]:
        made = await self.classified(body)
        done = await self.call("POST", f"{BASE}/{made['decision_id']}/verify-source", by,
                               json={"method": "certified_copy", "note": CHECKED})
        assert done.status_code == 200, done.text
        return done.json()

    async def actions(self, decision_id: str) -> list:
        rows = self.db.decision_document_history.find({"decision_id": decision_id}).sort("at", 1)
        return [row["action"] async for row in rows]


@asynccontextmanager
async def _env(monkeypatch, tmp_path: Optional[Path] = None, extra_routers: tuple = ()) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.core.config import settings
    from rbac_backend.routers import decision_documents, documents

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"decision_documents_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    app = FastAPI()
    app.include_router(decision_documents.router, prefix="/api")
    for router in extra_routers:
        app.include_router(router, prefix="/api")
    if tmp_path is not None:
        # The ordinary upload, writing to a folder of this test and scanning nothing.
        uploads = tmp_path / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(settings, "SECURE_UPLOADS_DIR", str(uploads))
        monkeypatch.setattr(settings, "ANTIVIRUS_ENABLED", False)
        app.include_router(documents.router, prefix="/api")
    assert not app.dependency_overrides
    try:
        await _seed(db)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(db, client, tmp_path)
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


def _run(scenario) -> Any:
    return asyncio.run(scenario())


def test_who_may_classify_depends_on_the_kind_of_decision(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            # An award: not a Project Admin, not a staff allocation, not an ordinary member.
            for name in ("projectadmin", "staff", "member"):
                refused = await env.call("POST", BASE, name, json=AWARD)
                assert refused.status_code == 403, (name, refused.text)
            # An administrator of another organisation does not reach the project,
            # under this selection or their own.
            outside = await env.call("POST", BASE, "otherorgadmin", json=AWARD)
            assert outside.status_code in (403, 404), outside.text
            own = await env.call("POST", BASE, "otherorgadmin", json=AWARD, org=OTHER_ORG, project=OTHER_PROJECT)
            assert own.status_code == 404, own.text
            assert await env.db.decision_documents.count_documents({}) == 0
            assert (await env.call("POST", BASE, None, json=AWARD)).status_code == 401

            award = await env.classified(AWARD, "orgadmin")
            assert award["classified_by"] == "user-orgadmin" and award["classified_by_role"] == "organisation_admin"
            order = await env.classified(ORDER, "superadmin")
            assert order["classified_by_role"] == "super_admin"

            # An Engineer's determination: a Project Admin may, a staff allocation and a member still may not.
            for name in ("staff", "member"):
                assert (await env.call("POST", BASE, name, json=DETERMINATION)).status_code == 403
            determination = await env.classified(DETERMINATION, "projectadmin")
            assert determination["classified_by_role"] == "project_admin"
            assert determination["kind_label"]

    _run(scenario)


def test_classifying_establishes_nothing_and_is_recorded(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            before = await env.db.documents.find_one({"_id": ObjectId(AWARD_DOC)})
            award = await env.classified(AWARD)
            assert award["status"] == "classified_unverified" and award["legal_status"] == "in_force"
            assert award["reliance_eligible"] is False and award["source_verification"] is None
            assert award["document_sha256"] == "sha-award"

            # The document record is untouched: classification is its own record.
            assert await env.db.documents.find_one({"_id": ObjectId(AWARD_DOC)}) == before
            stored = await env.db.decision_documents.find_one({"decision_id": award["decision_id"]})
            assert stored["organization_id"] == ORG and stored["project_id"] == PROJECT
            assert await env.actions(award["decision_id"]) == ["classified"]
            audit = await env.db.audit_events.find_one({"action": "decision_document.classified"})
            assert audit and str(audit.get("resource_id")) == award["decision_id"]
            assert str(audit.get("actor_id")) == "user-orgadmin"

            # A body that names no authority, one party, or a date to come is refused.
            for change in ({"issuing_authority": ""}, {"parties": ["Contractor JV"]}, {"decision_date": "2999-01-01"},
                           {"kind": "established_fact"}, {"reason": "short"}):
                bad = await env.call("POST", BASE, json={**ORDER, **change})
                assert bad.status_code == 422, (change, bad.text)
            assert await env.db.decision_documents.count_documents({}) == 1

    _run(scenario)


def test_the_source_is_verified_by_a_different_person_and_only_then_relied_on(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.classified(AWARD)
            url = f"{BASE}/{award['decision_id']}/verify-source"
            body = {"method": "certified_copy", "note": CHECKED}

            own = await env.call("POST", url, "orgadmin", json=body)
            assert own.status_code == 403 and "different person" in own.json()["detail"], own.text
            for name in ("projectadmin", "staff", "member"):
                assert (await env.call("POST", url, name, json=body)).status_code == 403, name
            assert (await env.call("POST", url, "orgadmin2", json={**body, "method": "trust_me"})).status_code == 422
            assert (await env.call("GET", f"{BASE}/{award['decision_id']}")).json()["reliance_eligible"] is False

            # The stored file changed after classification: not the file that was classified.
            await env.db.documents.update_one({"_id": ObjectId(AWARD_DOC)}, {"$set": {"sha256": "sha-replaced"}})
            changed = await env.call("POST", url, "orgadmin2", json=body)
            assert changed.status_code == 409 and "changed" in changed.json()["detail"], changed.text
            await env.db.documents.update_one({"_id": ObjectId(AWARD_DOC)}, {"$set": {"sha256": "sha-award"}})

            done = await env.call("POST", url, "orgadmin2", json=body)
            assert done.status_code == 200, done.text
            view = done.json()
            assert view["status"] == "source_verified" and view["reliance_eligible"] is True
            assert view["source_verification"]["verified_by"] == "user-orgadmin2"
            assert view["source_verification"]["method"] == "certified_copy"
            assert (await env.call("POST", url, "superadmin", json=body)).status_code == 409
            assert await env.actions(award["decision_id"]) == ["classified", "source_verified"]

            # A determination classified by one Project Admin is verified by another.
            determination = await env.classified(DETERMINATION, "projectadmin")
            url = f"{BASE}/{determination['decision_id']}/verify-source"
            assert (await env.call("POST", url, "projectadmin", json=body)).status_code == 403
            second = await env.call("POST", url, "projectadmin2", json=body)
            assert second.status_code == 200 and second.json()["reliance_eligible"] is True, second.text

    _run(scenario)


def test_a_decision_is_not_recorded_twice_and_never_from_another_project(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.classified(AWARD)
            again = await env.call("POST", BASE, "superadmin", json={**AWARD, "kind": "court_judgment"})
            assert again.status_code == 409 and "already classified" in again.json()["detail"], again.text
            copy = await env.call("POST", BASE, json={**ORDER, "document_id": COPY_DOC})
            assert copy.status_code == 409 and "same content" in copy.json()["detail"], copy.text
            same = await env.call("POST", BASE, json={
                **AWARD, "document_id": ORDER_DOC, "case_reference": "  arb/2025/114 ",
                "issuing_authority": "ARBITRAL TRIBUNAL (Justice A, Mr B, Mr C)"})
            assert same.status_code == 409 and "already recorded" in same.json()["detail"], same.text

            for document_id in (ELSEWHERE_DOC, str(ObjectId())):
                absent = await env.call("POST", BASE, json={**ORDER, "document_id": document_id})
                assert absent.status_code == 404, absent.text
            assert await env.db.decision_documents.count_documents({}) == 1

    _run(scenario)


def test_a_later_order_stays_a_decision_and_lifting_it_restores_reliance(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.verified(AWARD)
            order = await env.classified(ORDER)
            url = f"{BASE}/{award['decision_id']}/subsequent"
            stay = {"by_decision_id": order["decision_id"], "effect": "stayed",
                    "note": "Operation of the award stayed, paragraph 12 of the order"}

            unverified = await env.call("POST", url, json=stay)
            assert unverified.status_code == 409 and "verified" in unverified.json()["detail"], unverified.text
            done = await env.call("POST", f"{BASE}/{order['decision_id']}/verify-source", "orgadmin2",
                                  json={"method": "court_or_tribunal_registry", "note": CHECKED})
            assert done.status_code == 200, done.text

            assert (await env.call("POST", url, "projectadmin", json=stay)).status_code == 403
            itself = await env.call("POST", url, json={**stay, "by_decision_id": award["decision_id"]})
            assert itself.status_code == 422, itself.text
            # The order is the later one: it cannot be affected by the earlier award.
            backwards = await env.call("POST", f"{BASE}/{order['decision_id']}/subsequent",
                                       json={**stay, "by_decision_id": award["decision_id"]})
            assert backwards.status_code == 422, backwards.text

            stayed = await env.call("POST", url, json=stay)
            assert stayed.status_code == 200, stayed.text
            assert stayed.json()["legal_status"] == "stayed" and stayed.json()["reliance_eligible"] is False
            assert stayed.json()["status"] == "source_verified"

            lifted = await env.call("POST", url, "superadmin", json={**stay, "effect": "stay_lifted"})
            assert lifted.status_code == 200, lifted.text
            assert lifted.json()["legal_status"] == "in_force" and lifted.json()["reliance_eligible"] is True
            assert [row["effect"] for row in lifted.json()["subsequent"]] == ["stayed", "stay_lifted"]

            view = (await env.call("GET", f"{BASE}/{award['decision_id']}", "member")).json()
            assert [row["action"] for row in view["history"]] == [
                "classified", "source_verified", "subsequent_stayed", "subsequent_stay_lifted"]

    _run(scenario)


def test_a_withdrawn_classification_is_kept_and_the_document_can_be_classified_again(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.verified(AWARD)
            url = f"{BASE}/{award['decision_id']}/withdraw"
            body = {"reason": "This is the draft award, not the signed one"}
            for name in ("projectadmin", "staff", "member"):
                assert (await env.call("POST", url, name, json=body)).status_code == 403, name

            gone = await env.call("POST", url, "superadmin", json=body)
            assert gone.status_code == 200, gone.text
            assert gone.json()["status"] == "withdrawn" and gone.json()["reliance_eligible"] is False
            assert (await env.call("POST", url, "superadmin", json=body)).status_code == 409

            assert (await env.call("GET", BASE)).json() == []
            kept = (await env.call("GET", BASE, params={"include_withdrawn": "true"})).json()
            assert [row["decision_id"] for row in kept] == [award["decision_id"]]
            assert await env.actions(award["decision_id"]) == ["classified", "source_verified", "withdrawn"]

            again = await env.classified(AWARD, "superadmin")
            assert again["decision_id"] != award["decision_id"] and again["status"] == "classified_unverified"
            assert await env.db.decision_documents.count_documents({}) == 2

    _run(scenario)


def test_nothing_of_another_project_is_listed_or_opened(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.verified(AWARD)
            listed = await env.call("GET", BASE, "member")
            assert listed.status_code == 200 and [row["decision_id"] for row in listed.json()] == [award["decision_id"]]
            assert (await env.call("GET", BASE, "staff")).status_code == 200

            there = {"org": OTHER_ORG, "project": OTHER_PROJECT}
            assert (await env.call("GET", BASE, "otherorgadmin", **there)).json() == []
            assert (await env.call("GET", f"{BASE}/{award['decision_id']}", "otherorgadmin", **there)).status_code == 404
            assert (await env.call("GET", f"{BASE}/{award['decision_id']}", "superadmin", **there)).status_code == 404
            for path in (BASE, f"{BASE}/{award['decision_id']}"):
                crossed = await env.call("GET", path, "otherorgadmin")
                assert crossed.status_code in (403, 404), crossed.text
            # A project must be named: a decision belongs to one project.
            unnamed = await env.call("GET", BASE, "superadmin", project="")
            assert unnamed.status_code in (400, 409, 422), unnamed.text

    _run(scenario)


DECLARED = {
    "decisionKind": "arbitral_award",
    "decisionAuthority": "Arbitral Tribunal (Justice D, sole arbitrator)",
    "decisionReference": "ARB/2026/009",
    "decisionParties": "Contractor JV; Metro Rail Corporation",
    "decisionDate": "2026-03-18",
    "decisionReason": "Signed award received from the tribunal secretary",
    "decisionFinality": "final",
    "decisionBinding": "binding",
}


def test_a_declaration_at_upload_is_checked_before_the_file_is_stored(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, tmp_path) as env:
            held = await env.db.documents.count_documents({})

            # Not this role, for an award; nothing is stored.
            refused = await env.upload("projectadmin", "Final award on claim 4", "AWD-1", **DECLARED)
            assert refused.status_code == 403 and "Organisation Admin" in refused.json()["detail"], refused.text
            # Particulars missing, a kind that does not exist, particulars without a kind.
            for change in ({"decisionAuthority": ""}, {"decisionParties": "Contractor JV"},
                           {"decisionDate": "18 March"}, {"decisionKind": "established_fact"},
                           {"decisionKind": ""}):
                bad = await env.upload("orgadmin", "Final award on claim 4", "AWD-1", **{**DECLARED, **change})
                assert bad.status_code == 422, (change, bad.text)
            assert await env.db.documents.count_documents({}) == held
            assert await env.db.decision_documents.count_documents({}) == 0
            assert not list((tmp_path / "uploads").rglob("*.pdf"))

            # Accepted: an ordinary incoming document, with an unverified classification by the uploader.
            made = await env.upload("orgadmin", "Final award on claim 4", "AWD-1", **DECLARED)
            assert made.status_code == 200, made.text
            document = made.json()
            note = document["decision_declaration"]
            assert document["uploadType"] == "incoming"
            assert note["kind"] == "arbitral_award" and note["status"] == "classified_unverified"
            record = (await env.call("GET", f"{BASE}/{note['decision_id']}")).json()
            assert record["document_id"] == document["_id"] and record["classified_by"] == "user-orgadmin"
            assert record["parties"] == ["Contractor JV", "Metro Rail Corporation"]
            assert record["finality"] == "final" and record["binding"] == "binding"
            assert record["reliance_eligible"] is False and record["document_sha256"]
            stored = await env.db.documents.find_one({"_id": ObjectId(document["_id"])})
            assert stored["decision_declaration"]["decision_id"] == note["decision_id"]
            # The uploader cannot verify their own declaration; a second administrator does.
            url = f"{BASE}/{note['decision_id']}/verify-source"
            body = {"method": "signed_original", "note": CHECKED}
            assert (await env.call("POST", url, "orgadmin", json=body)).status_code == 403
            assert (await env.call("POST", url, "orgadmin2", json=body)).json()["reliance_eligible"] is True

            # The same authority, reference and date again: refused before storing.
            held = await env.db.documents.count_documents({})
            again = await env.upload("orgadmin2", "Another copy of the award", "AWD-2", **DECLARED)
            assert again.status_code == 409, again.text
            assert await env.db.documents.count_documents({}) == held

            # A Project Admin declares an Engineer's determination.
            determination = await env.upload(
                "projectadmin", "Engineer's determination of claim 7", "DET-1",
                **{**DECLARED, "decisionKind": "engineers_determination", "decisionAuthority": "The Engineer",
                   "decisionReference": "ENG/DET/044"})
            assert determination.status_code == 200, determination.text
            assert determination.json()["decision_declaration"]["status"] == "classified_unverified"

    _run(scenario)


def test_an_upload_that_declares_nothing_is_an_ordinary_document(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, tmp_path) as env:
            plain = await env.upload("member", "Letter on access to site", "LTR-1")
            # A member without the upload permission is refused as before; an administrator uploads.
            assert plain.status_code == 403, plain.text
            plain = await env.upload("projectadmin", "Letter on access to site", "LTR-1")
            assert plain.status_code == 200, plain.text
            assert plain.json().get("decision_declaration") is None
            stored = await env.db.documents.find_one({"_id": ObjectId(plain.json()["_id"])})
            assert "decision_declaration" not in stored
            assert await env.db.decision_documents.count_documents({}) == 0

    _run(scenario)


def test_the_same_file_is_not_uploaded_twice_as_a_decision(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, tmp_path) as env:
            first = await env.upload("orgadmin", "Final award on claim 4", "AWD-1", **DECLARED)
            assert first.status_code == 200, first.text
            held = await env.db.documents.count_documents({})
            # The same file under another letter number and other particulars is
            # refused by the upload's own duplicate check; nothing is classified.
            second = await env.upload(
                "orgadmin2", "Final award on claim 4", "AWD-2",
                **{**DECLARED, "decisionReference": "ARB/2026/010", "decisionDate": "2026-03-19"})
            assert second.status_code == 409, second.text
            assert await env.db.documents.count_documents({}) == held
            assert await env.db.decision_documents.count_documents({}) == 1

    _run(scenario)


LETTER_DOC = str(ObjectId())
DETERMINATION_TEXT = (
    "Having consulted both Parties, the Engineer hereby determines that the Contractor is entitled to an "
    "extension of 21 days. This determination is made under Sub-Clause 3.5 of the Conditions of Contract."
)
PARTICULARS = {"issuing_authority": "The Engineer", "case_reference": "ENG/DET/052",
               "parties": ["Contractor JV", "Metro Rail Corporation"], "decision_date": "2026-02-11",
               "reason": "Issued under Sub-Clause 3.5 and signed by the Engineer"}
PROPOSALS = f"{BASE}/proposals"


async def _noticed(env: Env, document_id: str = LETTER_DOC) -> Dict[str, Any]:
    from rbac_backend.services.decision_proposals import propose_from_processing

    row = _document(document_id, f"sha-{document_id[-6:]}", subject="Claim No. 7", ocrText=DETERMINATION_TEXT,
                    processing_status="completed", lifecycle_state="active")
    await env.db.documents.insert_one(row)
    made = await propose_from_processing(env.db, document_id=document_id, document_data=row, metadata=None)
    assert made is not None and made["status"] == "proposed"
    return made


def test_a_noticed_determination_is_confirmed_by_an_administrator_and_stays_unverified(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            made = await _noticed(env)
            assert await env.db.decision_documents.count_documents({}) == 0
            audit = await env.db.audit_events.find_one({"action": "decision_document.proposed"})
            assert audit and audit.get("actor_id") is None

            listed = await env.call("GET", PROPOSALS, "member")
            assert listed.status_code == 200, listed.text
            assert [row["proposal_id"] for row in listed.json()] == [made["proposal_id"]]
            assert listed.json()[0]["signals"] and listed.json()[0]["clause_references"] == ["Sub-Clause 3.5"]
            there = {"org": OTHER_ORG, "project": OTHER_PROJECT}
            assert (await env.call("GET", PROPOSALS, "otherorgadmin", **there)).json() == []

            url = f"{PROPOSALS}/{made['proposal_id']}/confirm"
            for name in ("member", "staff"):
                assert (await env.call("POST", url, name, json=PARTICULARS)).status_code == 403, name
            assert (await env.call("POST", url, "otherorgadmin", json=PARTICULARS, **there)).status_code == 404
            assert (await env.call("POST", url, "projectadmin", json={**PARTICULARS, "parties": ["One"]})).status_code == 422
            assert await env.db.decision_documents.count_documents({}) == 0

            done = await env.call("POST", url, "projectadmin", json=PARTICULARS)
            assert done.status_code == 200, done.text
            decision, proposal = done.json()["decision"], done.json()["proposal"]
            assert proposal["status"] == "confirmed" and proposal["decided_by"] == "user-projectadmin"
            assert decision["kind"] == "engineers_determination" and decision["document_id"] == LETTER_DOC
            assert decision["status"] == "classified_unverified" and decision["reliance_eligible"] is False
            assert (await env.call("POST", url, "orgadmin", json=PARTICULARS)).status_code == 409
            assert (await env.call("GET", PROPOSALS)).json() == []

            verify = f"{BASE}/{decision['decision_id']}/verify-source"
            body = {"method": "signed_original", "note": CHECKED}
            assert (await env.call("POST", verify, "projectadmin", json=body)).status_code == 403
            assert (await env.call("POST", verify, "projectadmin2", json=body)).json()["reliance_eligible"] is True

    _run(scenario)


def test_a_dismissed_proposal_is_kept_and_not_raised_again(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.services.decision_proposals import propose_from_processing

            made = await _noticed(env)
            url = f"{PROPOSALS}/{made['proposal_id']}/dismiss"
            body = {"reason": "This is the covering letter, not the determination"}
            for name in ("member", "staff"):
                assert (await env.call("POST", url, name, json=body)).status_code == 403, name
            gone = await env.call("POST", url, "projectadmin", json=body)
            assert gone.status_code == 200 and gone.json()["status"] == "dismissed", gone.text
            assert (await env.call("POST", url, "orgadmin", json=body)).status_code == 409
            assert (await env.call("GET", PROPOSALS)).json() == []
            kept = (await env.call("GET", PROPOSALS, params={"include_decided": "true"})).json()
            assert [row["reason"] for row in kept] == [body["reason"]]

            row = await env.db.documents.find_one({"_id": ObjectId(LETTER_DOC)})
            assert await propose_from_processing(env.db, document_id=LETTER_DOC, document_data=row, metadata=None) is None
            assert await env.db.decision_document_proposals.count_documents({}) == 1
            assert await env.db.decision_documents.count_documents({}) == 0
            assert await env.db.audit_events.count_documents({"action": "decision_document.proposal_dismissed"}) == 1

    _run(scenario)


def test_interim_final_binding_and_superseded_are_recorded(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            interim = await env.verified({**AWARD, "finality": "interim"})
            assert interim["finality"] == "interim" and interim["binding"] == "not_stated"
            assert (await env.call("POST", BASE, json={**ORDER, "finality": "provisional"})).status_code == 422

            url = f"{BASE}/{interim['decision_id']}/character"
            body = {"finality": "interim", "binding": "binding", "reason": "Paragraph 41: binding until the final award"}
            for name in ("projectadmin", "staff", "member"):
                assert (await env.call("POST", url, name, json=body)).status_code == 403, name
            done = await env.call("POST", url, "orgadmin2", json=body)
            assert done.status_code == 200 and done.json()["binding"] == "binding", done.text
            assert (await env.call("POST", url, "orgadmin2", json=body)).status_code == 409

            final = await env.verified({**ORDER, "kind": "arbitral_award", "finality": "final", "binding": "binding"})
            replaced = await env.call(
                "POST", f"{BASE}/{interim['decision_id']}/subsequent",
                json={"by_decision_id": final["decision_id"], "effect": "superseded",
                      "note": "Final award paragraph 9 replaces the interim award"})
            assert replaced.status_code == 200, replaced.text
            view = replaced.json()
            assert view["legal_status"] == "superseded" and view["reliance_eligible"] is False
            assert view["finality"] == "interim" and view["binding"] == "binding"
            assert await env.actions(interim["decision_id"]) == [
                "classified", "source_verified", "character_recorded", "subsequent_superseded"]
            listed = {row["decision_id"]: row for row in (await env.call("GET", BASE)).json()}
            assert listed[final["decision_id"]]["finality"] == "final"
            assert listed[final["decision_id"]]["reliance_eligible"] is True

    _run(scenario)
