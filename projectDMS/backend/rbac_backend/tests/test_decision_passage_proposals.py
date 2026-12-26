"""Passages the system offers from a verified decision: candidates only, never records.

The reader is a set of written rules. It never offers a party's recited case
as a finding, stores nothing, and what a person records from a candidate is
unverified until a different person verifies it.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from rbac_backend.services import canonical_evidence_service
from rbac_backend.services.decision_documents import DecisionConflict, DecisionDocumentService, DecisionForbidden
from rbac_backend.services.decision_findings import FINDINGS, ORIGIN_SYSTEM, DecisionFindingService
from rbac_backend.services.decision_passage_proposals import DETECTOR_VERSION, MAX_CANDIDATES, extract_candidates
from rbac_backend.tests.test_decision_documents import ADMIN_1, ADMIN_2, MEMBER, _Audit, _award, _db, _verified
from rbac_backend.tests.test_decision_findings import CHECKED, SCOPE

PAGE_41 = """210. The Claimant submits that the Tribunal should hold that access to the Site was given 140 days late and that it is entitled to an extension of time.

211. The Respondent contends that the delay was caused by the Contractor's own failure to mobilise plant and equipment in time.

212. The Tribunal finds that the Employer gave access to the Site 140 days after the date stated in the Contract Data.

213. It is noted that the parties do not dispute the date on which the Letter of Acceptance was issued, namely 3 March 2023.

214. For the foregoing reasons, the delay in giving access is a breach of Sub-Clause 2.1 by the Employer and no other cause has been shown.

215. We accordingly award the Claimant a sum of Rs. 4,20,00,000 and direct the Respondent to pay it within 60 days of this Award.

216. The hearing was held in New Delhi on 4 and 5 August 2026 and both parties were represented by counsel throughout."""


@pytest.fixture(autouse=True)
def _audit(monkeypatch):
    from rbac_backend.services import audit_event_service

    monkeypatch.setattr(audit_event_service, "AuditEventService", _Audit)


def _evidence(monkeypatch, pages=((41, PAGE_41),), status="published"):
    text, spans = "", []
    for number, body in pages:
        spans.append(SimpleNamespace(page_number=number, start=len(text), end=len(text) + len(body), text_withheld=False))
        text += body
    calls = []

    async def read(db: Any, document_id: str, *, current_user: Any, selection: Any, policy: Any = None):
        calls.append((document_id, current_user, selection))
        return SimpleNamespace(status=status, pages=spans, canonical_revision=3,
                               page_text=lambda number: next(text[s.start:s.end] for s in spans if s.page_number == number))

    monkeypatch.setattr(canonical_evidence_service, "get_document_canonical_evidence", read)
    return calls


def test_each_kind_of_passage_is_told_apart_with_its_page_paragraph_and_rule():
    found = extract_candidates([(41, PAGE_41)])
    assert [(c["passage_kind"], c["paragraph"], c["attributed_to"]) for c in found] == [
        ("party_submission", "210", "Claimant"),
        ("party_submission", "211", "Respondent"),
        ("finding", "212", None),
        ("observation", "213", None),
        ("reasoning", "214", None),
        ("operative_decision", "215", None),
    ]
    assert all(c["page_start"] == 41 and c["proposal"]["detector"] == DETECTOR_VERSION for c in found)
    assert found[2]["proposal"]["rule"] == "finds_holds_or_concludes" and found[2]["text"].startswith("212. The Tribunal finds")


@pytest.mark.parametrize("paragraph", [
    "The Claimant submits that the Tribunal should find that the Employer is in breach and award the full amount claimed.",
    "According to the Respondent, it is hereby ordered by the Contract itself that the Contractor shall pay the delay damages.",
    "Learned counsel for the Contractor argued that the claim is allowed by the plain words of Sub-Clause 20.1 of the Contract.",
    "The Tribunal is unable to accept the Employer's contention; the Employer contends that notice was given late by 40 days.",
])
def test_a_paragraph_reciting_a_party_is_never_offered_as_a_finding_or_decision(paragraph):
    (candidate,) = extract_candidates([(7, paragraph)])
    assert candidate["passage_kind"] == "party_submission" and candidate["attributed_to"]


def test_plain_narrative_short_lines_and_repeats_are_not_offered_and_the_list_is_capped():
    assert extract_candidates([(1, "The hearing was held in New Delhi on 4 and 5 August 2026 before the full Tribunal.")]) == []
    assert extract_candidates([(1, "We find that.")]) == []
    assert extract_candidates([(1, None)]) == []
    finding = "The Tribunal finds that the Employer gave access to the Site 140 days after the date in the Contract Data."
    assert len(extract_candidates([(1, finding), (2, finding)])) == 1
    many = [(n, f"{n}. The Tribunal finds that item {n} of the claim was proved by the records produced at the hearing.")
            for n in range(1, 200)]
    assert len(extract_candidates(many)) == MAX_CANDIDATES


async def test_candidates_need_the_role_and_a_verified_source_and_store_nothing(monkeypatch):
    calls = _evidence(monkeypatch)
    db = _db()
    decisions = DecisionDocumentService(db)
    findings = DecisionFindingService(decisions)
    unverified = await decisions.classify(ADMIN_1, **_award())
    with pytest.raises(DecisionConflict):
        await findings.candidates(ADMIN_1, **SCOPE, decision_id=unverified["decision_id"], selection="sel")
    await decisions.verify_source(ADMIN_2, **SCOPE, decision_id=unverified["decision_id"], method="certified_copy",
                                  note="Compared with the certified copy")
    with pytest.raises(DecisionForbidden):
        await findings.candidates(MEMBER, **SCOPE, decision_id=unverified["decision_id"], selection="sel")
    assert calls == []  # the document is not read for someone who may not classify
    answer = await findings.candidates(ADMIN_1, **SCOPE, decision_id=unverified["decision_id"], selection="sel")
    assert calls == [("doc-award", ADMIN_1, "sel")]  # read with the caller's own access and selection
    assert len(answer["candidates"]) == 6 and answer["detector"] == DETECTOR_VERSION and answer["unavailable"] is None
    assert db[FINDINGS].rows == []  # nothing stored, nothing with standing


async def test_a_recorded_candidate_is_marked_as_system_proposed_unverified_and_not_offered_again(monkeypatch):
    _evidence(monkeypatch)
    db = _db()
    decisions = DecisionDocumentService(db)
    findings = DecisionFindingService(decisions)
    award = await _verified(decisions)
    offered = (await findings.candidates(ADMIN_1, **SCOPE, decision_id=award["decision_id"], selection="sel"))["candidates"]
    chosen = next(c for c in offered if c["passage_kind"] == "finding")
    made = await findings.record(
        ADMIN_1, **SCOPE, decision_id=award["decision_id"], passage_kind=chosen["passage_kind"], text=chosen["text"],
        page_start=chosen["page_start"], paragraph=chosen["paragraph"], origin=ORIGIN_SYSTEM, proposal=chosen["proposal"])
    assert made["origin"] == "system_proposal" and made["proposal"]["rule"] == "finds_holds_or_concludes"
    assert made["status"] == "recorded_unverified" and made["standing"]["ai_reliance"] is False
    assert made["standing"]["is_finding"] is False  # an unverified reading, whoever or whatever proposed it
    with pytest.raises(DecisionForbidden):  # the person who accepted the proposal cannot also verify it
        await findings.verify(ADMIN_1, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    again = (await findings.candidates(ADMIN_1, **SCOPE, decision_id=award["decision_id"], selection="sel"))["candidates"]
    assert len(again) == 5 and chosen["text"] not in [c["text"] for c in again]
    verified = await findings.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    assert verified["standing"]["is_finding"] is True and verified["origin"] == "system_proposal"


async def test_a_document_without_page_text_says_so_instead_of_guessing(monkeypatch):
    _evidence(monkeypatch, pages=(), status="not_built")
    db = _db()
    decisions = DecisionDocumentService(db)
    award = await _verified(decisions)
    answer = await DecisionFindingService(decisions).candidates(ADMIN_1, **SCOPE, decision_id=award["decision_id"],
                                                               selection="sel")
    assert answer["candidates"] == [] and "not available" in answer["unavailable"]
