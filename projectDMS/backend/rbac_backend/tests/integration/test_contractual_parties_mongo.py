"""Contractual Parties on a real database, through the real routes and policy chain.

Real HTTP, real JWT, real Mongo; no dependency is overridden. Every name and
letter is invented for the test. What it pins:

* the routes work while the event register is switched off: a party list is
  part of registering a project;
* reading needs document access in the project; registering, changing,
  merging, saving a name and applying need chronology administration; another
  organisation's project is refused;
* a party holds the whole record (names, domains, dated appointments with the
  authority delegated, representatives, supporting documents, active) and a
  supporting document must belong to the project;
* the records are the event register's party list: a role set through the
  older route is the same record, and its key is kept;
* two parties cannot answer to one name; merging makes one party of two and
  the merged record answers to nothing afterwards;
* the preview writes nothing; applying needs the preview's fingerprint and is
  refused once anything changed; applying writes the resolved party beside
  ``from`` and ``to`` and never changes them;
* a near spelling names no party until a person confirms it; confirming can
  save the spelling as a name, after which other letters with it resolve;
* a person's answer is kept when the list is reconciled again;
* a letter processed after registration is identified without an account,
  and a contract upload never is;
* the same company holds a different role in another project, and nothing of
  one project is visible in the other;
* no party record and no identification carries an account, an account's
  role or the represented party.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Dict, Optional

import httpx
import pytest
from bson import ObjectId
from fastapi import FastAPI
from motor.motor_asyncio import AsyncIOMotorClient

from rbac_backend.tests.integration import test_event_register_mongo as register_env
from rbac_backend.tests.integration.test_event_register_mongo import (
    ORG, OTHER_ORG, OTHER_PROJECT, PROJECT, SIBLING, _run, _token,
)

pytestmark = pytest.mark.integration

L1, L2, L3, L4, CONTRACT_DOC, FOREIGN = (ObjectId() for _ in range(6))
REASON = "Recorded from the Contract Agreement"
JV = {"party_label": "Northbank-Riverside India Metro Joint Venture", "party_role": "contractor",
      "short_name": "NB-RS JV", "abbreviation": "NRJV", "aliases": ["Northbank Riverside JV"],
      "email_domains": ["NBRS-JV.example"], "reason": REASON}
EMPLOYER = {"party_label": "State Metro Rail Corporation Limited", "party_role": "employer", "abbreviation": "SMRC",
            "reason": REASON}
FORBIDDEN = {"user_id", "account_id", "rbac_role", "role_key", "represented_party", "acting_as"}


class Env:
    def __init__(self, db: Any, client: httpx.AsyncClient) -> None:
        self.db, self._client = db, client

    async def call(self, method: str, path: str = "", name: Optional[str] = "orgadmin", *, org: str = ORG,
                   project: str = PROJECT, json: Any = None, params: Optional[Dict[str, Any]] = None,
                   base: str = "/api/contractual-parties") -> httpx.Response:
        headers = {"X-Org-Id": org, "X-Proj-Id": project}
        if name:
            headers["Authorization"] = f"Bearer {_token(name)}"
        query = {"organization_id": org, "project_id": project, **(params or {})} if base.endswith("parties") else params
        return await self._client.request(method, f"{base}{path}", headers=headers, json=json, params=query)


@asynccontextmanager
async def _env(monkeypatch, register_on: bool = False) -> AsyncIterator[Env]:
    from rbac_backend import dependencies as dependencies_module
    from rbac_backend.core import database as database_module
    from rbac_backend.core.config import settings
    from rbac_backend.routers import contractual_parties, event_register
    from rbac_backend.services.event_register.store import RegisterStore

    mongo = AsyncIOMotorClient(register_env._uri(), serverSelectionTimeoutMS=5_000)
    name = f"contractual_parties_{uuid.uuid4().hex[:12]}"
    db = mongo[name]
    saved = (database_module.client, database_module.database)
    database_module.client, database_module.database = mongo, db
    monkeypatch.setattr(dependencies_module, "_notification_service", None, raising=False)
    monkeypatch.setattr(dependencies_module, "_email_service", None, raising=False)
    monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", register_on)
    monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", "*" if register_on else "")
    app = FastAPI()
    app.include_router(contractual_parties.router, prefix="/api")
    app.include_router(event_register.router, prefix="/api")
    assert not app.dependency_overrides
    try:
        await register_env._seed(db)
        await RegisterStore(db).ensure_indexes()
        now = datetime.utcnow()
        common = {"status": "completed", "lifecycle_state": "active", "created_at": now, "updated_at": now}
        letter = {"organization_id": ORG, "project_id": PROJECT, "uploadType": "letter", **common}
        await db.documents.insert_many([
            {"_id": L1, **letter, "letterNo": "NRJV/117", "letterNoNormalized": "NRJV-117",
             "from": "M/s. NORTHBANK RIVERSIDE JV", "to": "SMRC", "date": "2026-03-12"},
            {"_id": L2, **letter, "letterNo": "NRJV/118", "from": "Northbank-Riverslde India Metro Joint Venture",
             "to": "State Metro Rail Corporation Ltd.", "date": "2026-03-14"},
            {"_id": L3, **letter, "letterNo": "AD/61", "from": "Alpine Delta JV (General Consultant)",
             "to": "Northbank-Riverslde India Metro Joint Venture", "date": "2026-03-15"},
            {"_id": L4, **letter, "letterNo": "X/1", "from": "The Employer", "to": None, "date": "2026-03-16"},
            {"_id": CONTRACT_DOC, "organization_id": ORG, "project_id": PROJECT, "uploadType": "contract",
             "filename": "Contract Agreement.pdf", "from": "SMRC", **common},
            {"_id": FOREIGN, "organization_id": OTHER_ORG, "project_id": OTHER_PROJECT, "uploadType": "letter",
             "letterNo": "OTH/1", "from": "Northbank Riverside JV", "to": "SMRC", **common},
        ])
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(db, client)
    finally:
        database_module.client, database_module.database = saved
        await mongo.drop_database(name)
        mongo.close()


async def _register(env: Env, body: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
    response = await env.call("POST", json=body, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()


async def _snapshot(env: Env) -> Any:
    rows = [row async for row in env.db.documents.find({}).sort([("_id", 1)])]
    return rows, await env.db.project_party_roles.count_documents({}), await env.db.register_revisions.count_documents({})


def test_who_may_read_and_who_may_change(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            assert (await env.call("GET", name=None)).status_code == 401
            # The register is off and the party list still works.
            assert (await env.call("GET")).json()["total"] == 0
            made = await _register(env, JV)
            assert made["party_key"] == "northbank-riverside-india-metro-joint-venture"
            assert made["email_domains"] == ["nbrs-jv.example"] and made["active"] is True
            # A reader of the project's documents may read and may change nothing.
            assert (await env.call("GET", name="member")).json()["total"] == 1
            for method, path, body in (
                ("POST", "", EMPLOYER), ("PUT", f"/{made['party_key']}", JV),
                ("POST", f"/{made['party_key']}/merge", {"into_party_key": "x", "reason": REASON}),
                ("POST", "/reconciliation/apply", {"fingerprint": "0" * 64, "reason": REASON}),
                ("POST", f"/documents/{L1}/confirm", {"side": "sender", "party_key": made["party_key"], "reason": REASON}),
            ):
                assert (await env.call(method, path, "member", json=body)).status_code == 403, (method, path)
            assert (await env.call("GET", "/reconciliation/preview", "member")).status_code == 403
            # Another organisation's administrator, and this one in the other organisation's project.
            assert (await env.call("GET", name="otherorgadmin")).status_code == 403
            assert (await env.call("GET", org=OTHER_ORG, project=OTHER_PROJECT)).status_code == 403
            assert (await env.call("POST", json=EMPLOYER, org=OTHER_ORG, project=OTHER_PROJECT)).status_code == 403
            # A reason is required, and unknown fields are refused: there is nowhere to put an account or a side.
            assert (await env.call("POST", json={**EMPLOYER, "reason": "short"})).status_code == 422
            for field in ("user_id", "represented_party", "rbac_role"):
                assert (await env.call("POST", json={**EMPLOYER, field: "x"})).status_code == 422
            assert (await env.call("POST", json={**EMPLOYER, "party_role": "client"})).status_code == 422

    _run(scenario)


def test_a_party_holds_its_whole_record_and_its_history(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            body = {
                "party_label": "Alpine-Delta JV", "party_role": "general_consultant", "aliases": ["General Consultant"],
                "appointments": [
                    {"role": "general_consultant", "effective_from": "2024-01-01", "document_ids": [str(CONTRACT_DOC)]},
                    {"role": "engineers_representative", "effective_from": "2025-06-01", "effective_to": "2026-05-31",
                     "authority": "Delegation under Sub-Clause 3.2, excluding determinations"},
                ],
                "representatives": [{"name": "A. Example", "designation": "Project Director", "email": "a@alpine.example",
                                     "authority": "Signs instructions", "effective_from": "2025-06-01"}],
                "reason": REASON,
            }
            made = await _register(env, body)
            assert [row["role"] for row in made["appointments"]] == ["general_consultant", "engineers_representative"]
            assert made["representatives"][0]["designation"] == "Project Director"
            key, appointment, person = (made["party_key"], made["appointments"][1]["appointment_id"],
                                        made["representatives"][0]["representative_id"])
            # A supporting document of another project is refused.
            bad = {**body, "appointments": [{"role": "engineer", "document_ids": [str(FOREIGN)]}]}
            assert (await env.call("PUT", f"/{key}", json=bad)).status_code == 422
            assert (await env.call("PUT", f"/{key}", json={**body, "appointments": [
                {"role": "engineer", "effective_from": "2026-02-01", "effective_to": "2026-01-01"}]})).status_code == 422
            # Changing keeps the identifiers of what was there, and the party's key.
            body["appointments"][1] = {**body["appointments"][1], "appointment_id": appointment, "effective_to": "2026-12-31"}
            body["representatives"][0] = {**body["representatives"][0], "representative_id": person, "active": False}
            changed = await env.call("PUT", f"/{key}", json={**body, "active": False,
                                                             "reason": "Delegation extended by the Employer's letter"})
            assert changed.status_code == 200, changed.text
            row = changed.json()
            assert row["party_key"] == key and row["active"] is False
            assert row["appointments"][1]["appointment_id"] == appointment
            assert row["appointments"][1]["effective_to"] == "2026-12-31"
            assert row["representatives"][0]["representative_id"] == person
            one = (await env.call("GET", f"/{key}")).json()
            assert [item["action"] for item in one["history"]] == ["record_changed", "registered"]
            assert one["history"][0]["before"]["appointments"][1]["effective_to"] == "2026-05-31"
            assert (await env.call("GET", "/no-such-party")).status_code == 404
            assert (await env.call("PUT", "/no-such-party", json=body)).status_code == 404
            stored = await env.db.project_party_roles.find_one({"party_key": key})
            assert not FORBIDDEN & set(stored) and stored["organization_id"] == ORG and stored["project_id"] == PROJECT

    _run(scenario)


def test_it_is_the_event_registers_party_list_and_names_are_not_shared(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch, register_on=True) as env:
            older = "/api/event-register"
            listed = await env.call("POST", "/party-roles/propose", base=older)
            assert listed.status_code == 200, listed.text
            # A role set through the older route, before any of this existed.
            set_role = await env.call("PUT", "/party-roles/smrc", base=older, json={
                "party_label": "SMRC", "party_role": "employer", "aliases": [], "reason": REASON})
            assert set_role.status_code == 200, set_role.text
            rows = {row["party_key"]: row for row in (await env.call("GET")).json()["items"]}
            assert rows["smrc"]["party_role"] == "employer" and rows["smrc"]["active"] is True
            assert rows["smrc"]["appointments"] == []
            # The fuller record is added to the same row; the key is kept.
            fuller = await env.call("PUT", "/smrc", json={"party_label": "SMRC", "party_role": "employer",
                                                          "email_domains": ["smrc.example"], "reason": REASON})
            assert fuller.status_code == 200, fuller.text
            assert await env.db.project_party_roles.count_documents({"party_key": "smrc"}) == 1
            assert {row["party_key"] for row in (await env.call("GET", "/party-roles", base=older)).json()["items"]} == set(rows)
            # "State Metro Rail Corporation Ltd." was listed as its own entry: the name cannot be taken by another record.
            taken = await env.call("PUT", "/smrc", json={**EMPLOYER, "aliases": ["SMRC"]})
            assert taken.status_code == 409 and "Merge" in taken.json()["detail"]
            merged = await env.call("POST", "/state-metro-rail/merge",
                                    json={"into_party_key": "smrc", "reason": "The same party, spelt in full"})
            assert merged.status_code == 200, merged.text
            assert "State Metro Rail Corporation Ltd." in merged.json()["aliases"]
            # Now the official name can be recorded on the one party.
            official = await env.call("PUT", "/smrc", json={**EMPLOYER, "aliases": merged.json()["aliases"]})
            assert official.status_code == 200 and official.json()["party_label"] == EMPLOYER["party_label"]
            after = (await env.call("GET")).json()["items"]
            assert "state-metro-rail" not in {row["party_key"] for row in after}
            everything = (await env.call("GET", params={"include_merged": True})).json()["items"]
            gone = next(row for row in everything if row["party_key"] == "state-metro-rail")
            assert gone["merged_into_party_key"] == "smrc" and gone["active"] is False
            # The older route no longer lists it either, and it cannot be changed or merged again.
            assert "state-metro-rail" not in {
                row["party_key"] for row in (await env.call("GET", "/party-roles", base=older)).json()["items"]}
            again = await env.call("POST", "/state-metro-rail/merge", json={"into_party_key": "smrc", "reason": REASON})
            assert again.status_code == 409
            assert (await env.call("POST", "/smrc/merge", json={"into_party_key": "smrc", "reason": REASON})).status_code == 422

    _run(scenario)


def test_preview_writes_nothing_and_apply_keeps_the_text_on_the_letter(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            jv = (await _register(env, JV))["party_key"]
            employer = (await _register(env, EMPLOYER))["party_key"]
            before = await _snapshot(env)
            preview = (await env.call("GET", "/reconciliation/preview")).json()
            assert await _snapshot(env) == before
            assert preview["registered_parties"] == 2 and preview["letters"] == 4   # the contract volume is not a letter
            assert preview["letters_that_would_change"] == 4
            mapped = {(row["side"], row["as_written"][0]["text"]): row for row in preview["mappings"]}
            assert mapped[("sender", "M/s. NORTHBANK RIVERSIDE JV")]["party_key"] == jv
            assert mapped[("recipient", "SMRC")]["party_key"] == employer
            assert mapped[("recipient", "State Metro Rail Corporation Ltd.")]["party_key"] == employer
            proposed = {(row["side"], row["as_written"][0]["text"]): row for row in preview["proposed_for_confirmation"]}
            damaged = proposed[("sender", "Northbank-Riverslde India Metro Joint Venture")]
            assert damaged["party_key"] is None and damaged["candidates"][0]["party_key"] == jv
            assert ("recipient", "Northbank-Riverslde India Metro Joint Venture") in proposed
            unresolved = {(row["side"], row["as_written"][0]["text"]) for row in preview["unresolved"]}
            assert {("sender", "Alpine Delta JV (General Consultant)"), ("sender", "The Employer"), ("recipient", "")} <= unresolved
            assert preview["sides_by_state"] == {"matched": 3, "confirmed": 0, "proposed": 2, "unresolved": 3}

            wrong = await env.call("POST", "/reconciliation/apply", json={"fingerprint": "0" * 64, "reason": REASON})
            assert wrong.status_code == 409 and await _snapshot(env) == before
            applied = await env.call("POST", "/reconciliation/apply",
                                     json={"fingerprint": preview["fingerprint"], "reason": "Previewed and checked"})
            assert applied.status_code == 200 and applied.json()["letters_written"] == 4
            first = await env.db.documents.find_one({"_id": L1})
            assert (first["from"], first["to"]) == ("M/s. NORTHBANK RIVERSIDE JV", "SMRC")
            held = first["party_identification"]
            assert held["sender"]["original"] == "M/s. NORTHBANK RIVERSIDE JV"
            assert (held["sender"]["state"], held["sender"]["party_key"], held["sender"]["party_role"]) == ("matched", jv, "contractor")
            assert not FORBIDDEN & (set(held["sender"]) | set(held["recipient"]))
            second = await env.db.documents.find_one({"_id": L2})
            assert second["party_identification"]["sender"]["state"] == "proposed"
            assert second["party_identification"]["sender"]["party_key"] is None
            # The contract volume and the other organisation's letter are untouched.
            for other in (CONTRACT_DOC, FOREIGN):
                assert "party_identification" not in await env.db.documents.find_one({"_id": other})
            # Nothing left to apply; the same fingerprint is now out of date.
            assert (await env.call("GET", "/reconciliation/preview")).json()["letters_that_would_change"] == 0
            stale = await env.call("POST", "/reconciliation/apply", json={"fingerprint": preview["fingerprint"], "reason": REASON})
            assert stale.status_code == 409

    _run(scenario)


def test_a_person_confirms_a_spelling_and_may_save_it_as_a_name(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            jv = (await _register(env, JV))["party_key"]
            await _register(env, EMPLOYER)
            preview = (await env.call("GET", "/reconciliation/preview")).json()
            await env.call("POST", "/reconciliation/apply", json={"fingerprint": preview["fingerprint"], "reason": REASON})
            shown = (await env.call("GET", f"/documents/{L2}")).json()
            assert shown["as_written"]["sender"] == "Northbank-Riverslde India Metro Joint Venture"
            assert shown["sender"]["state"] == "proposed" and shown["stored"] is True
            # Confirm for this letter only: the other letter with the same spelling still asks.
            once = await env.call("POST", f"/documents/{L2}/confirm",
                                  json={"side": "sender", "party_key": jv, "reason": "Scan damage, same letterhead"})
            assert once.status_code == 200, once.text
            assert once.json()["sender"]["state"] == "confirmed" and once.json()["alias_saved"] is False
            third = await env.db.documents.find_one({"_id": L3})
            assert third["party_identification"]["recipient"]["state"] == "proposed"
            # Confirm and keep the spelling: the list gains the name and the other letter resolves.
            kept = await env.call("POST", f"/documents/{L3}/confirm", json={
                "side": "recipient", "party_key": jv, "save_as_alias": True, "reason": "Scan damage, same letterhead"})
            assert kept.status_code == 200 and kept.json()["alias_saved"] is True
            party = (await env.call("GET", f"/{jv}")).json()
            assert "Northbank-Riverslde India Metro Joint Venture" in party["aliases"]
            assert party["history"][0]["action"] == "alias_saved"
            assert party["history"][0]["after"]["from_document_id"] == str(L3)
            # The text on the letters is as it was.
            for letter in (L2, L3):
                row = await env.db.documents.find_one({"_id": letter})
                assert "Riverslde" in (row["from"] + str(row["to"]))
            # A person may say a name is no registered party; that answer is kept across reconciliations.
            none = await env.call("POST", f"/documents/{L4}/confirm",
                                  json={"side": "sender", "party_key": None, "reason": "Unsigned internal note"})
            assert none.status_code == 200 and "not_a_registered_party" in none.json()["sender"]["flags"]
            assert (await env.call("POST", f"/documents/{L4}/confirm", json={
                "side": "sender", "party_key": None, "save_as_alias": True, "reason": REASON})).status_code == 422
            await env.call("PUT", f"/{jv}", json={**JV, "aliases": party["aliases"], "short_name": "NBR JV", "reason": REASON})
            kept_answers = {str(row["_id"]): row["party_identification"]["sender"] async for row in env.db.documents.find(
                {"_id": {"$in": [L2, L4]}})}
            assert kept_answers[str(L2)]["state"] == "confirmed" and kept_answers[str(L2)]["party_key"] == jv
            assert kept_answers[str(L4)]["state"] == "confirmed" and kept_answers[str(L4)]["party_key"] is None
            again = (await env.call("GET", "/reconciliation/preview")).json()
            assert again["sides_by_state"]["confirmed"] == 3 and again["letters_that_would_change"] == 0
            # Not a letter of this project.
            for foreign in (FOREIGN, CONTRACT_DOC):
                assert (await env.call("GET", f"/documents/{foreign}")).status_code == 404

    _run(scenario)


def test_capacity_letter_number_and_an_empty_name_are_a_persons_answer_per_letter(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            jv = (await _register(env, {**JV, "letter_number_prefixes": ["NRJV/"]}))["party_key"]
            # One organisation, two roles: the Employer, whose officer is the Engineer.
            employer = (await _register(env, {**EMPLOYER, "letter_number_prefixes": ["SMRC/"], "appointments": [
                {"role": "employer"}, {"role": "engineer", "authority": "Project Director as the Engineer"}]}))["party_key"]
            odd = ObjectId()
            await env.db.documents.insert_one({
                "_id": odd, "organization_id": ORG, "project_id": PROJECT, "uploadType": "letter", "status": "completed",
                "lifecycle_state": "active", "letterNo": "SMRC/9", "from": "M/s. NORTHBANK RIVERSIDE JV", "to": None,
                "date": "2026-03-20", "created_at": datetime.utcnow(), "updated_at": datetime.utcnow()})
            preview = (await env.call("GET", "/reconciliation/preview")).json()
            await env.call("POST", "/reconciliation/apply", json={"fingerprint": preview["fingerprint"], "reason": REASON})

            # The name says the Contractor, the letter's own number says the Employer: nobody is matched.
            sender = (await env.db.documents.find_one({"_id": odd}))["party_identification"]["sender"]
            assert sender["state"] == "unresolved" and sender["party_key"] is None
            assert "letter_number_disagrees" in sender["flags"] and sender["candidates"][0]["party_key"] == jv
            assert (await env.db.documents.find_one({"_id": L1}))["party_identification"]["sender"]["state"] == "matched"
            # A person's answer for that letter wins over the name and stays when the list changes.
            chosen = await env.call("POST", f"/documents/{odd}/confirm",
                                    json={"side": "sender", "party_key": employer, "reason": "Signed by the Employer"})
            assert chosen.status_code == 200, chosen.text

            # The name does not say in which capacity the organisation wrote.
            first = (await env.db.documents.find_one({"_id": L1}))["party_identification"]["recipient"]
            assert first["party_role"] == "employer" and "several_roles_held" in first["flags"]
            as_engineer = await env.call("POST", f"/documents/{L1}/confirm", json={
                "side": "recipient", "party_key": employer, "capacity": "engineer", "reason": "Addressed to the Engineer"})
            assert as_engineer.status_code == 200, as_engineer.text
            assert as_engineer.json()["recipient"]["party_role"] == "engineer"
            # A capacity the party is not registered in is refused, and so is one with no party.
            assert (await env.call("POST", f"/documents/{L1}/confirm", json={
                "side": "recipient", "party_key": employer, "capacity": "contractor", "reason": REASON})).status_code == 409
            assert (await env.call("POST", f"/documents/{L1}/confirm", json={
                "side": "recipient", "party_key": None, "capacity": "engineer", "reason": REASON})).status_code == 422

            # A letter with no name on it can be given its party, and nothing can be saved as a name from it.
            empty = await env.call("POST", f"/documents/{odd}/confirm",
                                   json={"side": "recipient", "party_key": jv, "reason": "Read from the letter body"})
            assert empty.status_code == 200 and empty.json()["recipient"]["original"] is None
            before = (await env.call("GET", f"/{jv}")).json()["aliases"]
            refused = await env.call("POST", f"/documents/{L4}/confirm", json={
                "side": "recipient", "party_key": jv, "save_as_alias": True, "reason": REASON})
            assert refused.status_code == 422
            assert (await env.call("GET", f"/{jv}")).json()["aliases"] == before
            assert "party_identification" not in await env.db.documents.find_one({"_id": L4}) or \
                (await env.db.documents.find_one({"_id": L4}))["party_identification"]["recipient"]["state"] != "confirmed"

            # The list changes; each answer a person gave stands, and the other letters keep their own role.
            await env.call("PUT", f"/{jv}", json={**JV, "letter_number_prefixes": ["NRJV/"], "short_name": "NBR JV",
                                                  "reason": REASON})
            row = await env.db.documents.find_one({"_id": odd})
            assert row["party_identification"]["sender"]["party_key"] == employer
            assert row["party_identification"]["recipient"]["party_key"] == jv and row["from"].startswith("M/s.")
            assert (await env.db.documents.find_one({"_id": L1}))["party_identification"]["recipient"]["party_role"] == "engineer"
            assert (await env.db.documents.find_one({"_id": L2}))["party_identification"]["recipient"]["party_role"] == "employer"
            assert (await env.call("GET", f"/{jv}")).json()["letter_number_prefixes"] == ["NRJV/"]

    _run(scenario)


def test_a_letter_processed_after_registration_is_identified_and_a_contract_never_is(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            from rbac_backend.services.contractual_parties.service import ContractualPartyService

            service = ContractualPartyService(env.db)
            # No party registered: the letter is left alone.
            assert await service.identify_document(L1) is None
            assert "party_identification" not in await env.db.documents.find_one({"_id": L1})
            jv = (await _register(env, JV))["party_key"]
            found = await service.identify_document(str(L1))
            assert found["sender"]["party_key"] == jv and found["recipient"]["state"] == "unresolved"
            row = await env.db.documents.find_one({"_id": L1})
            assert row["from"] == "M/s. NORTHBANK RIVERSIDE JV" and row["party_identification"]["sender"]["decided_by"] == "rule"
            assert await service.identify_document(CONTRACT_DOC) is None
            assert "party_identification" not in await env.db.documents.find_one({"_id": CONTRACT_DOC})
            assert await service.identify_document("not-an-id") is None
            # Registering the Employer brings the letters that were identified in line; others wait for a preview.
            await _register(env, EMPLOYER)
            assert (await env.db.documents.find_one({"_id": L1}))["party_identification"]["recipient"]["state"] == "matched"
            assert "party_identification" not in await env.db.documents.find_one({"_id": L2})

    _run(scenario)


def test_the_same_company_has_its_own_role_in_another_project(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            here = await _register(env, JV)
            await env.db.users.update_one({"_id": "user-orgadmin"}, {"$addToSet": {"projects": SIBLING}})
            there = await _register(env, {**JV, "party_role": "subcontractor"}, project=SIBLING)
            assert here["party_key"] == there["party_key"]
            assert (await env.call("GET")).json()["items"][0]["party_role"] == "contractor"
            assert (await env.call("GET", project=SIBLING)).json()["items"][0]["party_role"] == "subcontractor"
            assert await env.db.project_party_roles.count_documents({"party_key": here["party_key"]}) == 2
            # The sibling project has no letters: its preview sees none of this project's.
            assert (await env.call("GET", "/reconciliation/preview", project=SIBLING)).json()["letters"] == 0

    _run(scenario)
