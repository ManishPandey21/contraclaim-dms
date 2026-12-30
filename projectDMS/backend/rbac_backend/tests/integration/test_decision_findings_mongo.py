"""Passages and findings of a decision, on a real database through the real routes.

Real HTTP, real JWT, real Mongo and the real policy chain; no dependency is
overridden. What it pins:

* passages are recorded only from a source-verified decision, by a role that
  may classify that kind; a staff allocation and an ordinary member record,
  verify and link nothing but can read;
* a recorded passage is an unverified reading; a different person verifies it
  and only then is a finding relied on; the recorder cannot verify their own;
* a recited submission stays the party's position even when verified;
* a correction is a new revision that the corrector cannot verify;
* a stay of the decision takes its findings out of reliance without changing
  them, and lifting it brings them back;
* links to a clause, a document, a claim and a Key Reply Point are made only
  within the project, a clause only when authorised, and change nothing in
  the record linked to; the findings linked to a claim can be listed from it;
* nothing of another project is listed, opened or changed.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict

import pytest
from bson import ObjectId

from rbac_backend.tests.integration import test_decision_documents_mongo as base
from rbac_backend.tests.integration.test_decision_documents_mongo import (
    AWARD,
    BASE,
    CHECKED,
    DETERMINATION,
    ORDER,
    ORDER_DOC,
    ORG,
    OTHER_ORG,
    OTHER_PROJECT,
    PROJECT,
    Env,
    _run,
)

pytestmark = pytest.mark.integration

FINDINGS = "/decision-findings"
PASSAGE = {"passage_kind": "finding", "page_start": 41, "paragraph": "212", "outcome": "allowed",
           "text": "The Tribunal finds that the Employer failed to give access to the Site by the date stated."}
NOTE = {"note": "Compared with paragraph 212 of the signed award"}
REFERS = "Paragraph 212 refers to it expressly"


@asynccontextmanager
async def _env(monkeypatch) -> AsyncIterator[Env]:
    from rbac_backend.routers import decision_findings

    async with base._env(monkeypatch, extra_routers=(decision_findings.router,)) as env:
        await env.db.contract_clauses.insert_many([
            {"clause_uid": "c-2.1", "org_id": ORG, "project_id": PROJECT, "clause_no": "2.1", "document_id": "vol-2",
             "is_current": True, "is_authorised_for_ai": True},
            {"clause_uid": "c-8.4", "org_id": ORG, "project_id": PROJECT, "clause_no": "8.4", "document_id": "vol-2",
             "is_current": True, "is_authorised_for_ai": False},
            {"clause_uid": "c-else", "org_id": OTHER_ORG, "project_id": OTHER_PROJECT, "clause_no": "2.1",
             "is_current": True, "is_authorised_for_ai": True},
        ])
        await env.db.claims.insert_many([
            {"_id": "claim-4", "organization_id": ORG, "project_id": PROJECT, "claim_ref": "CL-04", "status": "submitted"},
            {"_id": "claim-x", "organization_id": OTHER_ORG, "project_id": OTHER_PROJECT, "claim_ref": "CL-99"},
        ])
        await env.db.documents.update_one(
            {"_id": ObjectId(ORDER_DOC)}, {"$set": {"key_reply_points": ["Dispute the access date", "Reserve cost"]}})
        yield env


async def _recorded(env: Env, decision: Dict[str, Any], name: str = "orgadmin", **changes: Any) -> Dict[str, Any]:
    made = await env.call("POST", f"{BASE}/{decision['decision_id']}/findings", name, json={**PASSAGE, **changes})
    assert made.status_code == 201, made.text
    return made.json()


async def _verified(env: Env, decision: Dict[str, Any], **changes: Any) -> Dict[str, Any]:
    made = await _recorded(env, decision, **changes)
    done = await env.call("POST", f"{FINDINGS}/{made['finding_id']}/verify", "orgadmin2", json=NOTE)
    assert done.status_code == 200, done.text
    return done.json()


def test_a_finding_is_recorded_from_a_verified_decision_and_verified_by_another_person(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            unverified = await env.classified(ORDER)
            early = await env.call("POST", f"{BASE}/{unverified['decision_id']}/findings", json=PASSAGE)
            assert early.status_code == 409 and "verified" in early.json()["detail"], early.text

            award = await env.verified(AWARD)
            url = f"{BASE}/{award['decision_id']}/findings"
            for name in ("projectadmin", "staff", "member"):
                assert (await env.call("POST", url, name, json=PASSAGE)).status_code == 403, name
            assert (await env.call("POST", url, json={**PASSAGE, "passage_kind": "established_fact"})).status_code == 422
            assert await env.db.decision_findings.count_documents({}) == 0

            made = await _recorded(env, award)
            assert made["status"] == "recorded_unverified" and made["standing"]["kind"] == "unverified_reading"
            assert made["standing"]["ai_reliance"] is False and made["attributed_to"] == AWARD["issuing_authority"]
            stored = await env.db.decision_findings.find_one({"finding_id": made["finding_id"]})
            assert "standing" not in stored and stored["project_id"] == PROJECT
            assert (await env.call("POST", url, "orgadmin2", json=PASSAGE)).status_code == 409

            verify = f"{FINDINGS}/{made['finding_id']}/verify"
            own = await env.call("POST", verify, "orgadmin", json=NOTE)
            assert own.status_code == 403 and "different person" in own.json()["detail"], own.text
            for name in ("projectadmin", "staff", "member"):
                assert (await env.call("POST", verify, name, json=NOTE)).status_code == 403, name
            done = await env.call("POST", verify, "orgadmin2", json=NOTE)
            assert done.status_code == 200, done.text
            assert done.json()["standing"]["kind"] == "tribunal_or_court_finding"
            assert done.json()["standing"]["is_finding"] is True and done.json()["standing"]["ai_reliance"] is True
            assert (await env.call("POST", verify, "superadmin", json=NOTE)).status_code == 409

            # Readers see the passage with its standing; they change nothing.
            for name in ("member", "staff"):
                listed = await env.call("GET", url, name)
                assert listed.status_code == 200 and listed.json()[0]["standing"]["ai_reliance"] is True, name
            history = (await env.call("GET", f"{FINDINGS}/{made['finding_id']}", "member")).json()["history"]
            assert [row["action"] for row in history] == ["recorded", "verified"]
            assert await env.db.audit_events.count_documents({"action": "decision_finding.verified"}) == 1

            # A Project Admin records from an Engineer's determination; it is never a tribunal finding.
            determination = await env.classified(DETERMINATION, "projectadmin")
            await env.call("POST", f"{BASE}/{determination['decision_id']}/verify-source", "projectadmin2",
                           json={"method": "signed_original", "note": CHECKED})
            read = await _recorded(env, determination, "projectadmin", passage_kind="operative_decision",
                                   outcome="partly_allowed",
                                   text="The Engineer determines an extension of time of 21 days.")
            seen = await env.call("POST", f"{FINDINGS}/{read['finding_id']}/verify", "projectadmin2", json=NOTE)
            assert seen.status_code == 200 and seen.json()["standing"]["kind"] == "engineers_determination", seen.text

    _run(scenario)


def test_a_submission_stays_a_position_and_a_correction_needs_a_fresh_verification(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.verified(AWARD)
            recited = await _verified(env, award, passage_kind="party_submission", outcome="not_stated",
                                      attributed_to="Contractor JV",
                                      text="The Claimant submits that access to the Site was given 140 days late.")
            assert recited["standing"]["kind"] == "party_position" and recited["standing"]["ai_reliance"] is False
            unnamed = await env.call("POST", f"{BASE}/{award['decision_id']}/findings",
                                     json={**PASSAGE, "passage_kind": "party_submission", "outcome": "not_stated",
                                           "text": "The Respondent submits that the delay was the Contractor's own."})
            assert unnamed.status_code == 422, unnamed.text

            finding = await _verified(env, award)
            url = f"{FINDINGS}/{finding['finding_id']}"
            fixed = await env.call("POST", f"{url}/correct", "orgadmin2",
                                   json={"reason": "The passage is on page 42, not 41", "page_start": 42})
            assert fixed.status_code == 200, fixed.text
            assert fixed.json()["revision"] == 2 and fixed.json()["status"] == "recorded_unverified"
            assert fixed.json()["standing"]["ai_reliance"] is False
            assert (await env.call("POST", f"{url}/verify", "orgadmin2", json=NOTE)).status_code == 403
            again = await env.call("POST", f"{url}/verify", "superadmin", json=NOTE)
            assert again.status_code == 200 and again.json()["verification"]["revision"] == 2, again.text

            gone = await env.call("POST", f"{url}/withdraw", json={"reason": "Recorded against the wrong award"})
            assert gone.status_code == 200 and gone.json()["standing"]["ai_reliance"] is False, gone.text
            listed = (await env.call("GET", f"{BASE}/{award['decision_id']}/findings")).json()
            assert [row["finding_id"] for row in listed] == [recited["finding_id"]]
            assert await env.db.decision_findings.count_documents({}) == 2

    _run(scenario)


def test_a_stay_takes_findings_out_of_reliance_without_changing_them(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.verified(AWARD)
            finding = await _verified(env, award)
            order = await env.verified(ORDER)
            url = f"{BASE}/{award['decision_id']}/subsequent"
            body = {"by_decision_id": order["decision_id"], "effect": "stayed",
                    "note": "Operation of the award stayed, paragraph 12"}
            assert (await env.call("POST", url, json=body)).status_code == 200
            now = (await env.call("GET", f"{FINDINGS}/{finding['finding_id']}")).json()
            assert now["status"] == "verified" and now["standing"]["is_finding"] is True
            assert now["standing"]["ai_reliance"] is False and now["standing"]["legal_status"] == "stayed"
            assert (await env.call("POST", url, json={**body, "effect": "stay_lifted"})).status_code == 200
            back = (await env.call("GET", f"{FINDINGS}/{finding['finding_id']}")).json()
            assert back["standing"]["ai_reliance"] is True
            stored = await env.db.decision_findings.find_one({"finding_id": finding["finding_id"]})
            assert stored["revision"] == 1 and stored["status"] == "verified"

    _run(scenario)


def test_links_stay_in_the_project_and_change_nothing_they_point_to(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.verified(AWARD)
            finding = await _verified(env, award)
            url = f"{FINDINGS}/{finding['finding_id']}/links"
            claim_before = await env.db.claims.find_one({"_id": "claim-4"})
            clause_before = await env.db.contract_clauses.find_one({"clause_uid": "c-2.1"})

            for name in ("projectadmin", "staff", "member"):
                refused = await env.call("POST", url, name, json={"target_type": "claim", "target_id": "claim-4", "note": REFERS})
                assert refused.status_code == 403, name
            for target_type, target_id in (("contract_clause", "c-else"), ("claim", "claim-x"), ("claim", "none"),
                                           ("document", base.ELSEWHERE_DOC)):
                absent = await env.call("POST", url, json={"target_type": target_type, "target_id": target_id, "note": REFERS})
                assert absent.status_code == 404, (target_type, absent.text)
            unauthorised = await env.call("POST", url, json={"target_type": "contract_clause", "target_id": "c-8.4", "note": REFERS})
            assert unauthorised.status_code == 409, unauthorised.text
            assert (await env.call("POST", url, json={"target_type": "assertion", "target_id": "a", "note": REFERS})).status_code == 422

            for body in ({"target_type": "contract_clause", "target_id": "c-2.1"},
                         {"target_type": "document", "target_id": ORDER_DOC},
                         {"target_type": "claim", "target_id": "claim-4"},
                         {"target_type": "key_reply_point", "target_id": ORDER_DOC, "index": 1}):
                linked = await env.call("POST", url, json={**body, "note": REFERS})
                assert linked.status_code == 201, linked.text
            links = linked.json()["links"]
            assert [item["target_type"] for item in links] == ["contract_clause", "document", "claim", "key_reply_point"]
            assert links[0]["label"] == "Clause 2.1" and links[3]["label"] == "Reserve cost"
            assert linked.json()["status"] == "verified"
            assert await env.db.claims.find_one({"_id": "claim-4"}) == claim_before
            assert await env.db.contract_clauses.find_one({"clause_uid": "c-2.1"}) == clause_before

            on_claim = await env.call("GET", FINDINGS, "member", params={"target_type": "claim", "target_id": "claim-4"})
            assert [row["finding_id"] for row in on_claim.json()] == [finding["finding_id"]]
            removed = await env.call("POST", f"{url}/{links[2]['link_id']}/remove", "orgadmin2",
                                     json={"reason": "The paragraph concerns claim 5"})
            assert removed.status_code == 200 and len(removed.json()["links"]) == 3, removed.text
            assert (await env.call("GET", FINDINGS, params={"target_type": "claim", "target_id": "claim-4"})).json() == []

            there = {"org": OTHER_ORG, "project": OTHER_PROJECT}
            assert (await env.call("GET", FINDINGS, "otherorgadmin", **there)).json() == []
            for method, path, body in (("GET", f"{FINDINGS}/{finding['finding_id']}", None),
                                       ("POST", f"{FINDINGS}/{finding['finding_id']}/verify", NOTE),
                                       ("GET", f"{BASE}/{award['decision_id']}/findings", None)):
                assert (await env.call(method, path, "otherorgadmin", json=body, **there)).status_code == 404, path
            crossed = await env.call("GET", FINDINGS, "otherorgadmin")
            assert crossed.status_code in (403, 404), crossed.text

    _run(scenario)


def test_system_proposals_are_read_only_by_the_classifying_role_and_store_nothing(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            unverified = await env.classified(ORDER)
            early = await env.call("GET", f"{BASE}/{unverified['decision_id']}/finding-candidates")
            assert early.status_code == 409, early.text

            award = await env.verified(AWARD)
            url = f"{BASE}/{award['decision_id']}/finding-candidates"
            for name in ("projectadmin", "staff", "member"):
                assert (await env.call("GET", url, name)).status_code == 403, name
            elsewhere = await env.call("GET", url, "otherorgadmin", org=OTHER_ORG, project=OTHER_PROJECT)
            assert elsewhere.status_code == 404, elsewhere.text

            # The seeded document has no published page evidence: the route says so and guesses nothing.
            answer = await env.call("GET", url)
            assert answer.status_code == 200, answer.text
            body = answer.json()
            assert body["candidates"] == [] and "not available" in body["unavailable"]
            assert body["detector"] == "decision_passages.v1"
            assert await env.db.decision_findings.count_documents({}) == 0

            # A passage recorded from a proposal keeps that origin and is still an unverified reading.
            made = await _recorded(env, award, proposal={"detector": "decision_passages.v1", "rule": "finds_holds_or_concludes"})
            assert made["origin"] == "system_proposal" and made["status"] == "recorded_unverified"
            assert made["standing"]["ai_reliance"] is False
            own = await env.call("POST", f"{FINDINGS}/{made['finding_id']}/verify", json=NOTE)
            assert own.status_code == 403, own.text
            plain = await _recorded(env, award, text="The Tribunal directs the Respondent to pay the sum within 60 days.",
                                    passage_kind="operative_decision")
            assert plain["origin"] == "person"

    _run(scenario)


def test_link_targets_offer_only_this_projects_records_of_a_kind_the_person_may_link(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            award = await env.verified(AWARD)
            made = await _recorded(env, award)
            url = f"{FINDINGS}/{made['finding_id']}/link-targets"

            async def offered(kind: str, q: str = "", name: str = "orgadmin") -> Any:
                return await env.call("GET", url, name, params={"target_type": kind, "q": q})

            for name in ("projectadmin", "staff", "member"):
                assert (await offered("claim", name=name)).status_code == 403, name
            elsewhere = await env.call("GET", url, "otherorgadmin", org=OTHER_ORG, project=OTHER_PROJECT,
                                       params={"target_type": "claim"})
            assert elsewhere.status_code == 404, elsewhere.text
            assert (await offered("party_assertion")).status_code == 422

            clauses = (await offered("contract_clause")).json()
            assert [c["target_id"] for c in clauses] == ["c-2.1"]  # not the unauthorised one, not another project's
            claims = (await offered("claim", "cl-0")).json()
            assert [(c["target_id"], c["label"]) for c in claims] == [("claim-4", "CL-04")]
            assert (await offered("claim", "CL-99")).json() == []
            assert (await offered("claim", ".*")).json() == []  # the words are matched as written, not as a pattern

            points = (await offered("key_reply_point", "reserve")).json()
            assert [(p["target_id"], p["index"], p["label"]) for p in points] == [(ORDER_DOC, 1, "Reserve cost")]
            documents = (await offered("document")).json()
            assert ORDER_DOC in [d["target_id"] for d in documents]
            held = {str(row["_id"]) async for row in env.db.documents.find({"organization_id": ORG, "project_id": PROJECT})}
            assert {d["target_id"] for d in documents} <= held

            # What is offered can be linked as offered.
            linked = await env.call("POST", f"{FINDINGS}/{made['finding_id']}/links",
                                    json={"target_type": "key_reply_point", "target_id": points[0]["target_id"],
                                          "index": points[0]["index"], "note": REFERS})
            assert linked.status_code == 201, linked.text

    _run(scenario)


def test_register_records_are_offered_and_linked_only_while_the_register_can_be_read(monkeypatch) -> None:
    from rbac_backend.core.config import settings

    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            here = {"organization_id": ORG, "project_id": PROJECT}
            await env.db.contractual_events.insert_many([
                {**here, "event_uuid": "e" * 32, "event_code": "EVT-KNP-000001", "title": "Late access to the Site",
                 "state": "active"},
                {**here, "event_uuid": "f" * 32, "event_code": "EVT-KNP-000002", "title": "Merged away", "state": "merged"},
                {"organization_id": OTHER_ORG, "project_id": OTHER_PROJECT, "event_uuid": "x" * 32,
                 "event_code": "EVT-OTH-000001", "title": "Late access elsewhere", "state": "active"},
            ])
            await env.db.event_developments.insert_one(
                {**here, "development_id": "dev-0000000000000001", "event_uuid": "e" * 32, "summary": "Notice of delay",
                 "state": "active"})
            statement = {**here, "assertion_id": "a" * 16, "proposition": "Access was given late", "state": "active",
                         "review_state": "unreviewed",
                         "asserted_by": {"party_role": "contractor", "party_label": "Sample Builders Ltd"},
                         "citation": {"document_id": ORDER_DOC, "page_number": 2}}
            await env.db.chronology_assertions.insert_one(dict(statement))
            award = await env.verified(AWARD)
            made = await _recorded(env, award)
            url = f"{FINDINGS}/{made['finding_id']}"

            async def offered(kind: str, q: str = "") -> Any:
                return await env.call("GET", f"{url}/link-targets", params={"target_type": kind, "q": q})

            async def link(kind: str, target_id: str) -> Any:
                return await env.call("POST", f"{url}/links", json={"target_type": kind, "target_id": target_id,
                                                                     "note": REFERS})

            # Switched off, then a pilot elsewhere: nothing of the register is offered or can be linked.
            monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", False)
            assert (await offered("register_event")).json() == []
            assert (await link("register_event", "e" * 32)).status_code == 404
            monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", True)
            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{OTHER_ORG}:{OTHER_PROJECT}")
            assert (await offered("register_event")).json() == []
            assert (await link("register_event", "e" * 32)).status_code == 404

            monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{PROJECT}")
            events = (await offered("register_event", "late access")).json()
            assert [(e["target_id"], e["label"]) for e in events] == [("e" * 32, "EVT-KNP-000001")]  # not merged, not elsewhere
            statements = (await offered("letter_statement")).json()
            assert statements == [{"target_id": "a" * 16, "label": "Access was given late",
                                   "detail": "Statement of Sample Builders Ltd"}]
            assert (await link("register_event", "x" * 32)).status_code == 404
            assert (await link("register_event", "f" * 32)).status_code == 409
            assert (await link("register_event", "EVT-KNP-000001")).status_code == 201
            assert (await link("event_development", "dev-0000000000000001")).status_code == 201
            linked = await link("letter_statement", "a" * 16)
            assert linked.status_code == 201, linked.text
            said = linked.json()["links"][-1]
            assert said["statement_of"] == "Sample Builders Ltd" and said["basis"] == "decision_text"
            # The party's statement is as it was: a decision referring to it gives it no standing.
            stored = await env.db.chronology_assertions.find_one({"assertion_id": "a" * 16}, {"_id": 0})
            assert stored == statement

    _run(scenario)
