"""Passages and findings read from a decision document.

A finding exists only as a verified passage of a source-verified decision; a
recited submission stays the party's position. Rules and roles:
``services/decision_findings.py``. Held to the project selected in the navbar.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field

from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ActiveScope
from ..services.decision_documents import DecisionDocumentService
from ..services.decision_findings import ORIGIN_PERSON, ORIGIN_SYSTEM, DecisionFindingService
from .decision_documents import _ERRORS, _http_error, _scope, active_scope, get_decision_document_service

router = APIRouter(tags=["decision-findings"])

_NOTE = Field(..., min_length=10, max_length=2000)
_KIND = "^(party_submission|observation|reasoning|finding|operative_decision)$"
_OUTCOME = "^(allowed|partly_allowed|rejected|declared|directed|recorded_as_agreed|left_undecided|not_stated)$"
_TARGET = ("^(contract_clause|document|claim|chronology_event|project_event|key_reply_point"
           "|register_event|event_development|letter_statement)$")


async def get_decision_finding_service(
    decisions: DecisionDocumentService = Depends(get_decision_document_service),
) -> DecisionFindingService:
    return DecisionFindingService(decisions)


class ProposalReference(BaseModel):
    detector: str = Field(..., min_length=1, max_length=80)
    rule: str = Field(..., min_length=1, max_length=80)


class PassageRequest(BaseModel):
    passage_kind: str = Field(..., pattern=_KIND)
    text: str = Field(..., min_length=10, max_length=20000)
    page_start: int = Field(..., ge=1)
    page_end: Optional[int] = Field(None, ge=1)
    paragraph: Optional[str] = Field(None, max_length=120)
    summary: Optional[str] = Field(None, max_length=2000)
    outcome: str = Field("not_stated", pattern=_OUTCOME)
    outcome_detail: Optional[str] = Field(None, max_length=2000)
    attributed_to: Optional[str] = Field(None, max_length=300)
    # Present when the passage began as a candidate the system offered. It
    # changes nothing but the record of where the passage came from.
    proposal: Optional[ProposalReference] = None


class CorrectionRequest(BaseModel):
    reason: str = _NOTE
    passage_kind: Optional[str] = Field(None, pattern=_KIND)
    text: Optional[str] = Field(None, min_length=10, max_length=20000)
    page_start: Optional[int] = Field(None, ge=1)
    page_end: Optional[int] = Field(None, ge=1)
    paragraph: Optional[str] = Field(None, max_length=120)
    summary: Optional[str] = Field(None, max_length=2000)
    outcome: Optional[str] = Field(None, pattern=_OUTCOME)
    outcome_detail: Optional[str] = Field(None, max_length=2000)
    attributed_to: Optional[str] = Field(None, max_length=300)


class NoteRequest(BaseModel):
    note: str = _NOTE


class ReasonRequest(BaseModel):
    reason: str = _NOTE


class LinkRequest(BaseModel):
    target_type: str = Field(..., pattern=_TARGET)
    target_id: str = Field(..., min_length=1, max_length=200)
    index: Optional[int] = Field(None, ge=0)
    note: str = _NOTE


@router.get("/decision-documents/{decision_id}/findings")
async def list_passages_of_a_decision(
    decision_id: str,
    include_closed: bool = False,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The passages read from one decision, in the order of the source, each with its standing."""
    try:
        return await service.list(
            current_user, **_scope(selection), decision_id=decision_id, include_closed=include_closed
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/decision-documents/{decision_id}/finding-candidates")
async def propose_passages(
    decision_id: str,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Passages the system noticed in a source-verified decision. Nothing is stored; a candidate has no standing."""
    try:
        return await service.candidates(current_user, **_scope(selection), decision_id=decision_id, selection=selection)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents/{decision_id}/findings", status_code=status.HTTP_201_CREATED)
async def record_passage(
    decision_id: str,
    payload: PassageRequest,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record one passage of a source-verified decision. It is unverified until a different person verifies it."""
    try:
        content = payload.model_dump()
        proposal = content.pop("proposal")
        return await service.record(
            current_user, **_scope(selection), decision_id=decision_id, **content,
            origin=ORIGIN_SYSTEM if proposal else ORIGIN_PERSON, proposal=proposal,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/decision-findings")
async def list_passages(
    include_closed: bool = False,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The project's passages, or those linked to one clause, document, claim, event or Key Reply Point."""
    try:
        if target_type and target_id:
            return await service.linked_to(
                current_user, **_scope(selection), target_type=target_type, target_id=target_id
            )
        return await service.list(current_user, **_scope(selection), include_closed=include_closed)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/decision-findings/{finding_id}")
async def get_passage(
    finding_id: str,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """One passage with its standing and full history."""
    try:
        return await service.get(current_user, **_scope(selection), finding_id=finding_id)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/decision-findings/{finding_id}/link-targets")
async def list_link_targets(
    finding_id: str,
    target_type: str = Query(..., pattern=_TARGET),
    q: str = Query("", max_length=100),
    limit: int = Query(20, ge=1, le=50),
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Records of this project the passage could be linked to, of a kind the caller may view."""
    try:
        return await service.link_targets(
            current_user, **_scope(selection), finding_id=finding_id, target_type=target_type, q=q, limit=limit
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-findings/{finding_id}/verify")
async def verify_passage(
    finding_id: str,
    payload: NoteRequest,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A different person from the recorder confirms the passage against the source."""
    try:
        return await service.verify(current_user, **_scope(selection), finding_id=finding_id, note=payload.note)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-findings/{finding_id}/reject")
async def reject_passage(
    finding_id: str,
    payload: ReasonRequest,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The passage does not say this. Kept with the reason, never relied on."""
    try:
        return await service.reject(current_user, **_scope(selection), finding_id=finding_id, reason=payload.reason)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-findings/{finding_id}/withdraw")
async def withdraw_passage(
    finding_id: str,
    payload: ReasonRequest,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Take a passage back. The record and its history are kept."""
    try:
        return await service.withdraw(current_user, **_scope(selection), finding_id=finding_id, reason=payload.reason)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-findings/{finding_id}/correct")
async def correct_passage(
    finding_id: str,
    payload: CorrectionRequest,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Correct what was read: a new revision, unverified again."""
    try:
        return await service.correct(
            current_user, **_scope(selection), finding_id=finding_id, **payload.model_dump()
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-findings/{finding_id}/links", status_code=status.HTTP_201_CREATED)
async def link_passage(
    finding_id: str,
    payload: LinkRequest,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Link a passage to the clause, document, claim, event or Key Reply Point it concerns."""
    try:
        return await service.add_link(
            current_user, **_scope(selection), finding_id=finding_id, **payload.model_dump()
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-findings/{finding_id}/links/{link_id}/remove")
async def unlink_passage(
    finding_id: str,
    link_id: str,
    payload: ReasonRequest,
    service: DecisionFindingService = Depends(get_decision_finding_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Remove a link, with a reason. The history keeps it."""
    try:
        return await service.remove_link(
            current_user, **_scope(selection), finding_id=finding_id, link_id=link_id, reason=payload.reason
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc
