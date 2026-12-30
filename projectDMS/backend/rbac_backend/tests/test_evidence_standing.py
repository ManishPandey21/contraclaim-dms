"""Standing of evidence register relationships.

Owner's rule (26 Dec 2026): users can verify evidence and correct its
extraction, but cannot manufacture factual or adjudicated status through manual
selection. A relationship a person made or approved is an assessment attributed
to that person; approval by a second person means reviewed, never established.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from rbac_backend.models.evidence_graph import (
    EventLinkCreate,
    EventLinkStatus,
    EventRelationType,
    EvidenceEntityType,
)
import pytest

from rbac_backend.services.evidence_graph_service import EvidenceGraphError
from rbac_backend.services.evidence_standing import (
    RETIRED_RELATIONS_FOR_NEW_LINKS,
    ASSESSMENT_STANDINGS,
    Standing,
    classify_link,
    is_assessment,
)

from rbac_backend.tests.test_evidence_graph_service import _svc


def _rev(revision, status, by=None, **extra):
    return {
        "link_group_id": "g1",
        "revision": revision,
        "status": status,
        "created_by": by,
        "relation_type": extra.pop("relation_type", "causes_delay"),
        **extra,
    }


def test_the_seven_kinds_exist_and_only_three_are_assessments():
    assert {item.value for item in Standing} == {
        "original_documentary_evidence",
        "ai_generated_assessment",
        "human_generated_assessment",
        "reviewer_approved_assessment",
        "engineers_determination",
        "party_admission",
        "tribunal_or_court_finding",
    }
    assert Standing.TRIBUNAL_OR_COURT_FINDING not in ASSESSMENT_STANDINGS
    assert Standing.ORIGINAL_DOCUMENTARY_EVIDENCE not in ASSESSMENT_STANDINGS


def test_a_hand_made_causal_link_is_its_makers_assessment():
    history = [_rev(1, "ai_suggested", by="asha")]
    out = classify_link(history[-1], history)
    assert out["standing"] == "human_generated_assessment"
    assert out["assessed_by"] == "asha"
    assert out["reviewed"] is False
    assert out["established"] is False


def test_creating_a_link_already_approved_is_not_a_review():
    history = [_rev(1, "approved", by="asha")]
    out = classify_link(history[-1], history)
    assert out["standing"] == "human_generated_assessment"
    assert out["reviewed_by"] is None


def test_approving_your_own_link_is_not_a_review():
    history = [_rev(1, "ai_suggested", by="asha"), _rev(2, "approved", by="asha")]
    out = classify_link(history[-1], history)
    assert out["standing"] == "human_generated_assessment"


def test_approval_by_another_person_means_reviewed_never_established():
    history = [_rev(1, "ai_suggested", by="asha"), _rev(2, "approved", by="ravi")]
    out = classify_link(history[-1], history)
    assert out["standing"] == "reviewer_approved_assessment"
    assert (out["assessed_by"], out["reviewed_by"]) == ("asha", "ravi")
    assert out["established"] is False
    assert out["ai_reliance"] == "assist_only"
    assert is_assessment(out)


def test_no_standing_is_ever_established_or_a_finding_for_a_register_link():
    statuses = ["ai_suggested", "user_verified", "approved", "rejected"]
    relations = [item.value for item in EventRelationType]
    for relation in relations:
        for first in statuses:
            for second in statuses:
                history = [
                    _rev(1, first, by="asha", relation_type=relation),
                    _rev(2, second, by="ravi", relation_type=relation),
                    _rev(3, "approved", by="meera", relation_type=relation),
                ]
                out = classify_link(history[-1], history)
                assert out["established"] is False
                assert out["standing"] not in {
                    "tribunal_or_court_finding",
                    "engineers_determination",
                    "party_admission",
                }
                assert out["ai_reliance"] != "adjudicated"


def test_an_unreviewed_extraction_is_a_system_assessment():
    history = [_rev(1, "ai_suggested", ai_extraction_id="x1")]
    out = classify_link(history[-1], history)
    assert out["standing"] == "ai_generated_assessment"
    assert out["ai_reliance"] == "not_until_reviewed"


def test_one_person_adopts_a_system_assessment_and_a_second_reviews_it():
    one = [_rev(1, "ai_suggested", ai_extraction_id="x1"), _rev(2, "user_verified", by="asha")]
    assert classify_link(one[-1], one)["standing"] == "human_generated_assessment"
    assert classify_link(one[-1], one)["assessed_by"] == "asha"
    two = one + [_rev(3, "approved", by="ravi")]
    out = classify_link(two[-1], two)
    assert out["standing"] == "reviewer_approved_assessment"
    assert (out["assessed_by"], out["reviewed_by"]) == ("asha", "ravi")


def test_a_backfilled_link_stored_as_user_verified_was_verified_by_nobody():
    history = [_rev(1, "user_verified", metadata={"backfilled": True})]
    out = classify_link(history[-1], history)
    assert out["origin"] == "system_backfill"
    assert out["standing"] == "ai_generated_assessment"
    assert out["reviewed"] is False


def test_a_rejected_review_does_not_leave_the_link_reviewed():
    history = [
        _rev(1, "ai_suggested", by="asha"),
        _rev(2, "approved", by="ravi"),
        _rev(3, "rejected", by="meera"),
    ]
    assert classify_link(history[-1], history)["standing"] == "human_generated_assessment"


def test_a_verified_reference_is_documentary_and_an_unverified_one_is_not():
    unverified = [_rev(1, "ai_suggested", ai_extraction_id="x1", relation_type="refers_to")]
    assert classify_link(unverified[-1], unverified)["standing"] == "ai_generated_assessment"
    verified = unverified + [_rev(2, "user_verified", by="asha", relation_type="refers_to")]
    out = classify_link(verified[-1], verified)
    assert out["standing"] == "original_documentary_evidence"
    assert not is_assessment(out)


async def test_downstream_links_carry_standing_and_store_nothing():
    svc = _svc()
    asha, ravi = SimpleNamespace(id="asha"), SimpleNamespace(id="ravi")
    link = await svc.suggest_link(
        EventLinkCreate(
            organization_id="org-A",
            project_id="proj-A",
            source_type=EvidenceEntityType.PROJECT_EVENT,
            source_id="evt-1",
            target_type=EvidenceEntityType.DELAY_EVENT,
            target_id="delay-1",
            relation_type=EventRelationType.INDICATES_POTENTIAL_CAUSE_OF_DELAY,
        ),
        current_user=asha,
    )
    await svc.approve_link(link["link_group_id"], ravi)
    stored_before = {key: dict(value) for key, value in svc.db.event_links.docs.items()}

    rows = await svc.downstream_links({"organization_id": "org-A"})

    assert len(rows) == 1
    assert rows[0]["status"] == EventLinkStatus.APPROVED
    assert rows[0]["standing"]["standing"] == "reviewer_approved_assessment"
    assert rows[0]["standing"]["assessed_by"] == "asha"
    assert rows[0]["standing"]["reviewed_by"] == "ravi"
    assert svc.db.event_links.docs == stored_before
    assert all("standing" not in doc for doc in svc.db.event_links.docs.values())


async def test_standing_report_counts_and_changes_nothing():
    svc = _svc()
    asha = SimpleNamespace(id="asha")
    link = await svc.suggest_link(
        EventLinkCreate(
            organization_id="org-A",
            project_id="proj-A",
            source_type=EvidenceEntityType.PROJECT_EVENT,
            source_id="evt-1",
            target_type=EvidenceEntityType.DELAY_EVENT,
            target_id="delay-1",
            relation_type=EventRelationType.INDICATES_POTENTIAL_CAUSE_OF_DELAY,
        ),
        current_user=asha,
    )
    await svc.approve_link(link["link_group_id"], asha)
    stored_before = {key: dict(value) for key, value in svc.db.event_links.docs.items()}

    report = await svc.standing_report({"organization_id": "org-A"})

    assert report["total"] == 1
    assert report["by_standing"] == {"human_generated_assessment": 1}
    assert report["stored_as_verified_or_approved_without_independent_review"] == 1
    assert report["records_changed"] == 0
    assert svc.db.event_links.docs == stored_before


@pytest.mark.parametrize("retired,replacement", sorted(RETIRED_RELATIONS_FOR_NEW_LINKS.items()))
async def test_retired_types_are_refused_for_a_new_relationship(retired, replacement):
    svc = _svc()
    target = EvidenceEntityType.VARIATION if "variation" in retired else EvidenceEntityType.DELAY_EVENT
    payload = dict(
        organization_id="org-A",
        project_id="proj-A",
        source_type=EvidenceEntityType.PROJECT_EVENT,
        source_id="evt-1",
        target_type=target,
        target_id="t-1",
    )
    with pytest.raises(EvidenceGraphError, match=replacement):
        await svc.suggest_link(
            EventLinkCreate(relation_type=EventRelationType(retired), **payload),
            current_user=SimpleNamespace(id="asha"),
        )
    assert svc.db.event_links.docs == {}
    created = await svc.suggest_link(
        EventLinkCreate(relation_type=EventRelationType(replacement), **payload),
        current_user=SimpleNamespace(id="asha"),
    )
    assert classify_link(created)["standing"] == "human_generated_assessment"


async def test_an_existing_relationship_keeps_its_original_type_through_review():
    svc = _svc()
    stored = {
        "_id": "old-1",
        "link_group_id": "g-old",
        "revision": 1,
        "organization_id": "org-A",
        "project_id": "proj-A",
        "source_type": "project_event",
        "source_id": "evt-1",
        "target_type": "delay_event",
        "target_id": "delay-1",
        "relation_type": "causes_delay",
        "status": "ai_suggested",
        "created_by": "asha",
        "created_at": datetime(2026, 12, 1),
        "metadata": {},
    }
    svc.db.event_links.docs["old-1"] = dict(stored)

    approved = await svc.approve_link("g-old", SimpleNamespace(id="ravi"))

    assert approved["relation_type"] == "causes_delay"
    assert svc.db.event_links.docs["old-1"] == stored
    rows = await svc.downstream_links({"organization_id": "org-A"})
    assert rows[0]["relation_type"] == "causes_delay"
    assert rows[0]["standing"]["standing"] == "reviewer_approved_assessment"
    assert rows[0]["standing"]["established"] is False
