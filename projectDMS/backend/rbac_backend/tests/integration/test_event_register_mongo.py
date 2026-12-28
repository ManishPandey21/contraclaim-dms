"""The event register on a real database, through the real routes and policy chain.

Real HTTP, real JWT, real Mongo; no dependency is overridden. What it pins:

* while the switch is off every route answers 404, whoever asks;
* an Event ID is issued once: twenty events created at the same moment get
  twenty different, consecutive identifiers, and the database refuses a second
  record with the same one;
* a statement is attached to an event once, however often the run repeats, and
  attaching one statement of a letter attaches no other statement of it;
* an unreviewed suggestion is in the Live Working view at once, labelled as
  unreviewed; it reaches the Reviewed view after one person's review and the
  Evidence-grade view only after a second, different person's;
* nothing of another organisation or another project is listed or opened, and
  an account without the chronology permission is refused;
* a merged event's identifier keeps leading to the event it joined, and the
  merge is in its history;
* a provision entry is taken only from a clause that is current and
  authorised, is verified by a different person, and is withheld (not deleted)
  when its clause loses authorisation;
* the state of an obligation follows from its dates on the day asked for;
* potential claims are never part of an event and are returned only once the
  project records whom the organisation represents;
* the register as it stood at an earlier time leaves out what came later;
* no stored record carries a conclusion;
* the migration creates the indexes on a real database and its reversal
  removes them, leaving every record in place.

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
from typing import Any, AsyncIterator, Dict, Optional

import httpx
import jwt
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, OTHER_ORG = "org-register-a", "org-register-b"
PROJECT, SIBLING, OTHER_PROJECT = "proj-register-a1", "proj-register-a2", "proj-register-b1"
KEY = {"organization_id": ORG, "project_id": PROJECT}
MEMBER_ROLE = ObjectId()
LETTER, CONTRACT = "letter-0417", "contract-vol2"
BASE = "/event-register"
ROUTES = ("/events", "/events/EVT-KNPCC05-000001", "/issues", "/provisions", "/obligations", "/potential-claims",
          "/revisions/event/x", "/views", "/views/master")


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


async def _seed(db: Any) -> None:
    from rbac_backend.services.data_initialization import initialize_permissions, initialize_roles

    await initialize_permissions(db)
    await initialize_roles(db)
    now = datetime.utcnow()
    await db.roles.insert_one(
        {"_id": MEMBER_ROLE, "name": "Document Reader", "scope": "organization", "is_active": True,
         "is_system": False, "created_at": now, "updated_at": now, "permissions": ["dms.document.view"]})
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
    # One authorised clause and one that is not, in a contract volume of the project.
    await db.contract_clauses.insert_many([
        {"_id": f"clause-{number}", "org_id": ORG, "project_id": PROJECT, "document_id": CONTRACT,
         "contract_id": "contract-1", "clause_no": number, "clause_uid": f"uid-{number}",
         "contract_section": "general_conditions", "is_authorised_for_ai": authorised, "is_current": True}
        for number, authorised in (("20.1", True), ("8.4", False))
    ])


def _token(name: str) -> str:
    from rbac_backend.core.config import settings

    now = int(time.time())
    return jwt.encode({"sub": f"{name}@example.com", "type": "access", "iat": now, "exp": now + 3600},
                      settings.SECRET_KEY, algorithm=settings.ALGORITHM)


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        from rbac_backend.services.event_register.store import RegisterStore

        self.db, self._client, self.store = db, client, RegisterStore(db)

    async def get(self, path: str, name: Optional[str] = "orgadmin", *, org: str = ORG, project: str = PROJECT,
                  params: Any = None) -> httpx.Response:
        headers = {"X-Org-Id": org, "X-Proj-Id": project}
        if name:
            headers["Authorization"] = f"Bearer {_token(name)}"
        return await self._client.get(f"/api{BASE}{path}", headers=headers, params=params)

    async def statement(self, page: int, start: int, proposition: str, document: str = LETTER) -> str:
        from rbac_backend.services.event_register import identifiers

        assertion_id = identifiers.assertion_id(document, 1, "rules@1", page, start, start + 80, "position", "notice")
        await self.store.record_assertion(KEY, {
            "assertion_id": assertion_id, "kind": "position", "proposition": proposition, "origin": "rule",
            "asserted_by": {"party_role": "contractor", "party_label": "Contractor JV"},
            "citation": {"document_id": document, "canonical_revision": 1, "page_number": page, "start": start,
                         "end": start + 80},
        })
        return assertion_id

    async def event_with_statement(self, title: str = "Late handover of Station 4 area") -> Dict[str, Any]:
        event = await self.store.create_event(KEY, title=title, origin="rule")
        assertion_id = await self.statement(2, 100, "Contractor gives notice of delay from late handover")
        development = await self.store.append_development(
            KEY, event_uuid=event["event_uuid"], assertion_id=assertion_id, kind="notice",
            summary="Notice of delay given", origin="rule", development_date="2026-03-01",
            asserted_by={"party_role": "contractor"})
        return {"event": event, "assertion_id": assertion_id, "development": development}

    def clause_key(self, number: str) -> str:
        from rbac_backend.services.contract_clause.authority_graph import clause_key

        return clause_key(ORG, PROJECT, CONTRACT, "general_conditions", None, number)


@asynccontextmanager
async def _env(monkeypatch, enabled: bool = True) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.core.config import settings
    from rbac_backend.routers import event_register

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    name = f"event_register_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", enabled)
    app = FastAPI()
    app.include_router(event_register.router, prefix="/api")
    assert not app.dependency_overrides
    try:
        await _seed(db)
        env_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                       base_url="http://test")
        async with env_client as client:
            env = Env(db, client)
            await env.store.ensure_indexes()
            yield env
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


def _run(scenario) -> Any:
    return asyncio.run(scenario())


# --------------------------------------------------------------------------- #
def test_every_route_answers_404_while_the_switch_is_off(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, enabled=False) as env:
            await env.event_with_statement()
            for path in ROUTES:
                for name in ("orgadmin", None):
                    answer = await env.get(path, name)
                    assert answer.status_code == 404, (path, name, answer.text)

    _run(scenario)


def test_event_ids_are_issued_once_even_at_the_same_moment(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            made = await asyncio.gather(*[
                env.store.create_event(KEY, title=f"Event {index}", origin="rule") for index in range(20)
            ])
            codes = sorted(row["event_code"] for row in made)
            assert codes == [f"EVT-KNPCC05-{number:06d}" for number in range(1, 21)]
            assert len({row["event_uuid"] for row in made}) == 20
            # The database itself refuses a second record with an issued identifier.
            copy = {k: v for k, v in made[0].items() if k != "_id"}
            with pytest.raises(DuplicateKeyError):
                await env.db.contractual_events.insert_one({**copy, "event_uuid": uuid.uuid4().hex})
            # Another project numbers its own events and falls back to its identifier for the code.
            other = await env.store.create_event({"organization_id": ORG, "project_id": SIBLING}, title="x", origin="rule")
            assert other["event_code"] == "EVT-PROJREGI-000001"
            # A number is never handed out again, whatever happens to the event.
            await env.db.contractual_events.update_one({"event_uuid": made[0]["event_uuid"]}, {"$set": {"state": "withdrawn"}})
            later = await env.store.create_event(KEY, title="Later", origin="person", actor_id="user-orgadmin")
            assert later["event_code"] == "EVT-KNPCC05-000021"

    _run(scenario)


def test_a_statement_is_attached_once_and_alone(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            event = seeded["event"]
            # The same letter says a second, unrelated thing on another page.
            unrelated = await env.statement(5, 300, "Contractor asks for release of retention money")
            # The run repeats, twice at once.
            again = await asyncio.gather(*[
                env.store.append_development(KEY, event_uuid=event["event_uuid"], assertion_id=seeded["assertion_id"],
                                             kind="notice", summary="Notice of delay given", origin="rule")
                for _ in range(2)
            ])
            assert {row["development_id"] for row in again} == {seeded["development"]["development_id"]}
            assert await env.db.event_developments.count_documents({"event_uuid": event["event_uuid"]}) == 1
            assert await env.db.register_revisions.count_documents({"record_kind": "development"}) == 1
            # Recording the same statement again changes nothing.
            assert await env.store.record_assertion(KEY, {
                "assertion_id": seeded["assertion_id"], "kind": "position", "proposition": "changed", "origin": "rule",
                "citation": {"document_id": LETTER, "canonical_revision": 1, "page_number": 2, "start": 100, "end": 180},
            }) is False
            kept = await env.db.chronology_assertions.find_one({"assertion_id": seeded["assertion_id"]})
            assert kept["proposition"].startswith("Contractor gives notice")
            # The other statement of the letter is on record but belongs to no event.
            shown = (await env.get(f"/events/{event['event_code']}")).json()
            assert [row["assertion_id"] for row in shown["developments"]] == [seeded["assertion_id"]]
            assert await env.db.event_developments.count_documents({"assertion_id": unrelated}) == 0
            # An automatic development with no statement behind it is refused.
            from rbac_backend.services.event_register.store import RegisterError

            with pytest.raises(RegisterError):
                await env.store.append_development(KEY, event_uuid=event["event_uuid"], assertion_id=None,
                                                   kind="notice", summary="x", origin="ai_model")

    _run(scenario)


def test_the_three_views_follow_review_by_one_and_then_another_person(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            code = seeded["event"]["event_code"]
            development_id = seeded["development"]["development_id"]

            live = (await env.get("/events")).json()
            assert live["view"] == "live_working" and live["total"] == 1
            row = live["items"][0]["developments"][0]
            assert row["label"]["unreviewed"] is True and row["label"]["label"] == "Unreviewed suggestion (rule)"
            assert row["citation"]["page_number"] == 2 and live["items"][0]["unreviewed_developments"] == 1
            for view in ("reviewed", "evidence_grade"):
                assert (await env.get("/events", params={"view": view})).json()["total"] == 0
                assert (await env.get(f"/events/{code}", params={"view": view})).status_code == 404

            review = dict(collection="event_developments", id_field="development_id", record_id=development_id,
                          kind="development")
            await env.store.record_review(KEY, **review, actor_id="user-a")
            assert (await env.get("/events", params={"view": "reviewed"})).json()["total"] == 1
            assert (await env.get("/events", params={"view": "evidence_grade"})).json()["total"] == 0

            from rbac_backend.services.event_register.store import RegisterConflict

            with pytest.raises(RegisterConflict):  # the reviewer cannot also be the verifier
                await env.store.record_review(KEY, **review, actor_id="user-a", verify=True)
            await env.store.record_review(KEY, **review, actor_id="user-b", verify=True)
            # The development is verified but the statement under it has not been reviewed.
            assert (await env.get("/events", params={"view": "evidence_grade"})).json()["total"] == 0
            await env.store.record_review(KEY, collection="chronology_assertions", id_field="assertion_id",
                                          record_id=seeded["assertion_id"], kind="assertion", actor_id="user-a")
            graded = (await env.get("/events", params={"view": "evidence_grade"})).json()
            assert graded["total"] == 1
            label = graded["items"][0]["developments"][0]["label"]
            assert label["second_person_verified"] and label["is_party_position"]
            assert label["statement_of"] == {"party_role": "contractor"}
            steps = {item["step"]: item for item in graded["items"][0]["lifecycle"]["steps"]}
            assert steps["notice_given"]["on_record"] and not steps["determination_issued"]["on_record"]

            history = (await env.get(f"/revisions/development/{development_id}")).json()
            assert [item["action"] for item in history["items"]] == ["appended", "reviewed", "verified"]
            assert [item["actor_id"] for item in history["items"]] == [None, "user-a", "user-b"]
            assert (await env.get("/events", params={"view": "final"})).status_code == 422

    _run(scenario)


def test_nothing_crosses_an_organisation_or_a_project(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            code, identifier = seeded["event"]["event_code"], seeded["event"]["event_uuid"]
            for path in ROUTES:
                # No account, an account without the permission, an administrator of another organisation.
                assert (await env.get(path, None)).status_code == 401, path
                assert (await env.get(path, "member")).status_code == 403, path
                assert (await env.get(path, "otherorgadmin")).status_code in (403, 404), path
            # The other organisation under its own selection: an empty register, and the event is not there.
            own = dict(org=OTHER_ORG, project=OTHER_PROJECT)
            assert (await env.get("/events", "otherorgadmin", **own)).json()["total"] == 0
            for reference in (code, identifier):
                assert (await env.get(f"/events/{reference}", "otherorgadmin", **own)).status_code == 404
            assert (await env.get(f"/revisions/event/{identifier}", "otherorgadmin", **own)).status_code == 404
            # A sibling project of the same organisation, for an administrator who reaches both.
            assert (await env.get("/events", project=SIBLING)).json()["total"] == 0
            assert (await env.get(f"/events/{identifier}", project=SIBLING)).status_code == 404
            assert (await env.get(f"/revisions/event/{identifier}", project=SIBLING)).status_code == 404
            assert (await env.get(f"/events/{identifier}")).status_code == 200

    _run(scenario)


def test_a_pilot_list_keeps_every_other_project_closed(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.core.config import settings

        async with _env(monkeypatch) as env:
            await env.event_with_statement()
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{PROJECT}")
            assert (await env.get("/events")).json()["total"] == 1
            # A project that is not on the list answers 404 on every route, to an administrator who reaches it.
            for path in ROUTES:
                assert (await env.get(path, project=SIBLING)).status_code == 404, path
                assert (await env.get(path, "otherorgadmin", org=OTHER_ORG, project=OTHER_PROJECT)).status_code == 404, path
                # The permission is still asked first: the list is not disclosed to someone without it.
                assert (await env.get(path, "member", project=SIBLING)).status_code == 403, path
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{SIBLING}")
            assert (await env.get("/events")).status_code == 404

    _run(scenario)


def test_a_merged_event_keeps_resolving_and_only_a_person_merges(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.services.event_register.store import RegisterConflict, RegisterError

            first = await env.event_with_statement()
            second = await env.store.create_event(KEY, title="Handover of Station 4 delayed", origin="ai_model")
            absorbed, target = second["event_uuid"], first["event"]["event_uuid"]
            with pytest.raises(RegisterError):
                await env.store.merge_events(KEY, absorbed_uuid=absorbed, into_uuid=target, actor_id="", reason="same event")
            await env.store.merge_events(KEY, absorbed_uuid=absorbed, into_uuid=target, actor_id="user-a",
                                         reason="Both describe the late handover of Station 4")
            with pytest.raises(RegisterConflict):
                await env.store.merge_events(KEY, absorbed_uuid=absorbed, into_uuid=target, actor_id="user-a",
                                             reason="Both describe the late handover of Station 4")
            listed = (await env.get("/events")).json()
            assert [item["event_code"] for item in listed["items"]] == [first["event"]["event_code"]]
            for reference in (second["event_code"], absorbed):
                opened = (await env.get(f"/events/{reference}")).json()
                assert opened["event_code"] == first["event"]["event_code"] and opened["reached_through_merge"] is True
            assert (await env.get(f"/events/{first['event']['event_code']}")).json()["reached_through_merge"] is False
            history = (await env.get(f"/revisions/event/{absorbed}")).json()["items"]
            assert [item["action"] for item in history] == ["created", "merged"]
            assert history[1]["after"]["merged_into_event_code"] == first["event"]["event_code"]
            # A statement both events held is in the target once; the other development is kept, superseded.
            third = await env.store.create_event(KEY, title="Station 4 access", origin="rule")
            await env.store.append_development(KEY, event_uuid=third["event_uuid"], assertion_id=first["assertion_id"],
                                               kind="notice", summary="Notice of delay given", origin="rule")
            await env.store.merge_events(KEY, absorbed_uuid=third["event_uuid"], into_uuid=target, actor_id="user-a",
                                         reason="Same handover event recorded twice")
            merged = (await env.get(f"/events/{first['event']['event_code']}")).json()
            assert [row["assertion_id"] for row in merged["developments"]] == [first["assertion_id"]]
            assert await env.db.event_developments.count_documents({"assertion_id": first["assertion_id"]}) == 2
            # The absorbed record is kept.
            assert (await env.db.contractual_events.find_one({"event_uuid": absorbed}))["state"] == "merged"

    _run(scenario)


def test_provisions_come_from_one_authorised_clause_and_obligations_are_computed(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.services.event_register import identifiers
            from rbac_backend.services.event_register.store import RegisterConflict, RegisterError

            notice = dict(source_document_id=CONTRACT, kind="notice_requirement", origin="ai_model",
                          proposed_by="user-a", responsible_party="contractor", beneficiary="employer",
                          required_action="Give notice of the claim to the Engineer",
                          time_limit={"number": 28, "unit": "days", "counted_from": "awareness of the event"})
            with pytest.raises(RegisterConflict):  # a clause nobody has authorised
                await env.store.propose_provision_entry(KEY, clause_key=env.clause_key("8.4"), clause_no="8.4", **notice)
            with pytest.raises(RegisterError):  # a clause of another project
                await env.store.propose_provision_entry(
                    KEY, clause_key=env.clause_key("20.1").replace(PROJECT, SIBLING), clause_no="20.1", **notice)
            entry = await env.store.propose_provision_entry(KEY, clause_key=env.clause_key("20.1"), clause_no="20.1", **notice)

            listed = (await env.get("/provisions")).json()["items"][0]
            assert listed["clause_current_and_authorised"] and listed["withheld"] and not listed["readable_for_reliance"]
            with pytest.raises(RegisterConflict):  # the proposer does not verify their own entry
                await env.store.verify_provision_entry(KEY, entry_id=entry["entry_id"], actor_id="user-a")
            await env.store.verify_provision_entry(KEY, entry_id=entry["entry_id"], actor_id="user-b")
            assert (await env.get("/provisions")).json()["items"][0]["readable_for_reliance"] is True

            seeded = await env.event_with_statement()
            development_id = seeded["development"]["development_id"]
            now = datetime.now(timezone.utc)
            await env.db.obligation_instances.insert_one({
                **KEY, "instance_id": identifiers.obligation_instance_id(entry["entry_id"], development_id),
                "entry_id": entry["entry_id"], "event_uuid": seeded["event"]["event_uuid"],
                "trigger_development_id": development_id, "trigger_date": "2026-03-01",
                "trigger_date_type": "occurrence", "origin": "rule", "review_state": "unreviewed", "state": "active",
                "created_at": now, "updated_at": now})

            async def state(day: str) -> Dict[str, Any]:
                answer = await env.get("/obligations", params={"as_of": day})
                assert answer.status_code == 200, answer.text
                return answer.json()["items"][0]

            pending = await state("2026-03-20")
            assert pending["computed"]["state"] == "pending" and pending["computed"]["due_date"] == "2026-03-29"
            assert pending["computed"]["reliable"] is True and pending["provision"]["clause_no"] == "20.1"
            assert (await state("2026-04-15"))["computed"]["state"] == "missed"
            await env.db.obligation_instances.update_one({}, {"$set": {"response_date": "2026-03-25"}})
            assert (await state("2026-04-15"))["computed"]["state"] == "met"
            opened = (await env.get(f"/events/{seeded['event']['event_code']}")).json()
            assert {item["step"]: item for item in opened["lifecycle"]["steps"]}["obligation_identified"]["on_record"]

            # The clause loses its authorisation: the entry and the occurrence stay, and are no longer relied on.
            await env.db.contract_clauses.update_one({"_id": "clause-20.1"}, {"$set": {"is_authorised_for_ai": False}})
            withheld = (await env.get("/provisions")).json()["items"][0]
            assert withheld["withheld"] and not withheld["clause_current_and_authorised"]
            assert (await state("2026-04-15"))["computed"]["reliable"] is False
            assert await env.store.flag_entries_of_clauses(KEY, [env.clause_key("20.1")], "Clause deauthorised") == 1
            from rbac_backend.services.event_register.store import RegisterError as _RegisterError

            with pytest.raises(_RegisterError):  # the general review cannot stand in for the clause check
                await env.store.record_review(KEY, collection="contract_provision_entries", id_field="entry_id",
                                              record_id=entry["entry_id"], kind="provision_entry", actor_id="user-c")
            # Authorised again, it still waits for a person to look at it once more.
            await env.db.contract_clauses.update_one({"_id": "clause-20.1"}, {"$set": {"is_authorised_for_ai": True}})
            assert (await env.get("/provisions")).json()["items"][0]["withheld"] is True
            await env.store.verify_provision_entry(KEY, entry_id=entry["entry_id"], actor_id="user-b")
            assert (await env.get("/provisions")).json()["items"][0]["readable_for_reliance"] is True

            # The clause is corrected and authorised again: same key, new wording. Nobody flagged the entry,
            # and it is withheld all the same, until a person verifies it against the clause as it now reads.
            await env.db.contract_clauses.update_one(
                {"_id": "clause-20.1"}, {"$set": {"checksum": "corrected-wording", "record_revision": 2}})
            corrected = (await env.get("/provisions")).json()["items"][0]
            assert corrected["clause_current_and_authorised"] and corrected["clause_changed_since_verification"]
            assert corrected["withheld"] and not corrected["readable_for_reliance"]
            assert (await state("2026-04-15"))["computed"]["reliable"] is False
            await env.store.verify_provision_entry(KEY, entry_id=entry["entry_id"], actor_id="user-b")
            assert (await env.get("/provisions")).json()["items"][0]["readable_for_reliance"] is True
            # A verified Special Conditions item that names the clause changes it in the same way.
            await env.db.contract_clause_modifications.insert_one(
                {"_id": "item-1", "modification_id": "mod-1", "org_id": ORG, "project_id": PROJECT,
                 "document_id": "contract-scc", "verified": True, "base_clause_no": "20.1", "record_revision": 1})
            amended = (await env.get("/provisions")).json()["items"][0]
            assert amended["clause_changed_since_verification"] and amended["withheld"]

    _run(scenario)


def test_potential_claims_stay_out_of_the_shared_reading(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            seeded = await env.event_with_statement()
            event = seeded["event"]
            now = datetime.now(timezone.utc)
            await env.db.potential_claims.insert_one({
                **KEY, "potential_claim_uuid": uuid.uuid4().hex, "perspective": "contractor_claim",
                "title": "Possible extension of time for late handover", "event_uuids": [event["event_uuid"]],
                "evidence_gaps": ["No joint record of the handover date"],
                "recommended_actions": ["Give notice under the claims clause"], "origin": "ai_model",
                "review_state": "unreviewed", "state": "active", "revision": 1, "represented_party_revision": 1, "created_at": now, "updated_at": now})
            for path in ("/events", f"/events/{event['event_code']}", "/issues", "/provisions", "/obligations"):
                text = (await env.get(path)).text
                assert "Possible extension of time" not in text and "potential_claim_uuid" not in text, path
            opened = (await env.get(f"/events/{event['event_code']}")).json()
            assert not {item["step"]: item for item in opened["lifecycle"]["steps"]}["potential_claim"]["on_record"]
            # Before the project records whom the organisation represents there is nothing to show.
            before = (await env.get("/potential-claims")).json()
            assert before == {"represented_party_recorded": False, "items": [], "total": 0}
            await env.db.project_engagements.insert_one({**KEY, "represented_party": "contractor", "represented_party_name": "Contractor JV", "revision": 1})
            after = (await env.get("/potential-claims")).json()
            assert after["total"] == 1 and "not submitted" in after["notice"].lower()
            assert (await env.get("/potential-claims", project=SIBLING)).json()["total"] == 0
            assert (await env.get("/potential-claims", "member")).status_code == 403

    _run(scenario)


def test_the_register_as_it_stood_and_nothing_stored_is_a_conclusion(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.models.event_register import FORBIDDEN_STORED_FIELDS, assert_storable
            from rbac_backend.services.event_register.store import COLLECTIONS

            seeded = await env.event_with_statement()
            event = seeded["event"]
            later = await env.statement(4, 10, "Engineer replies that access was available")
            await env.store.append_development(KEY, event_uuid=event["event_uuid"], assertion_id=later, kind="response",
                                               summary="Engineer disputes the delay", origin="ai_model",
                                               asserted_by={"party_role": "engineer"}, stance="disputes")
            cut = datetime.now(timezone.utc) - timedelta(days=1)
            await env.db.event_developments.update_one({"assertion_id": seeded["assertion_id"]},
                                                       {"$set": {"recorded_at": cut - timedelta(days=2)}})
            await env.db.contractual_events.update_one({"event_uuid": event["event_uuid"]},
                                                       {"$set": {"created_at": cut - timedelta(days=3)}})
            now_view = (await env.get("/events")).json()["items"][0]
            assert len(now_view["developments"]) == 2
            then = (await env.get("/events", params={"as_of": cut.isoformat()})).json()
            assert then["total"] == 1 and [row["kind"] for row in then["items"][0]["developments"]] == ["notice"]
            before_it_existed = (await env.get("/events", params={"as_of": (cut - timedelta(days=10)).isoformat()})).json()
            assert before_it_existed["total"] == 0
            # Both parties' statements are there, each as its author's.
            assert {row["label"]["statement_of"]["party_role"] for row in now_view["developments"]} == {"contractor", "engineer"}

            with pytest.raises(ValueError):
                await env.store.create_event(KEY, title="x", origin="rule", standing="party_admission")
            with pytest.raises(ValueError):
                await env.store.append_development(KEY, event_uuid=event["event_uuid"], assertion_id=later,
                                                   kind="response", summary="x", origin="rule", is_breach=True)
            total = 0
            for name in COLLECTIONS:
                async for row in env.db[name].find({}):
                    assert_storable(row)
                    total += 1
            assert total >= 6 and "standing" in FORBIDDEN_STORED_FIELDS

    _run(scenario)


def test_the_migration_applies_and_reverses_on_a_real_database(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.migrations import v20261226_0001_event_register_indexes as migration
            from rbac_backend.services.event_register.store import COLLECTIONS, INDEXES

            await env.event_with_statement()

            async def names() -> set:
                found = set()
                for collection in COLLECTIONS:
                    if collection in await env.db.list_collection_names():
                        found |= {name for name in (await env.db[collection].index_information()) if name != "_id_"}
                return found

            async def counts() -> Dict[str, int]:
                return {name: await env.db[name].count_documents({}) for name in COLLECTIONS}

            wanted, before = {index["name"] for index in INDEXES}, await counts()
            assert before["contractual_events"] == 1 and before["event_developments"] == 1
            await migration.downgrade(env.db, False)
            assert await names() == set() and await counts() == before
            assert (await migration.upgrade(env.db, True)).status == "dry_run" and await names() == set()
            assert (await migration.upgrade(env.db, False)).status == "applied" and await names() == wanted
            assert (await migration.upgrade(env.db, False)).status == "applied" and await names() == wanted  # twice is safe
            assert (await env.get("/events")).json()["total"] == 1
            await migration.downgrade(env.db, False)
            assert await names() == set() and await counts() == before

    _run(scenario)
