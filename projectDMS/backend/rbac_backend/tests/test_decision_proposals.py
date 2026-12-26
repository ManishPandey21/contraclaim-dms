"""Potential Engineer's determinations noticed during document processing.

Owner's decision of 26 December 2026: the system may identify a potential
Engineer's determination while a document is processed; an authorised
administrator confirms it. A proposal has no standing, classifies nothing by
itself, and a confirmed one is still an unverified classification.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict

import pytest

from rbac_backend.services.decision_documents import (
    DecisionConflict,
    DecisionDocumentService,
    DecisionError,
    DecisionForbidden,
    DecisionNotFound,
    reliance_eligible,
)
from rbac_backend.services.decision_proposals import (
    DecisionProposalService,
    detect_potential_determination,
    propose_from_processing,
)
from rbac_backend.tests.test_decision_documents import (
    ADMIN_1,
    ADMIN_2,
    MEMBER,
    OTHER_ORG_ADMIN,
    PROJECT_ADMIN,
    STAFF,
    _Audit,
    _db,
)

DETERMINATION = (
    "We refer to the Contractor's claim No. 7 for extension of time. Having consulted both Parties, "
    "the Engineer hereby determines that the Contractor is entitled to an extension of 21 days. "
    "This determination is made under Sub-Clause 3.5 of the Conditions of Contract."
)
REQUEST = (
    "The Contractor requests the Engineer to proceed in accordance with Sub-Clause 3.5 and to make a fair "
    "determination of claim No. 7. We are still awaiting your determination of claim No. 5."
)
DISPUTE = "The Contractor is dissatisfied with the Engineer's determination of claim No. 7 and gives notice accordingly."


@pytest.fixture(autouse=True)
def _quiet_audit(monkeypatch):
    from rbac_backend.services import audit_event_service

    monkeypatch.setattr(audit_event_service, "AuditEventService", _Audit)


def _row(document_id: str = "doc-letter", **extra: Any) -> Dict[str, Any]:
    return {"_id": document_id, "organization_id": "org-A", "project_id": "proj-A", "uploadType": "incoming",
            "subject": "Claim No. 7", "processing_status": "completed", "lifecycle_state": "active",
            "full_content": DETERMINATION, **extra}


async def _proposed(db: Any, **extra: Any) -> Dict[str, Any]:
    row = _row(**extra)
    made = await propose_from_processing(db, document_id=row["_id"], document_data=row,
                                         metadata=SimpleNamespace(subject=row["subject"], full_content=row["full_content"]))
    assert made is not None
    return made


def _particulars(**overrides: Any) -> Dict[str, Any]:
    fields = dict(issuing_authority="The Engineer", case_reference="ENG/DET/007",
                  parties=["Contractor", "Employer"], decision_date="2026-10-02",
                  reason="Issued under Sub-Clause 3.5 and signed by the Engineer")
    fields.update(overrides)
    return fields


SCOPE = {"org_id": "org-A", "project_id": "proj-A"}


# --------------------------------------------------------------------------- #
# The detector
# --------------------------------------------------------------------------- #


def test_wording_that_issues_a_determination_is_noticed_with_its_reasons():
    found = detect_potential_determination(subject="Claim No. 7", body=DETERMINATION)
    rules = [item["rule"] for item in found["signals"]]
    assert "issues_determination" in rules and "determination_under_clause" in rules
    assert all(item["excerpt"] for item in found["signals"])
    assert found["clause_references"] == ["Sub-Clause 3.5"]


@pytest.mark.parametrize("body", [REQUEST, DISPUTE, "Please find attached the monthly progress report.", ""])
def test_a_letter_that_asks_for_awaits_or_disputes_a_determination_is_not_proposed(body: str):
    assert detect_potential_determination(subject="Claim No. 7", body=body) is None


def test_a_subject_line_alone_proposes_only_when_nothing_asks_for_or_disputes_one():
    titled = detect_potential_determination(subject="Engineer's Determination: Claim No. 7", body="See attached.")
    assert [item["rule"] for item in titled["signals"]] == ["subject_titles_determination"]
    assert detect_potential_determination(subject="Determination of claim No. 7", body=REQUEST) is None
    assert detect_potential_determination(subject="Request for determination of claim 7", body="See attached.") is None


def test_a_determination_that_recites_the_request_it_answers_is_still_noticed():
    found = detect_potential_determination(
        subject="Claim No. 7", body="The Contractor requested the Engineer to determine claim No. 7. " + DETERMINATION)
    assert found is not None


# --------------------------------------------------------------------------- #
# Proposing during processing
# --------------------------------------------------------------------------- #


async def test_a_proposal_is_recorded_once_and_classifies_nothing():
    db = _db()
    made = await _proposed(db)
    assert made["status"] == "proposed" and made["origin"] == "system" and made["kind"] == "engineers_determination"
    assert made["decided_by"] is None and made["decision_id"] is None
    assert db["decision_documents"].rows == []
    row = _row()
    again = await propose_from_processing(db, document_id="doc-letter", document_data=row, metadata=None)
    assert again is None and len(db["decision_document_proposals"].rows) == 1


async def test_nothing_is_proposed_for_contracts_blocked_content_or_ordinary_letters():
    db = _db()
    for row in (_row(uploadType="contract"), _row(lifecycle_state="duplicate"), _row(full_content=REQUEST),
                _row(project_id="")):
        assert await propose_from_processing(db, document_id=row["_id"], document_data=row, metadata=None) is None
    assert db["decision_document_proposals"].rows == []


async def test_a_document_already_classified_is_not_proposed():
    db = _db()
    svc = DecisionDocumentService(db)
    await svc.classify(PROJECT_ADMIN, **SCOPE, document_id="doc-letter", kind="engineers_determination",
                       **_particulars())
    row = _row()
    assert await propose_from_processing(db, document_id="doc-letter", document_data=row, metadata=None) is None


# --------------------------------------------------------------------------- #
# Confirming and dismissing
# --------------------------------------------------------------------------- #


async def test_an_authorised_administrator_confirms_and_the_classification_is_still_unverified():
    db = _db()
    made = await _proposed(db)
    svc = DecisionProposalService(DecisionDocumentService(db))
    for user in (MEMBER, STAFF):
        with pytest.raises(DecisionForbidden):
            await svc.confirm(user, **SCOPE, proposal_id=made["proposal_id"], **_particulars())
    with pytest.raises(DecisionError):
        await svc.confirm(PROJECT_ADMIN, **SCOPE, proposal_id=made["proposal_id"], **_particulars(parties=["Contractor"]))
    assert db["decision_documents"].rows == []
    assert db["decision_document_proposals"].rows[0]["status"] == "proposed"

    done = await svc.confirm(PROJECT_ADMIN, **SCOPE, proposal_id=made["proposal_id"], **_particulars())
    assert done["proposal"]["status"] == "confirmed" and done["proposal"]["decided_by"] == "pa-1"
    assert done["proposal"]["decision_id"] == done["decision"]["decision_id"]
    assert done["decision"]["kind"] == "engineers_determination"
    assert done["decision"]["status"] == "classified_unverified" and reliance_eligible(done["decision"]) is False
    assert done["decision"]["classified_by"] == "pa-1"
    with pytest.raises(DecisionConflict):
        await svc.confirm(ADMIN_1, **SCOPE, proposal_id=made["proposal_id"], **_particulars())
    # The confirmer cannot verify the source of what they confirmed.
    decisions = DecisionDocumentService(db)
    with pytest.raises(DecisionForbidden):
        await decisions.verify_source(PROJECT_ADMIN, **SCOPE, decision_id=done["decision"]["decision_id"],
                                      method="signed_original", note="Compared with the signed original")
    verified = await decisions.verify_source(ADMIN_2, **SCOPE, decision_id=done["decision"]["decision_id"],
                                             method="signed_original", note="Compared with the signed original")
    assert verified["reliance_eligible"] is True


async def test_a_dismissed_proposal_is_kept_with_its_reason_and_not_raised_again():
    db = _db()
    made = await _proposed(db)
    svc = DecisionProposalService(DecisionDocumentService(db))
    for user in (MEMBER, STAFF):
        with pytest.raises(DecisionForbidden):
            await svc.dismiss(user, **SCOPE, proposal_id=made["proposal_id"], reason="Not a determination at all")
    with pytest.raises(DecisionError):
        await svc.dismiss(ADMIN_1, **SCOPE, proposal_id=made["proposal_id"], reason="no")
    gone = await svc.dismiss(ADMIN_1, **SCOPE, proposal_id=made["proposal_id"],
                             reason="This is the Engineer's covering letter, not the determination")
    assert gone["status"] == "dismissed" and gone["decided_by"] == "admin-1" and gone["decision_id"] is None
    with pytest.raises(DecisionConflict):
        await svc.confirm(ADMIN_1, **SCOPE, proposal_id=made["proposal_id"], **_particulars())
    assert await svc.list(ADMIN_1, **SCOPE) == []
    assert [row["status"] for row in await svc.list(ADMIN_1, **SCOPE, include_decided=True)] == ["dismissed"]
    row = _row()
    assert await propose_from_processing(db, document_id="doc-letter", document_data=row, metadata=None) is None
    assert db["decision_documents"].rows == []


async def test_a_proposal_of_another_project_is_not_found():
    db = _db()
    made = await _proposed(db)
    svc = DecisionProposalService(DecisionDocumentService(db))
    elsewhere = {"org_id": "org-B", "project_id": "proj-B"}
    assert await svc.list(OTHER_ORG_ADMIN, **elsewhere) == []
    with pytest.raises(DecisionNotFound):
        await svc.confirm(OTHER_ORG_ADMIN, **elsewhere, proposal_id=made["proposal_id"], **_particulars())
    with pytest.raises(DecisionNotFound):
        await svc.dismiss(OTHER_ORG_ADMIN, **elsewhere, proposal_id=made["proposal_id"], reason="Not a determination")


def test_the_proposal_routes_are_mounted_before_the_id_route():
    from rbac_backend.tests.test_route_inventory import _api_routes

    paths = [route.path for route in _api_routes() if "decision-documents" in route.path]
    assert "/api/decision-documents/proposals" in paths
    assert "/api/decision-documents/proposals/{proposal_id}/confirm" in paths
    assert "/api/decision-documents/proposals/{proposal_id}/dismiss" in paths
    assert paths.index("/api/decision-documents/proposals") < paths.index("/api/decision-documents/{decision_id}")


# --------------------------------------------------------------------------- #
# The processing step
# --------------------------------------------------------------------------- #


class _Quiet:
    async def ingest_document(self, **_kwargs: Any) -> None:
        return None

    async def ingest_document_metadata(self, **_kwargs: Any) -> None:
        return None


def _processing_service(db: Any, payloads: list) -> Any:
    from rbac_backend.services.document_service import DocumentService

    service = DocumentService.__new__(DocumentService)
    service.graph_ingestion = _Quiet()
    service.evidence_graph = _Quiet()

    async def _get_db() -> Any:
        return db

    async def _current(_document_id: str, _extracted: Dict[str, Any]) -> Any:
        return payloads.pop(0)

    service._get_db = _get_db  # type: ignore[method-assign]
    service._current_publication_payload = _current  # type: ignore[method-assign]
    return service


async def test_document_processing_proposes_after_graph_and_evidence_are_published():
    db = _db()
    row = _row()
    service = _processing_service(db, [dict(row), dict(row), dict(row)])
    published = await service._publish_graph_and_evidence_from_current(
        document_id="doc-letter", extracted_payload=dict(row),
        metadata=SimpleNamespace(subject=row["subject"], full_content=DETERMINATION),
        metadata_source="test", upload_type="incoming")
    assert published is True
    assert [item["document_id"] for item in db["decision_document_proposals"].rows] == ["doc-letter"]
    assert db["decision_documents"].rows == []


async def test_a_document_that_lost_its_authority_meanwhile_is_not_proposed():
    db = _db()
    row = _row()
    service = _processing_service(db, [dict(row), dict(row), None])
    published = await service._publish_graph_and_evidence_from_current(
        document_id="doc-letter", extracted_payload=dict(row), metadata=None,
        metadata_source="test", upload_type="incoming")
    assert published is True
    assert db["decision_document_proposals"].rows == []
