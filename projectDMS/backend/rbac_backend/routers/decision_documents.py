"""Decision documents: awards, judgments, orders, binding settlements, Engineer's determinations.

Recording that a held document is one of these establishes nothing. Its source
is verified by a different person before anything read from it may be relied
on, and later stays, modifications and challenges are recorded against it.
Rules and roles: ``services/decision_documents.py`` (owner's decisions of
26 December 2026). All of it is held to the project selected in the navbar.
"""

from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ORG_HEADERS, PROJECT_HEADERS, ActiveScope, _first_header, resolve_active_scope
from ..services.decision_documents import (
    DecisionConflict,
    DecisionDocumentService,
    DecisionError,
    DecisionForbidden,
    DecisionNotFound,
)
from ..services.decision_proposals import DecisionProposalService
from ..services.policy_service import PolicyService

router = APIRouter(tags=["decision-documents"])

_ERRORS = (DecisionNotFound, DecisionForbidden, DecisionConflict, DecisionError)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, DecisionNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, DecisionForbidden):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, DecisionConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


async def active_scope(
    request: Request,
    db=Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> ActiveScope:
    return await resolve_active_scope(
        db,
        current_user,
        organization_id=_first_header(request, ORG_HEADERS),
        project_id=_first_header(request, PROJECT_HEADERS),
    )


async def get_decision_document_service(db=Depends(get_db)) -> DecisionDocumentService:
    return DecisionDocumentService(db=db, policy_service=PolicyService(db=db))


async def get_decision_proposal_service(
    decisions: DecisionDocumentService = Depends(get_decision_document_service),
) -> DecisionProposalService:
    return DecisionProposalService(decisions)


def _scope(selection: ActiveScope) -> dict:
    """A named project is needed: a decision belongs to one project."""
    project_id = selection.require_selection()
    return {"org_id": str(selection.organization_id or ""), "project_id": str(project_id)}


_REASON = Field(..., min_length=10, max_length=2000)
_ID = Field(..., min_length=3, max_length=120)
_FINALITY = Field("not_stated", pattern="^(interim|final|not_stated)$")
_BINDING = Field("not_stated", pattern="^(binding|non_binding|not_stated)$")


class ClassifyRequest(BaseModel):
    document_id: str = _ID
    kind: str = Field(
        ...,
        pattern="^(arbitral_award|court_judgment|court_order|binding_settlement|engineers_determination)$",
    )
    issuing_authority: str = Field(..., min_length=2, max_length=300)
    case_reference: str = Field(..., min_length=2, max_length=200)
    parties: List[str] = Field(..., min_length=2, max_length=20)
    decision_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    reason: str = _REASON
    finality: str = _FINALITY
    binding: str = _BINDING


class VerifySourceRequest(BaseModel):
    method: str = Field(
        ...,
        pattern="^(certified_copy|signed_original|court_or_tribunal_registry|counterparty_confirmation|other)$",
    )
    note: str = _REASON


class WithdrawRequest(BaseModel):
    reason: str = _REASON


class CharacterRequest(BaseModel):
    finality: str = _FINALITY
    binding: str = _BINDING
    reason: str = _REASON


class SubsequentRequest(BaseModel):
    by_decision_id: str = _ID
    effect: str = Field(..., pattern="^(stayed|modified|challenged|set_aside|superseded|upheld|stay_lifted)$")
    note: str = _REASON


class ConfirmProposalRequest(BaseModel):
    issuing_authority: str = Field(..., min_length=2, max_length=300)
    case_reference: str = Field(..., min_length=2, max_length=200)
    parties: List[str] = Field(..., min_length=2, max_length=20)
    decision_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    reason: str = _REASON
    finality: str = _FINALITY
    binding: str = _BINDING


class DismissProposalRequest(BaseModel):
    reason: str = _REASON


# Declared before "/decision-documents/{decision_id}" so "proposals" is not read as an id.
@router.get("/decision-documents/proposals")
async def list_decision_proposals(
    include_decided: bool = False,
    service: DecisionProposalService = Depends(get_decision_proposal_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Letters the system noticed read like an Engineer's determination. A proposal has no standing."""
    try:
        return await service.list(current_user, **_scope(selection), include_decided=include_decided)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents/proposals/{proposal_id}/confirm")
async def confirm_decision_proposal(
    proposal_id: str,
    payload: ConfirmProposalRequest,
    service: DecisionProposalService = Depends(get_decision_proposal_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """An authorised administrator confirms; the document is classified, its source still unverified."""
    try:
        return await service.confirm(
            current_user, **_scope(selection), proposal_id=proposal_id, **payload.model_dump()
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents/proposals/{proposal_id}/dismiss")
async def dismiss_decision_proposal(
    proposal_id: str,
    payload: DismissProposalRequest,
    service: DecisionProposalService = Depends(get_decision_proposal_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Not a determination. The proposal is kept with the reason and is not raised again."""
    try:
        return await service.dismiss(
            current_user, **_scope(selection), proposal_id=proposal_id, reason=payload.reason
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/decision-documents")
async def list_decision_documents(
    include_withdrawn: bool = False,
    service: DecisionDocumentService = Depends(get_decision_document_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The project's decision documents, newest decision first."""
    try:
        return await service.list(current_user, **_scope(selection), include_withdrawn=include_withdrawn)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents", status_code=status.HTTP_201_CREATED)
async def classify_decision_document(
    payload: ClassifyRequest,
    service: DecisionDocumentService = Depends(get_decision_document_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record that a held document is a decision of this kind. Establishes nothing else."""
    try:
        return await service.classify(current_user, **_scope(selection), **payload.model_dump())
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/decision-documents/{decision_id}")
async def get_decision_document(
    decision_id: str,
    service: DecisionDocumentService = Depends(get_decision_document_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """One decision document with its full history."""
    try:
        return await service.get(current_user, **_scope(selection), decision_id=decision_id)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents/{decision_id}/verify-source")
async def verify_decision_source(
    decision_id: str,
    payload: VerifySourceRequest,
    service: DecisionDocumentService = Depends(get_decision_document_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A different person from the classifier confirms the document is the genuine decision."""
    try:
        return await service.verify_source(
            current_user, **_scope(selection), decision_id=decision_id, method=payload.method, note=payload.note
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents/{decision_id}/withdraw")
async def withdraw_decision_document(
    decision_id: str,
    payload: WithdrawRequest,
    service: DecisionDocumentService = Depends(get_decision_document_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Take back a wrong classification. The record and its history are kept."""
    try:
        return await service.withdraw(
            current_user, **_scope(selection), decision_id=decision_id, reason=payload.reason
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents/{decision_id}/character")
async def record_decision_character(
    decision_id: str,
    payload: CharacterRequest,
    service: DecisionDocumentService = Depends(get_decision_document_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record whether the decision is interim or final, and whether it is binding, as it states."""
    try:
        return await service.record_character(
            current_user,
            **_scope(selection),
            decision_id=decision_id,
            finality=payload.finality,
            binding=payload.binding,
            reason=payload.reason,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/decision-documents/{decision_id}/subsequent")
async def record_subsequent_decision(
    decision_id: str,
    payload: SubsequentRequest,
    service: DecisionDocumentService = Depends(get_decision_document_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record a later, source-verified decision that stays, modifies, challenges, sets aside, supersedes or upholds this one."""
    try:
        return await service.record_subsequent(
            current_user,
            **_scope(selection),
            decision_id=decision_id,
            by_decision_id=payload.by_decision_id,
            effect=payload.effect,
            note=payload.note,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc
