"""What drafting reads from the event register (Phase 9), on a real database.

What it pins:

* the reading is off until the register, the drafting switch and the pilot
  list all allow the project, and the route answers 404 until then;
* only entries a second person verified against their page are handed over;
  the rest are counted and never described;
* a party's position reaches a draft as that party's case, in a sentence that
  names the party, and is never offered as a source for a fact: not to a
  pleading, not to a letter;
* an entry leaves the reading when its document loses publication authority;
* a potential claim appears nowhere in the reading;
* a link to a claim narrows the reading and says that it establishes nothing;
* the route applies organisation, project and permission like the register's
  own routes, and a claim reading also needs the claims permission;
* claim assessment keeps the reading beside the assessment;
* the old one-entry-per-document extractor is refused only where the retire
  setting is on and the register processes the project.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, Optional

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, PROJECT, SIBLING = "org-reading-a", "proj-reading-a1", "proj-reading-a2"
OTHER_ORG, OTHER_PROJECT = "org-reading-b", "proj-reading-b1"
KEY = {"organization_id": ORG, "project_id": PROJECT}
SCOPE = {"org_id": ORG, "project_id": PROJECT}
MEMBER_ROLE = ObjectId()
PATH = "/api/event-register/drafting-reading"
NOTICE = "Late handover of the Station 4 work area has delayed the Works"
RECORD = "Uncharted water main found at chainage 12"
DENIAL = "Late handover of the Station 4 work area caused no delay"
SECRET = "Strategy: pursue prolongation cost for Station 4"


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


def _token(name: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{name}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


class Allow:
    """Stands in for the policy service where the route suite below covers the real one."""

    refused: set = set()

    def __init__(self, db: Any = None) -> None:
        self.asked: list = []

    async def authorize(self, current_user: Any, permission: str, **_: Any) -> None:
        self.asked.append(permission)
        if permission in type(self).refused:
            raise HTTPException(status_code=403, detail="Permission denied")


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        from rbac_backend.services.event_register.reading import RegisterReadingService
        from rbac_backend.services.event_register.store import RegisterStore

        self.db, self._client, self.store = db, client, RegisterStore(db)
        self.reading = RegisterReadingService(db)

    async def get(self, name: Optional[str] = "orgadmin", *, org: str = ORG, project: str = PROJECT,
                  **params: Any) -> httpx.Response:
        headers = {"X-Org-Id": org, "X-Proj-Id": project}
        if name:
            headers["Authorization"] = f"Bearer {_token(name)}"
        return await self._client.get(PATH, headers=headers, params={"purpose": "letter", **params})

    async def entry(self, event: Dict[str, Any], document: str, page: int, proposition: str, *, kind: str = "position",
                    role: str = "contractor", stance: Optional[str] = None, checked: int = 2,
                    day: str = "2026-03-05") -> Dict[str, Any]:
        """One statement attached to an event; ``checked`` people have compared it with its page (0, 1 or 2)."""
        from rbac_backend.services.event_register import identifiers

        assertion_id = identifiers.assertion_id(document, 1, "rules@1", page, 10, 90, kind, "notice")
        await self.store.record_assertion(KEY, {
            "assertion_id": assertion_id, "kind": kind, "proposition": proposition, "origin": "rule",
            "asserted_by": {"party_role": role}, "stance": stance,
            "citation": {"document_id": document, "canonical_revision": 1, "page_number": page, "start": 10, "end": 90},
        })
        development = await self.store.append_development(
            KEY, event_uuid=event["event_uuid"], assertion_id=assertion_id, kind="notice", summary=proposition,
            origin="rule", development_date=day, document_date=day, asserted_by={"party_role": role}, stance=stance)
        for collection, id_field, record_id, record_kind in (
            ("chronology_assertions", "assertion_id", assertion_id, "assertion"),
            ("event_developments", "development_id", development["development_id"], "development"),
        ):
            for number in range(checked):
                await self.store.record_review(KEY, collection=collection, id_field=id_field, record_id=record_id,
                                               kind=record_kind, actor_id=f"user-checker-{number + 1}",
                                               verify=number == 1)
        return development

    async def project(self) -> Dict[str, Any]:
        """Two events: a disputed handover (notice, denial, one unverified note) and a site record."""
        await self.db.documents.insert_many([{"_id": name, **KEY} for name in ("L1", "L2", "L3")])
        handover = await self.store.create_event(KEY, title="Handover of the Station 4 work area", origin="rule")
        main = await self.store.create_event(KEY, title="Water main at chainage 12", origin="rule")
        notice = await self.entry(handover, "L1", 1, NOTICE, stance="notifies")
        denial = await self.entry(handover, "L2", 1, DENIAL, role="engineer", stance="denies", day="2026-03-20")
        unverified = await self.entry(handover, "L3", 1, "Programme will slip by six weeks", checked=1,
                                      day="2026-03-25")
        record = await self.entry(main, "L1", 2, RECORD, kind="record")
        return {"handover": handover, "main": main, "notice": notice, "denial": denial, "unverified": unverified,
                "record": record}


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_one(
        {"_id": MEMBER_ROLE, "name": "Chronology Reader", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now, "permissions": ["dms.chronology.view"]})
    await db.organizations.insert_many([{"_id": ORG, "name": "A"}, {"_id": OTHER_ORG, "name": "B"}])
    await db.projects.insert_many([
        {"_id": PROJECT, "name": "A1", "code": "KNPCC-05", "organization_id": ORG},
        {"_id": SIBLING, "name": "A2", "organization_id": ORG},
        {"_id": OTHER_PROJECT, "name": "B1", "organization_id": OTHER_ORG},
    ])
    await db.subscriptions.insert_many([
        {"_id": f"sub-{org}", "organization_id": org, "project_id": None, "package_id": None, "status": "active",
         "billing_status": "active", "plan_code": "claims_commercial_desk", "updated_at": now}
        for org in (ORG, OTHER_ORG)
    ])
    await db.users.insert_many([
        {"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
         "account_type": "client_user", "roles": [role], "organization_id": org, "organizations": [org],
         "projects": [project]}
        for name, role, org, project in (
            ("orgadmin", "orgadmin", ORG, PROJECT), ("member", str(MEMBER_ROLE), ORG, PROJECT),
            ("otherorgadmin", "orgadmin", OTHER_ORG, OTHER_PROJECT))
    ])


@asynccontextmanager
async def _env(monkeypatch, *, drafting: bool = True, scopes: str = f"{ORG}:{PROJECT}",
               retired: bool = False) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.core.config import settings
    from rbac_backend.routers import event_register_reading

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"event_register_reading_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", True)
    monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", scopes)
    monkeypatch.setattr(settings, "EVENT_REGISTER_DRAFTING", drafting)
    monkeypatch.setattr(settings, "CHRONOLOGY_LEGACY_EXTRACTOR_RETIRED", retired)
    monkeypatch.setattr(Allow, "refused", set())
    app = FastAPI()
    app.include_router(event_register_reading.router, prefix="/api")
    assert not app.dependency_overrides
    try:
        await _seed(db)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            env = Env(db, client)
            await env.store.ensure_indexes()
            yield env
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


def _run(scenario) -> Any:
    return asyncio.run(scenario())


def _by_summary(read: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {row["summary_as_recorded"]: row for row in read["entries"]}


# --------------------------------------------------------------------------- #
def test_the_switches_default_to_off() -> None:
    from rbac_backend.core.config import Settings

    assert Settings.model_fields["EVENT_REGISTER_DRAFTING"].default is False
    assert Settings.model_fields["CHRONOLOGY_LEGACY_EXTRACTOR_RETIRED"].default is False


def test_nothing_is_read_until_the_switch_and_the_pilot_list_allow_the_project(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.core.config import settings
        from rbac_backend.services.event_register.service import RegisterNotFound

        async with _env(monkeypatch, drafting=False) as env:
            await env.project()
            with pytest.raises(RegisterNotFound):
                await env.reading.read(None, **SCOPE, purpose="letter")
            assert (await env.get()).status_code == 404
            monkeypatch.setattr(settings, "EVENT_REGISTER_DRAFTING", True)
            assert (await env.get()).status_code == 200
            # A pilot list that names another project: this one is not read.
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{SIBLING}")
            with pytest.raises(RegisterNotFound):
                await env.reading.read(None, **SCOPE, purpose="letter")
            assert (await env.get()).status_code == 404
            # An empty list processes nothing, so drafting reads nothing.
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", "")
            assert (await env.get()).status_code == 404
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{PROJECT}")
            monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", False)
            assert (await env.get()).status_code == 404

    _run(scenario)


def test_only_verified_entries_are_handed_over_and_each_is_somebodys_statement(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.event_register.store import RegisterError

        async with _env(monkeypatch) as env:
            made = await env.project()
            read = await env.reading.read(None, **SCOPE, purpose="statement_of_claim")
            rows = _by_summary(read)
            assert set(rows) == {NOTICE, DENIAL, RECORD}
            assert read["reading"] == "evidence_grade"
            assert read["not_included"] == {"not_evidence_grade": 1, "source_not_usable": 0}
            assert "six weeks" not in json.dumps(read)

            notice, denial, record = rows[NOTICE], rows[DENIAL], rows[RECORD]
            assert notice["attribution"] == "party_case" == denial["attribution"]
            assert notice["text"].startswith("The Contractor, in its document dated 5 March 2026 (page 1), gives notice: ")
            assert notice["text"].endswith("This is that party's position.")
            assert denial["text"].startswith("The Engineer, in its document dated 20 March 2026 (page 1), denies: ")
            assert record["attribution"] == "party_record"
            assert record["text"] == ("The Contractor, in its document dated 5 March 2026 (page 2), records: "
                                      f"{RECORD}.")
            for row in read["entries"]:
                assert row["may_be_stated_as_fact"] is False
                assert row["standing"]["second_person_verified"] is True
                assert row["citation"]["document_id"] and row["citation"]["page_number"]
                # No entry's text is the bare summary.
                assert row["text"] != row["summary_as_recorded"]
            assert [e["event_code"] for e in read["events"]] == [made["handover"]["event_code"], made["main"]["event_code"]]

            one = await env.reading.read(None, **SCOPE, purpose="letter",
                                         event_references=[made["main"]["event_code"].lower()])
            assert set(_by_summary(one)) == {RECORD}
            first = await env.reading.read(None, **SCOPE, purpose="letter", document_ids=["L2"], limit=1)
            assert set(_by_summary(first)) == {DENIAL} and first["truncated"] and first["total"] == 3
            with pytest.raises(RegisterError):
                await env.reading.read(None, **SCOPE, purpose="press_release")

    _run(scenario)


def test_an_entry_leaves_the_reading_when_its_document_loses_authority(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await env.project()
            await env.db.documents.update_one({"_id": "L2"}, {"$set": {"lifecycle_state": "deleted"}})
            read = await env.reading.read(None, **SCOPE, purpose="rejoinder")
            assert set(_by_summary(read)) == {NOTICE, RECORD}
            assert read["not_included"]["source_not_usable"] == 1
            assert DENIAL not in json.dumps(read)

    _run(scenario)


def test_a_potential_claim_appears_nowhere_and_a_link_establishes_nothing(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.event_register.reading import LINK_NOTE

        async with _env(monkeypatch) as env:
            made = await env.project()
            now = datetime.now(timezone.utc)
            await env.db.potential_claims.insert_one({
                **KEY, "potential_claim_id": uuid.uuid4().hex, "title": SECRET, "state": "active",
                "event_uuids": [made["handover"]["event_uuid"]], "created_at": now, "updated_at": now})
            for number, state in enumerate(("verified", "unreviewed")):
                await env.db.event_record_links.insert_one({
                    **KEY, "link_id": uuid.uuid4().hex, "event_uuid": made["handover"]["event_uuid"],
                    "target_type": "claim", "target_id": f"CL-{number + 1}", "relation": "relates_to",
                    "origin": "person", "proposed_by": "user-1", "review_state": state, "state": "active",
                    "created_at": now, "updated_at": now})
            everything = await env.reading.read(None, **SCOPE, purpose="claim_preparation")
            assert SECRET not in json.dumps(everything) and "potential" not in json.dumps(everything["entries"])
            handover = everything["events"][0]
            # Only the link a second person verified travels, and it says what it is.
            assert [(link["target_id"], link["what_this_is"]) for link in handover["record_links"]] == [("CL-1", LINK_NOTE)]

            for_claim = await env.reading.read(None, **SCOPE, purpose="claim_assessment", claim_id="CL-1")
            assert set(_by_summary(for_claim)) == {NOTICE, DENIAL}
            unverified_link = await env.reading.read(None, **SCOPE, purpose="claim_assessment", claim_id="CL-2")
            assert unverified_link["entries"] == []

    _run(scenario)


def test_the_route_applies_organisation_project_and_permission(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, scopes="*") as env:
            await env.project()
            assert (await env.get(None)).status_code == 401
            answer = await env.get("orgadmin")
            assert answer.status_code == 200, answer.text
            assert {row["summary_as_recorded"] for row in answer.json()["entries"]} == {NOTICE, DENIAL, RECORD}
            # Another project of the same organisation and another organisation hold nothing of this one.
            sibling = await env.get("orgadmin", project=SIBLING)
            assert sibling.status_code == 200 and sibling.json()["entries"] == []
            assert (await env.get("otherorgadmin", org=ORG, project=PROJECT)).status_code in {403, 404}
            other = await env.get("otherorgadmin", org=OTHER_ORG, project=OTHER_PROJECT)
            assert other.status_code == 200 and other.json()["entries"] == []
            # Chronology permission reads a letter's entries; a claim reading also needs the claims permission.
            assert (await env.get("member")).status_code == 200
            assert (await env.get("member", purpose="claim_assessment")).status_code == 403
            assert (await env.get("member", claim_id="CL-1")).status_code == 403
            assert (await env.get("orgadmin", purpose="claim_assessment")).status_code == 200
            assert (await env.get("orgadmin", purpose="press_release")).status_code == 422

    _run(scenario)


# --------------------------------------------------------------------------- #
# The modules that read it
# --------------------------------------------------------------------------- #
def test_a_pleading_reads_the_register_and_cannot_rest_a_fact_on_a_position(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.core.config import settings
        from rbac_backend.services import policy_service
        from rbac_backend.services.arbitration_drafting.context import ArbitrationContextBuilder

        async with _env(monkeypatch) as env:
            await env.project()
            monkeypatch.setattr(policy_service, "PolicyService", Allow)
            builder = ArbitrationContextBuilder(env.db)
            draft = {**KEY, "draft_type": "statement_of_defence"}
            warnings: list = []
            rows = await builder._event_register_sources(draft, 4, current_user=SimpleNamespace(id="u1"),
                                                         context_warnings=warnings)
            by_text = {row["snippet"]: row for row in rows}
            assert len(rows) == 3 and [row["source_key"] for row in rows] == ["S5", "S6", "S7"]
            for snippet, row in by_text.items():
                assert row["source_type"] == "register_development" and row["source_origin"] == "event_register"
                assert row["verification_status"] == "verified" and row["allowed_use"] == "chronology"
                position = "This is that party's position." in snippet
                assert row["permitted_uses"] == (["chronology"] if position else ["chronology", "fact"])
                assert row["metadata"]["source_document_id"] in {"L1", "L2"}
            assert sum("position" in snippet for snippet in by_text) == 2
            assert any("not an established fact" in warning for warning in warnings)
            assert any("1 event register entry is not yet verified" in warning for warning in warnings)

            # The ledger's own authority check accepts the rows, and withdraws one with its document.
            await builder._annotate_source_quality(rows, [])
            assert all(not row.get("authority_denied") and row["evidence_strength"] == "strong" for row in rows)
            assert builder._matrix_context(rows)["chronology"] == rows
            await env.db.documents.update_one({"_id": "L1"}, {"$set": {"lifecycle_state": "deleted"}})
            await builder._annotate_source_quality(rows, [])
            assert {row["metadata"]["source_document_id"] for row in rows if row.get("authority_denied")} == {"L1"}

            # Without the chronology permission the draft goes on without the register, and says so.
            monkeypatch.setattr(Allow, "refused", {"dms.chronology.view"})
            warnings = []
            assert await builder._event_register_sources(draft, 0, current_user=SimpleNamespace(id="u1"),
                                                         context_warnings=warnings) == []
            assert warnings == ["Event register entries were not read for this draft (Permission denied)."]
            monkeypatch.setattr(Allow, "refused", set())

            # Switched off: nothing read, nothing said.
            monkeypatch.setattr(settings, "EVENT_REGISTER_DRAFTING", False)
            warnings = []
            assert await builder._event_register_sources(draft, 0, current_user=SimpleNamespace(id="u1"),
                                                         context_warnings=warnings) == []
            assert warnings == []

    _run(scenario)


def test_a_letter_reads_the_register_and_a_position_is_history_only(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.core.config import settings
        from rbac_backend.services import policy_service
        from rbac_backend.services.letter_drafting.context import DraftContextBuilder

        async with _env(monkeypatch) as env:
            await env.project()
            monkeypatch.setattr(policy_service, "PolicyService", Allow)
            builder = DraftContextBuilder.__new__(DraftContextBuilder)
            builder.db = env.db
            warnings: list = []
            sources = await builder._event_register_sources(ORG, PROJECT, SimpleNamespace(id="u1"), ["L2"], warnings)
            assert [source.document_id for source in sources][0] == "L2"
            uses = {source.metadata["attribution"]: source.allowed_use for source in sources}
            assert uses == {"party_case": "history_only", "party_record": "fact"}
            for source in sources:
                assert source.source_id.startswith("register:event:") and source.metadata["register"] == "event_register"
                assert source.text.startswith(("The Contractor, in its document", "The Engineer, in its document"))
                assert source.page_numbers and source.organization_id == ORG and source.project_id == PROJECT
            assert warnings == []

            monkeypatch.setattr(settings, "EVENT_REGISTER_DRAFTING", False)
            assert await builder._event_register_sources(ORG, PROJECT, SimpleNamespace(id="u1"), [], warnings) == []

    _run(scenario)


def test_claim_assessment_keeps_the_reading_beside_the_assessment(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.core.config import settings
        from rbac_backend.services import policy_service
        from rbac_backend.services.claim_assessment_service import ClaimAssessmentService

        class Retrieval:
            async def contract_iterative_qa(self, request: Any, current_user: Any) -> Any:
                self.query = request.query
                return SimpleNamespace(answer="Clause 20.1 applies.", citations=[], trace=[])

        async with _env(monkeypatch) as env:
            made = await env.project()
            monkeypatch.setattr(policy_service, "PolicyService", Allow)
            now = datetime.now(timezone.utc)
            await env.db.event_record_links.insert_one({
                **KEY, "link_id": uuid.uuid4().hex, "event_uuid": made["handover"]["event_uuid"],
                "target_type": "claim", "target_id": "claim-1", "relation": "relates_to", "origin": "person",
                "proposed_by": "user-1", "review_state": "verified", "state": "active", "created_at": now,
                "updated_at": now})
            claim = {"_id": "claim-1", **KEY, "type": "eot", "title": "Station 4 handover"}
            retrieval = Retrieval()
            record = await ClaimAssessmentService(env.db).assess(claim, SimpleNamespace(id="u1"), retrieval)
            kept = record["register_reading"]
            assert kept["read"] is True and kept["purpose"] == "claim_assessment"
            assert {row["summary_as_recorded"] for row in kept["entries"]} == {NOTICE, DENIAL}
            # The contract question is unchanged: the register is not put to the clause engine.
            assert NOTICE not in retrieval.query and "register" not in retrieval.query.lower()
            stored = await env.db.claim_assessments.find_one({"_id": record["_id"]})
            assert stored["register_reading"]["total"] == 2

            monkeypatch.setattr(settings, "EVENT_REGISTER_DRAFTING", False)
            plain = await ClaimAssessmentService(env.db).assess(claim, SimpleNamespace(id="u1"), Retrieval())
            assert "register_reading" not in plain

    _run(scenario)


def test_the_old_extractor_is_refused_only_where_it_is_retired(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.core.config import settings
        from rbac_backend.models.chronology import ChronologyExtractRequest
        from rbac_backend.services.chronology import ChronologyService

        async with _env(monkeypatch, retired=True) as env:
            now = datetime.utcnow()
            for name, project in (("chron-pilot", PROJECT), ("chron-other", SIBLING)):
                await env.db.matter_chronologies.insert_one({
                    "_id": name, "organization_id": ORG, "project_id": project, "title": name, "status": "draft",
                    "created_at": now, "updated_at": now})
            service, user = ChronologyService(env.db), SimpleNamespace(id="u1")
            with pytest.raises(HTTPException) as refused:
                await service.extract_events("chron-pilot", ChronologyExtractRequest(), user)
            assert refused.value.status_code == 409 and "retired" in refused.value.detail
            assert (await env.db.matter_chronologies.find_one({"_id": "chron-pilot"}))["status"] == "draft"
            # A project the register does not process keeps the extractor.
            other = await service.extract_events("chron-other", ChronologyExtractRequest(), user)
            assert other["chronology_id"] == "chron-other"
            # The setting off: the pilot project keeps it too.
            monkeypatch.setattr(settings, "CHRONOLOGY_LEGACY_EXTRACTOR_RETIRED", False)
            again = await service.extract_events("chron-pilot", ChronologyExtractRequest(), user)
            assert again["chronology_id"] == "chron-pilot"

    _run(scenario)
