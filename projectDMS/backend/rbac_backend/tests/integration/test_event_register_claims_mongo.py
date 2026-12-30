"""Phase 5: links between events and claims or variations, and the Potential Claims Register.

Through the real routes and a real database. Opt-in: set
``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

import httpx
import pytest

from rbac_backend.tests.integration.test_event_register_mongo import (
    BASE, KEY, ORG, OTHER_ORG, OTHER_PROJECT, PROJECT, SIBLING, _env, _run, _token,
)

pytestmark = pytest.mark.integration
REASON = "Checked against the letters of March 2026"
CHRONOLOGY_ROLE = "role-chronology-only"


async def post(env: Any, path: str, json: Optional[Dict[str, Any]] = None, name: Optional[str] = "orgadmin", *,
               org: str = ORG, project: str = PROJECT) -> httpx.Response:
    headers = {"X-Org-Id": org, "X-Proj-Id": project}
    if name:
        headers["Authorization"] = f"Bearer {_token(name)}"
    return await env._client.post(f"/api{BASE}{path}", headers=headers, json=json or {})


async def _people_and_records(env: Any) -> None:
    now = datetime.utcnow()
    await env.db.roles.insert_one({
        "_id": CHRONOLOGY_ROLE, "name": "Chronology Editor", "scope": "organization", "is_active": True,
        "is_system": False, "created_at": now, "updated_at": now,
        "permissions": ["dms.document.view", "dms.chronology.view", "dms.chronology.edit", "dms.chronology.verify"]})
    await env.db.users.insert_many([
        {"_id": f"user-{name}", "email": f"{name}@example.com", "username": name, "disabled": False,
         "account_type": "client_user", "roles": [role], "organization_id": ORG, "organizations": [ORG],
         "projects": [PROJECT]}
        for name, role in (("second", "orgadmin"), ("chronologist", CHRONOLOGY_ROLE))])
    await env.db.claims.insert_many([
        {"_id": "claim-1", "organization_id": ORG, "project_id": PROJECT, "title": "EOT claim no. 1"},
        {"_id": "claim-sibling", "organization_id": ORG, "project_id": SIBLING, "title": "Other project"},
        {"_id": "claim-foreign", "organization_id": OTHER_ORG, "project_id": OTHER_PROJECT, "title": "Other client"},
    ])
    await env.db.variations.insert_one(
        {"_id": "var-1", "organization_id": ORG, "project_id": PROJECT, "title": "Variation 7"})


async def _engage(env: Any, party: str = "contractor", revision: int = 1) -> None:
    await env.db.project_engagements.update_one(
        dict(KEY), {"$set": {"represented_party": party, "revision": revision}}, upsert=True)


def test_an_event_is_linked_to_a_claim_of_its_own_project_in_neutral_words_only(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _people_and_records(env)
            seeded = await env.event_with_statement()
            code, development_id = seeded["event"]["event_code"], seeded["development"]["development_id"]
            body = {"target_type": "claim", "target_id": "claim-1", "relation": "relates_to",
                    "basis_development_ids": [development_id]}
            # Closed to a stranger, to an account without the permission, and to another organisation.
            assert (await post(env, f"/events/{code}/record-links", body, name=None)).status_code == 401
            assert (await post(env, f"/events/{code}/record-links", body, name="member")).status_code == 403
            assert (await post(env, f"/events/{code}/record-links", body, name="otherorgadmin",
                               org=OTHER_ORG, project=OTHER_PROJECT)).status_code == 404
            # No relation says caused, established or entitled, and no outcome can be typed in.
            for relation in ("causes_delay", "establishes_entitlement", "entitles", "responsible_for"):
                assert (await post(env, f"/events/{code}/record-links", {**body, "relation": relation})).status_code == 422
            assert (await post(env, f"/events/{code}/record-links", {**body, "entitlement": "yes"})).status_code == 422
            # A claim of another project or another client is not there to be linked.
            for foreign in ("claim-sibling", "claim-foreign", "no-such-claim"):
                refused = await post(env, f"/events/{code}/record-links", {**body, "target_id": foreign})
                assert refused.status_code == 404, foreign
            assert (await post(env, f"/events/{code}/record-links",
                               {**body, "basis_development_ids": ["not-of-this-event"]})).status_code == 422
            made = await post(env, f"/events/{code}/record-links", body)
            assert made.status_code == 200, made.text
            link = made.json()
            assert link["origin"] == "person" and link["proposed_by"] == "user-orgadmin"
            assert link["review_state"] == "unreviewed" and "does not establish" in link["what_this_is"]
            assert (await post(env, f"/events/{code}/record-links", body)).status_code == 409
            # The claim itself is untouched.
            assert await env.db.claims.find_one({"_id": "claim-1"}) == {
                "_id": "claim-1", "organization_id": ORG, "project_id": PROJECT, "title": "EOT claim no. 1"}
            # Nothing was written to the evidence links that travel to drafting.
            assert await env.db.event_links.count_documents({}) == 0

            def grouped(payload: Dict[str, Any]) -> Dict[str, int]:
                return {group["key"]: group["total"] for group in payload["groups"]}

            # Live working shows the proposal; the reviewed reading waits for a person; evidence grade for two.
            await post(env, f"/developments/{development_id}/review")
            assert grouped((await env.get("/views/claim")).json()) == {"claim claim-1": 1}
            assert grouped((await env.get("/views/claim", params={"reading": "reviewed"})).json()) == {}
            assert (await post(env, f"/record-links/{link['link_id']}/verify", name="second")).status_code == 409
            assert (await post(env, f"/record-links/{link['link_id']}/review")).json()["review_state"] == "reviewed"
            assert grouped((await env.get("/views/claim", params={"reading": "reviewed"})).json()) == {"claim claim-1": 1}
            assert (await post(env, f"/record-links/{link['link_id']}/verify")).status_code == 409
            assert (await post(env, f"/record-links/{link['link_id']}/verify", name="second")).json()["review_state"] == "verified"
            listed = (await env.get("/record-links", params={"target_type": "claim", "target_id": "claim-1"})).json()
            assert listed["total"] == 1 and listed["items"][0]["verified_by"] == "user-second"
            # Withdrawn: gone from the views, kept in the history.
            assert (await post(env, f"/record-links/{link['link_id']}/withdraw", {"reason": "x"})).status_code == 422
            gone = await post(env, f"/record-links/{link['link_id']}/withdraw", {"reason": REASON})
            assert gone.status_code == 200 and gone.json()["state"] == "withdrawn"
            assert grouped((await env.get("/views/claim")).json()) == {}
            history = (await env.get(f"/revisions/record_link/{link['link_id']}")).json()["items"]
            assert [row["action"] for row in history] == ["linked", "reviewed", "verified", "withdrawn"]

    _run(scenario)


def test_links_follow_an_event_through_a_merge_and_come_back_with_an_unmerge(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _people_and_records(env)
            kept = (await env.event_with_statement())["event"]
            absorbed = await env.store.create_event(KEY, title="Late possession of Station 4", origin="rule")
            for code in (kept["event_code"], absorbed["event_code"]):
                made = await post(env, f"/events/{code}/record-links",
                                  {"target_type": "variation", "target_id": "var-1", "relation": "relates_to"})
                assert made.status_code == 200, made.text
            only_absorbed = await post(env, f"/events/{absorbed['event_code']}/record-links",
                                       {"target_type": "claim", "target_id": "claim-1", "relation": "supports_claim"})
            assert only_absorbed.status_code == 200
            merged = await post(env, f"/events/{absorbed['event_code']}/merge", {"into": kept["event_code"], "reason": REASON})
            assert merged.status_code == 200, merged.text
            after = (await env.get("/record-links", params={"reference": kept["event_code"]})).json()["items"]
            assert sorted((row["target_type"], row["relation"]) for row in after) == [
                ("claim", "supports_claim"), ("variation", "relates_to")]
            assert (await post(env, f"/events/{absorbed['event_code']}/unmerge", {"reason": REASON})).status_code == 200
            back = (await env.get("/record-links", params={"reference": absorbed["event_code"]})).json()["items"]
            assert sorted((row["target_type"], row["relation"]) for row in back) == [
                ("claim", "supports_claim"), ("variation", "relates_to")]
            stayed = (await env.get("/record-links", params={"reference": kept["event_code"]})).json()["items"]
            assert [(row["target_type"], row["relation"]) for row in stayed] == [("variation", "relates_to")]

    _run(scenario)


def test_the_potential_claims_register_needs_the_represented_party_and_the_claims_permission(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _people_and_records(env)
            seeded = await env.event_with_statement()
            code, development_id = seeded["event"]["event_code"], seeded["development"]["development_id"]
            body = {"title": "Possible extension of time for late handover", "event_references": [code],
                    "supporting_development_ids": [development_id],
                    "potential_time_exposure": [{"value": 14, "unit": "days", "note": "Station 4 only"}],
                    "evidence_gaps": ["No handover record for Station 4"], "recommended_actions": ["Give notice"]}
            # No record of whom the organisation represents: nothing to read, nothing can be prepared.
            assert (await env.get("/potential-claims")).json() == {"represented_party_recorded": False, "items": [], "total": 0}
            assert (await post(env, "/potential-claims", body)).status_code == 409
            # The Engineer is not a claiming party.
            await _engage(env, "engineer")
            assert (await post(env, "/potential-claims", body)).status_code == 409
            await _engage(env, "contractor")
            # A perspective, an outcome or an entitlement cannot be typed in.
            for field, value in (("perspective", "employer_counterclaim"), ("entitlement", "established"),
                                 ("status", "determined"), ("linked_claim_id", "claim-1")):
                assert (await post(env, "/potential-claims", {**body, field: value})).status_code == 422, field
            # Records of another project cannot be named.
            assert (await post(env, "/potential-claims", {**body, "event_references": ["EVT-NOPE-000001"]})).status_code == 404
            assert (await post(env, "/potential-claims", {**body, "supporting_development_ids": ["nope"]})).status_code == 422
            # The chronology permissions do not open the register, to read or to write.
            assert (await env.get("/potential-claims", name="chronologist")).status_code == 403
            assert (await post(env, "/potential-claims", body, name="chronologist")).status_code == 403
            assert (await post(env, "/potential-claims", body, name=None)).status_code == 401
            assert (await post(env, "/potential-claims", body, name="otherorgadmin")).status_code in {403, 404}
            made = await post(env, "/potential-claims", body)
            assert made.status_code == 200, made.text
            claim = made.json()
            identifier = claim["potential_claim_uuid"]
            assert claim["perspective"] == "contractor_claim" and claim["assessed_by"] == "user-orgadmin"
            assert claim["potential_time_exposure"][0]["basis"] == "assessed"
            assert claim["potential_time_exposure"][0]["entered_by"] == "user-orgadmin"
            assert "Not a submitted" in claim["what_this_is"]
            # It is in no shared reading: events, views, links, lifecycle, the event's own history.
            for path in ("/events", f"/events/{code}", "/views/master", "/views/claim", "/views/pending", "/record-links",
                         f"/revisions/event/{seeded['event']['event_uuid']}"):
                text = (await env.get(path)).text
                assert identifier not in text and "Possible extension of time" not in text, path
                assert identifier not in (await env.get(path, name="chronologist")).text, path
            # Its history is read under the claims permission only.
            assert (await env.get(f"/revisions/potential_claim/{identifier}", name="chronologist")).status_code == 403
            assert (await env.get(f"/revisions/potential_claim/{identifier}")).status_code == 200
            # Another organisation, and a sibling project of the same organisation, see nothing.
            assert identifier not in (await env.get("/potential-claims", name="otherorgadmin", org=OTHER_ORG,
                                                    project=OTHER_PROJECT)).text
            assert (await env.get("/potential-claims", project=SIBLING)).json()["total"] == 0
            # Review is by a different person; a change returns it to unreviewed.
            assert (await post(env, f"/potential-claims/{identifier}/review")).status_code == 409
            reviewed = await post(env, f"/potential-claims/{identifier}/review", name="second")
            assert reviewed.status_code == 200 and reviewed.json()["review_state"] == "reviewed"
            changed = await post(env, f"/potential-claims/{identifier}/change",
                                 {"reason": REASON, "contrary_development_ids": [development_id]})
            assert changed.status_code == 200, changed.text
            assert changed.json()["review_state"] == "unreviewed" and changed.json()["revision"] == 3
            # It becomes a submitted claim only by pointing at a claim of this project that exists.
            for foreign in ("claim-sibling", "claim-foreign"):
                assert (await post(env, f"/potential-claims/{identifier}/link-claim",
                                   {"claim_id": foreign, "reason": REASON})).status_code == 404
            linked = await post(env, f"/potential-claims/{identifier}/link-claim", {"claim_id": "claim-1", "reason": REASON})
            assert linked.status_code == 200 and linked.json()["linked_claim_id"] == "claim-1"
            assert "potential" not in str(await env.db.claims.find_one({"_id": "claim-1"}))
            # The represented party changes: the assessment is kept, not shown by default and cannot be changed.
            await _engage(env, "employer", revision=2)
            now = (await env.get("/potential-claims")).json()
            assert now["total"] == 0 and now["prepared_under_an_earlier_record"] == 1
            assert (await env.get("/potential-claims", params={"include_earlier": True})).json()["total"] == 1
            assert (await post(env, f"/potential-claims/{identifier}/change",
                               {"reason": REASON, "title": "Other"})).status_code == 409
            fresh = await post(env, "/potential-claims", {"title": "Possible delay damages"})
            assert fresh.status_code == 200 and fresh.json()["perspective"] == "employer_counterclaim"
            withdrawn = await post(env, f"/potential-claims/{fresh.json()['potential_claim_uuid']}/withdraw", {"reason": REASON})
            assert withdrawn.status_code == 200 and withdrawn.json()["state"] == "withdrawn"

    _run(scenario)
