"""Passages and findings read from a decision document.

Owner's decisions of 26 December 2026: a definitive finding comes only from a
verified source document, attributed to its issuing authority; party
submissions, observations, reasoning, findings and operative decisions are
kept apart; each finding is independently verified before it may be relied on;
nobody turns a party's assertion into a finding; findings are linked to the
contractual provisions, correspondence, claims, chronology and Key Reply
Points they concern.
"""
from __future__ import annotations

from typing import Any, Dict

import pytest

from rbac_backend.services.decision_documents import (
    DecisionConflict,
    DecisionDocumentService,
    DecisionError,
    DecisionForbidden,
    DecisionNotFound,
)
from rbac_backend.services.decision_findings import (
    FINDING_PASSAGES,
    LINK_TARGETS,
    PASSAGE_KINDS,
    DecisionFindingService,
    standing,
)
from rbac_backend.tests.test_decision_documents import (
    ADMIN_1,
    ADMIN_2,
    MEMBER,
    OTHER_ORG_ADMIN,
    PROJECT_ADMIN,
    STAFF,
    SUPER,
    _Audit,
    _award,
    _db,
    _verified,
)

SCOPE = {"org_id": "org-A", "project_id": "proj-A"}
CHECKED = "Compared with paragraph 212 of the signed award"


@pytest.fixture(autouse=True)
def _quiet_audit(monkeypatch):
    from rbac_backend.services import audit_event_service

    monkeypatch.setattr(audit_event_service, "AuditEventService", _Audit)


def _passage(**overrides: Any) -> Dict[str, Any]:
    fields = dict(passage_kind="finding", page_start=41, paragraph="212", outcome="allowed",
                  text="The Tribunal finds that the Employer failed to give access to the Site by the date stated.")
    fields.update(overrides)
    return fields


async def _setup(db: Any = None, **award: Any):
    db = db or _db()
    decisions = DecisionDocumentService(db)
    decision = await _verified(decisions, **award)
    return db, decisions, DecisionFindingService(decisions), decision


async def _verified_finding(svc: DecisionFindingService, decision: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
    made = await svc.record(ADMIN_1, **SCOPE, decision_id=decision["decision_id"], **_passage(**overrides))
    return await svc.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)


def test_the_five_kinds_of_passage_and_which_of_them_are_findings():
    assert set(PASSAGE_KINDS) == {"party_submission", "observation", "reasoning", "finding", "operative_decision"}
    assert FINDING_PASSAGES == {"finding", "operative_decision"}
    assert set(LINK_TARGETS) == {"contract_clause", "document", "claim", "chronology_event", "project_event",
                                 "key_reply_point", "register_event", "event_development", "letter_statement"}


async def test_passages_are_recorded_only_from_a_source_verified_decision():
    db = _db()
    decisions = DecisionDocumentService(db)
    svc = DecisionFindingService(decisions)
    unverified = await decisions.classify(ADMIN_1, **_award())
    with pytest.raises(DecisionConflict):
        await svc.record(ADMIN_1, **SCOPE, decision_id=unverified["decision_id"], **_passage())
    assert db["decision_findings"].rows == []


async def test_a_recorded_passage_is_an_unverified_reading_and_not_a_finding():
    db, _, svc, decision = await _setup()
    for user in (PROJECT_ADMIN, MEMBER, STAFF):
        with pytest.raises(DecisionForbidden):
            await svc.record(user, **SCOPE, decision_id=decision["decision_id"], **_passage())
    made = await svc.record(ADMIN_1, **SCOPE, decision_id=decision["decision_id"], **_passage())
    assert made["status"] == "recorded_unverified" and made["revision"] == 1
    assert made["attributed_to"] == decision["issuing_authority"]
    assert made["standing"]["kind"] == "unverified_reading"
    assert made["standing"]["is_finding"] is False and made["standing"]["ai_reliance"] is False
    assert "standing" not in db["decision_findings"].rows[0]
    with pytest.raises(DecisionConflict):
        await svc.record(ADMIN_2, **SCOPE, decision_id=decision["decision_id"], **_passage())
    for bad in ({"passage_kind": "established_fact"}, {"text": "short"}, {"page_start": 0},
                {"page_start": 9, "page_end": 3}, {"outcome": "wins"}):
        with pytest.raises(DecisionError):
            await svc.record(ADMIN_1, **SCOPE, decision_id=decision["decision_id"], **_passage(**bad))


async def test_a_finding_is_verified_by_a_different_person_and_only_then_relied_on():
    db, _, svc, decision = await _setup()
    made = await svc.record(ADMIN_1, **SCOPE, decision_id=decision["decision_id"], **_passage())
    with pytest.raises(DecisionForbidden):
        await svc.verify(ADMIN_1, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    for user in (PROJECT_ADMIN, MEMBER, STAFF):
        with pytest.raises(DecisionForbidden):
            await svc.verify(user, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    done = await svc.verify(SUPER, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    assert done["status"] == "verified" and done["verification"]["verified_by"] == "root"
    assert done["standing"]["kind"] == "tribunal_or_court_finding"
    assert done["standing"]["is_finding"] is True and done["standing"]["ai_reliance"] is True
    assert done["standing"]["attributed_to"] == decision["issuing_authority"]
    with pytest.raises(DecisionConflict):
        await svc.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    actions = [row["action"] for row in db["decision_finding_history"].rows]
    assert actions == ["recorded", "verified"]


async def test_a_recited_submission_stays_the_partys_position_even_when_verified():
    _, _, svc, decision = await _setup()
    with pytest.raises(DecisionError):
        await svc.record(ADMIN_1, **SCOPE, decision_id=decision["decision_id"],
                         **_passage(passage_kind="party_submission", outcome="not_stated", attributed_to="Somebody"))
    with pytest.raises(DecisionError):
        await svc.record(ADMIN_1, **SCOPE, decision_id=decision["decision_id"],
                         **_passage(passage_kind="party_submission", attributed_to="Contractor"))  # an outcome
    done = await _verified_finding(
        svc, decision, passage_kind="party_submission", outcome="not_stated", attributed_to="Contractor",
        text="The Claimant submits that access to the Site was given 140 days late.")
    assert done["attributed_to"] == "Contractor"
    assert done["standing"]["kind"] == "party_position"
    assert done["standing"]["is_finding"] is False and done["standing"]["ai_reliance"] is False


async def test_observations_and_reasoning_decide_nothing():
    _, _, svc, decision = await _setup()
    for kind, text in (("observation", "The Tribunal notes that neither party kept daily site records."),
                       ("reasoning", "Because the notice was given within 28 days, the claim is not time-barred.")):
        done = await _verified_finding(svc, decision, passage_kind=kind, outcome="not_stated", text=text)
        assert done["standing"]["kind"] == "authority_remark"
        assert done["standing"]["is_finding"] is False and done["standing"]["ai_reliance"] is False


async def test_an_engineers_determination_is_never_shown_as_a_tribunal_finding():
    db = _db()
    decisions = DecisionDocumentService(db)
    svc = DecisionFindingService(decisions)
    record = await decisions.classify(PROJECT_ADMIN, **_award(kind="engineers_determination", document_id="doc-letter",
                                                              issuing_authority="The Engineer", case_reference="DET/7"))
    await decisions.verify_source(ADMIN_2, **SCOPE, decision_id=record["decision_id"], method="signed_original",
                                  note="Compared with the signed original")
    made = await svc.record(PROJECT_ADMIN, **SCOPE, decision_id=record["decision_id"],
                            **_passage(passage_kind="operative_decision", outcome="partly_allowed",
                                       text="The Engineer determines an extension of time of 21 days."))
    done = await svc.verify(ADMIN_1, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    assert done["standing"]["kind"] == "engineers_determination"
    assert done["standing"]["label"] == "Engineer's determination"
    settlement = await _verified(decisions, kind="binding_settlement", document_id="doc-order", case_reference="SET/1")
    term = await _verified_finding(svc, settlement, passage_kind="operative_decision", outcome="recorded_as_agreed",
                                   text="The Employer shall pay the Contractor INR 4,00,00,000 in full settlement.")
    assert term["standing"]["kind"] == "binding_settlement"


async def test_reliance_follows_the_decision_stay_supersession_and_withdrawal():
    _, decisions, svc, decision = await _setup(finality="interim")
    finding = await _verified_finding(svc, decision)
    assert finding["standing"]["ai_reliance"] is True and finding["standing"]["cautions"] == ["interim_decision"]
    order = await _verified(decisions, kind="court_order", document_id="doc-order", case_reference="OMP/77",
                            decision_date="2026-12-05")
    for effect, relied, legal in (("challenged", True, "under_challenge"), ("stayed", False, "stayed"),
                                  ("stay_lifted", True, "in_force"), ("superseded", False, "superseded")):
        await decisions.record_subsequent(ADMIN_1, **SCOPE, decision_id=decision["decision_id"],
                                          by_decision_id=order["decision_id"], effect=effect,
                                          note="Paragraph 12 of the later order")
        now = await svc.get(ADMIN_1, **SCOPE, finding_id=finding["finding_id"])
        assert now["standing"]["ai_reliance"] is relied, effect
        assert now["standing"]["legal_status"] == legal and now["status"] == "verified"
    challenged = await svc.get(ADMIN_1, **SCOPE, finding_id=finding["finding_id"])
    assert challenged["standing"]["is_finding"] is True  # still what the tribunal found; only reliance changed


async def test_a_correction_makes_a_new_revision_that_must_be_verified_again():
    db, _, svc, decision = await _setup()
    finding = await _verified_finding(svc, decision)
    with pytest.raises(DecisionConflict):
        await svc.correct(ADMIN_1, **SCOPE, finding_id=finding["finding_id"], reason="Nothing changes here at all")
    fixed = await svc.correct(ADMIN_2, **SCOPE, finding_id=finding["finding_id"], page_start=42,
                              reason="The passage is on page 42, not 41")
    assert fixed["revision"] == 2 and fixed["status"] == "recorded_unverified" and fixed["verification"] is None
    assert fixed["page_start"] == 42 and fixed["standing"]["ai_reliance"] is False
    # The person who corrected cannot verify the correction.
    with pytest.raises(DecisionForbidden):
        await svc.verify(ADMIN_2, **SCOPE, finding_id=finding["finding_id"], note=CHECKED)
    again = await svc.verify(SUPER, **SCOPE, finding_id=finding["finding_id"], note=CHECKED)
    assert again["verification"]["revision"] == 2
    entry = [row for row in db["decision_finding_history"].rows if row["action"] == "corrected"][0]
    assert entry["detail"]["before"]["page_start"] == 41 and entry["detail"]["after"]["page_start"] == 42
    # Reclassifying a finding as reasoning drops its outcome.
    remark = await svc.correct(ADMIN_1, **SCOPE, finding_id=finding["finding_id"], passage_kind="reasoning",
                               reason="This paragraph gives the reasons, not the finding")
    assert remark["outcome"] == "not_stated" and remark["standing"]["kind"] == "authority_remark"


async def test_rejected_and_withdrawn_passages_are_kept_and_never_relied_on():
    db, _, svc, decision = await _setup()
    one = await _verified_finding(svc, decision)
    two = await svc.record(ADMIN_1, **SCOPE, decision_id=decision["decision_id"],
                           **_passage(text="The Tribunal awards the Claimant INR 2,10,00,000.", outcome="allowed",
                                      passage_kind="operative_decision", page_start=60))
    gone = await svc.reject(ADMIN_2, **SCOPE, finding_id=two["finding_id"], reason="The award says 1,20,00,000, not this")
    assert gone["status"] == "rejected" and gone["standing"]["ai_reliance"] is False
    back = await svc.withdraw(ADMIN_1, **SCOPE, finding_id=one["finding_id"], reason="Recorded against the wrong award")
    assert back["status"] == "withdrawn" and back["standing"]["ai_reliance"] is False
    with pytest.raises(DecisionConflict):
        await svc.verify(SUPER, **SCOPE, finding_id=one["finding_id"], note=CHECKED)
    assert await svc.list(ADMIN_1, **SCOPE, decision_id=decision["decision_id"]) == []
    assert len(await svc.list(ADMIN_1, **SCOPE, decision_id=decision["decision_id"], include_closed=True)) == 2
    assert len(db["decision_findings"].rows) == 2


async def test_a_finding_is_linked_to_what_it_concerns_without_changing_it():
    db = _db()
    db["contract_clauses"].rows = [
        {"clause_uid": "c-2.1", "org_id": "org-A", "project_id": "proj-A", "clause_no": "2.1", "document_id": "vol-2",
         "is_current": True, "is_authorised_for_ai": True},
        {"clause_uid": "c-8.4", "org_id": "org-A", "project_id": "proj-A", "clause_no": "8.4", "document_id": "vol-2",
         "is_current": True, "is_authorised_for_ai": False},
        {"clause_uid": "c-else", "org_id": "org-B", "project_id": "proj-B", "clause_no": "2.1",
         "is_current": True, "is_authorised_for_ai": True},
    ]
    db["claims"].rows = [{"_id": "claim-4", "organization_id": "org-A", "project_id": "proj-A", "claim_ref": "CL-04",
                          "status": "submitted"},
                         {"_id": "claim-x", "organization_id": "org-B", "project_id": "proj-B", "claim_ref": "CL-99"}]
    db["matter_chronologies"].rows = [{"_id": "chron-1", "organization_id": "org-A", "project_id": "proj-A"}]
    db["matter_chronology_events"].rows = [{"_id": "ev-1", "chronology_id": "chron-1", "title": "Site access given"}]
    db["project_events"].rows = [{"_id": "pe-1", "organization_id": "org-A", "project_id": "proj-A", "title": "Access"}]
    db["documents"].rows[3]["key_reply_points"] = ["Dispute the access date", "Reserve the right to claim cost"]
    db, _, svc, decision = await _setup(db)
    finding = await _verified_finding(svc, decision)
    fid = finding["finding_id"]
    note = "Paragraph 212 refers to it expressly"

    for user in (PROJECT_ADMIN, MEMBER, STAFF):
        with pytest.raises(DecisionForbidden):
            await svc.add_link(user, **SCOPE, finding_id=fid, target_type="claim", target_id="claim-4", note=note)
    for target_type, target_id in (("contract_clause", "c-else"), ("claim", "claim-x"), ("document", "doc-elsewhere"),
                                   ("claim", "no-such"), ("project_event", "nope")):
        with pytest.raises(DecisionNotFound):
            await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type=target_type, target_id=target_id, note=note)
    with pytest.raises(DecisionConflict):  # extracted but not authorised: not a contractual provision
        await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="contract_clause", target_id="c-8.4", note=note)
    with pytest.raises(DecisionError):
        await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="assertion", target_id="a-1", note=note)
    with pytest.raises(DecisionError):
        await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="key_reply_point", target_id="doc-letter",
                           index=5, note=note)

    before = [dict(row) for name in ("claims", "contract_clauses", "documents", "project_events") for row in db[name].rows]
    for target_type, target_id, index in (("contract_clause", "c-2.1", None), ("document", "doc-letter", None),
                                          ("claim", "claim-4", None), ("chronology_event", "ev-1", None),
                                          ("project_event", "pe-1", None), ("key_reply_point", "doc-letter", 1)):
        linked = await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type=target_type, target_id=target_id,
                                    index=index, note=note)
    assert [item["target_type"] for item in linked["links"]] == [
        "contract_clause", "document", "claim", "chronology_event", "project_event", "key_reply_point"]
    assert linked["links"][0]["label"] == "Clause 2.1" and linked["links"][2]["label"] == "CL-04"
    assert linked["links"][5]["label"] == "Reserve the right to claim cost" and linked["links"][5]["point_sha256"]
    assert all(item["basis"] == "decision_text" and item["linked_by"] == "admin-1" for item in linked["links"])
    assert linked["status"] == "verified"  # a link is not a change to what was read
    after = [dict(row) for name in ("claims", "contract_clauses", "documents", "project_events") for row in db[name].rows]
    assert after == before, "linking must not change the claim, clause, document or event"
    with pytest.raises(DecisionConflict):
        await svc.add_link(ADMIN_2, **SCOPE, finding_id=fid, target_type="claim", target_id="claim-4", note=note)

    on_claim = await svc.linked_to(MEMBER, **SCOPE, target_type="claim", target_id="claim-4")
    assert [row["finding_id"] for row in on_claim] == [fid] and on_claim[0]["standing"]["ai_reliance"] is True
    assert await svc.linked_to(MEMBER, **SCOPE, target_type="claim", target_id="claim-x") == []

    link_id = linked["links"][2]["link_id"]
    with pytest.raises(DecisionError):
        await svc.remove_link(ADMIN_1, **SCOPE, finding_id=fid, link_id=link_id, reason="no")
    less = await svc.remove_link(ADMIN_2, **SCOPE, finding_id=fid, link_id=link_id, reason="The paragraph concerns claim 5")
    assert "claim" not in [item["target_type"] for item in less["links"]]
    actions = [row["action"] for row in db["decision_finding_history"].rows]
    assert actions.count("link_added") == 6 and actions[-1] == "link_removed"


async def test_nothing_of_another_project_is_read_or_changed():
    _, _, svc, decision = await _setup()
    finding = await _verified_finding(svc, decision)
    elsewhere = {"org_id": "org-B", "project_id": "proj-B"}
    assert await svc.list(OTHER_ORG_ADMIN, **elsewhere) == []
    for call in (svc.get(OTHER_ORG_ADMIN, **elsewhere, finding_id=finding["finding_id"]),
                 svc.verify(OTHER_ORG_ADMIN, **elsewhere, finding_id=finding["finding_id"], note=CHECKED),
                 svc.list(OTHER_ORG_ADMIN, **elsewhere, decision_id=decision["decision_id"]),
                 svc.record(OTHER_ORG_ADMIN, **elsewhere, decision_id=decision["decision_id"], **_passage())):
        with pytest.raises(DecisionNotFound):
            await call


def test_standing_is_never_a_stored_or_chosen_value():
    verified_award = {"kind": "arbitral_award", "status": "source_verified", "legal_status": "in_force",
                      "issuing_authority": "Tribunal"}
    passage = {"passage_kind": "finding", "status": "verified", "standing": {"kind": "tribunal_or_court_finding",
                                                                           "ai_reliance": True}}
    assert standing(passage, {**verified_award, "status": "classified_unverified"})["ai_reliance"] is False
    assert standing({**passage, "status": "recorded_unverified"}, verified_award)["kind"] == "unverified_reading"
    assert standing({**passage, "passage_kind": "party_submission"}, verified_award)["is_finding"] is False
    assert standing(passage, None)["ai_reliance"] is False


def test_the_routes_are_mounted_and_the_real_factory_builds_the_service():
    import asyncio

    from rbac_backend.routers.decision_findings import get_decision_finding_service
    from rbac_backend.tests.test_route_inventory import _api_routes

    paths = {route.path for route in _api_routes() if "decision" in route.path}
    assert {"/api/decision-documents/{decision_id}/findings", "/api/decision-findings",
            "/api/decision-findings/{finding_id}", "/api/decision-findings/{finding_id}/verify",
            "/api/decision-findings/{finding_id}/reject", "/api/decision-findings/{finding_id}/withdraw",
            "/api/decision-findings/{finding_id}/correct", "/api/decision-findings/{finding_id}/links",
            "/api/decision-findings/{finding_id}/links/{link_id}/remove"} <= paths
    service = asyncio.run(get_decision_finding_service(DecisionDocumentService(db=_db())))
    assert isinstance(service, DecisionFindingService) and service.db is service.decisions.db


async def test_a_finding_is_linked_to_register_records_only_while_the_register_can_be_read(monkeypatch):
    from rbac_backend.core.config import settings

    db = _db()
    here = {"organization_id": "org-A", "project_id": "proj-A"}
    db["contractual_events"].rows = [
        {**here, "event_uuid": "e" * 32, "event_code": "EVT-KNP-000001", "title": "Late access to the Site", "state": "active"},
        {**here, "event_uuid": "f" * 32, "event_code": "EVT-KNP-000002", "title": "Merged away", "state": "merged",
         "merged_into_event_uuid": "e" * 32},
        {"organization_id": "org-B", "project_id": "proj-B", "event_uuid": "x" * 32, "event_code": "EVT-OTH-000001",
         "title": "Elsewhere", "state": "active"},
    ]
    db["event_developments"].rows = [
        {**here, "development_id": "dev-0000000000000001", "event_uuid": "e" * 32, "summary": "Notice of delay",
         "state": "active"},
        {**here, "development_id": "dev-0000000000000002", "event_uuid": "e" * 32, "summary": "Old", "state": "superseded"},
    ]
    statement = {**here, "assertion_id": "a" * 16, "proposition": "Access was given late", "state": "active",
                 "asserted_by": {"party_role": "contractor", "party_label": "Sample Builders Ltd"},
                 "citation": {"document_id": "doc-letter", "page_number": 2}}
    db["chronology_assertions"].rows = [dict(statement)]
    db, _, svc, decision = await _setup(db)
    fid = (await _verified_finding(svc, decision))["finding_id"]
    note = "Paragraph 212 refers to it expressly"

    # Switched off: the register's records are not there to link, the same answer as an absent record.
    monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", False)
    with pytest.raises(DecisionNotFound):
        await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="register_event", target_id="e" * 32, note=note)

    monkeypatch.setattr(settings, "EVENT_REGISTER_ENABLED", True)
    monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", "org-B:proj-B")  # a pilot elsewhere
    with pytest.raises(DecisionNotFound):
        await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="register_event", target_id="e" * 32, note=note)

    monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", "org-A:proj-A")
    for target_type, target_id in (("register_event", "x" * 32), ("event_development", "no-such"),
                                   ("letter_statement", "b" * 16)):
        with pytest.raises(DecisionNotFound):
            await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type=target_type, target_id=target_id, note=note)
    for target_type, target_id in (("register_event", "f" * 32), ("event_development", "dev-0000000000000002")):
        with pytest.raises(DecisionConflict):  # merged away or replaced: link the current record
            await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type=target_type, target_id=target_id, note=note)

    # An event may be named by its code; the link is stored under its identifier.
    await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="register_event", target_id="EVT-KNP-000001", note=note)
    with pytest.raises(DecisionConflict):
        await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="register_event", target_id="e" * 32, note=note)
    await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="event_development",
                       target_id="dev-0000000000000001", note=note)
    linked = await svc.add_link(ADMIN_1, **SCOPE, finding_id=fid, target_type="letter_statement", target_id="a" * 16,
                                note=note)
    event, development, said = linked["links"]
    assert (event["target_id"], event["label"]) == ("e" * 32, "EVT-KNP-000001 Late access to the Site")
    assert development["event_uuid"] == "e" * 32
    # The statement stays the party's: named as theirs on the link and unchanged in the register.
    assert said["statement_of"] == "Sample Builders Ltd" and said["basis"] == "decision_text"
    assert db["chronology_assertions"].rows == [statement]
