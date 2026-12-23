"""Clause Index API — read + editorial actions for the contract viewer (Phase 4)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ActiveScope, active_scope
from ..services.contract_clause.agent import ClauseChunkingAgent
from ..services.contract_clause.correction_service import (
    ClauseCorrectionError,
    ClauseCorrectionNotFound,
    ClauseCorrectionService,
    ClauseReviewForbidden,
    ClauseRevisionConflict,
)
from ..services.contract_clause.index_service import (
    ClauseAuthorisationError,
    ClauseIndexService,
    ClauseNotFoundError,
)
from ..services.contract_clause.storage_service import ClauseScopeError
from ..services.contract_clause.structure_service import (
    ContractStructureError,
    ContractStructureNotFound,
    ContractStructureService,
)
from ..services.contract_service import ContractService
from ..services.policy_service import PolicyService
from ..utils.error_handler import ContractError

router = APIRouter(tags=["contract-clauses"])
logger = logging.getLogger(__name__)

# Keep strong references to fire-and-forget indexing tasks so they are not
# garbage-collected before completion.
_BACKGROUND_TASKS: set = set()


async def _run_clause_indexing(db, current_user, document_id: str) -> None:
    try:
        agent = ClauseChunkingAgent(db=db, policy_service=PolicyService(db=db))
        summary = await agent.process_document(current_user, document_id)
        logger.info(
            "clause indexing complete for %s: clauses=%s tables=%s low_conf=%s mods=%s",
            document_id, summary.clauses_detected, summary.tables_detected,
            summary.low_confidence_chunks, summary.modifications_detected,
        )
    except Exception as exc:  # pragma: no cover - background best-effort
        logger.exception("clause indexing failed for %s: %s", document_id, exc)


async def get_clause_index_service(db=Depends(get_db)) -> ClauseIndexService:
    return ClauseIndexService(db=db, policy_service=PolicyService(db=db))


async def get_clause_correction_service(db=Depends(get_db)) -> ClauseCorrectionService:
    return ClauseCorrectionService(db=db, policy_service=PolicyService(db=db))


async def get_contract_service() -> ContractService:
    return ContractService()


async def get_contract_structure_service(db=Depends(get_db)) -> ContractStructureService:
    return ContractStructureService(db=db, policy_service=PolicyService(db=db))


_REASON = Field(..., min_length=10, max_length=500)


class ClauseUpdateRequest(BaseModel):
    clause_title: Optional[str] = None
    mark_verified: bool = False
    is_superseded: Optional[bool] = None
    superseded_by_clause_id: Optional[str] = None
    reason: Optional[str] = Field(default=None, min_length=10, max_length=500)
    expected_revision: Optional[int] = Field(default=None, ge=0)


class ClauseMergeRequest(BaseModel):
    #: In reading order: the first keeps the merged wording, the others are retired.
    clause_uids: List[str] = Field(..., min_length=2, max_length=20)
    reason: str = _REASON
    #: The revision of each record as the caller read it.
    expected_revisions: Dict[str, int] = Field(default_factory=dict)
    separator: str = Field(default="paragraph", pattern="^(paragraph|line|space)$")
    clause_no: Optional[str] = Field(default=None, max_length=60)
    clause_title: Optional[str] = Field(default=None, max_length=300)


class ClauseDocumentAuthoriseRequest(BaseModel):
    reason: str = Field(..., min_length=10, max_length=500)


class ClauseSplitRequest(BaseModel):
    split_at: int = Field(..., gt=0)
    reason: str = _REASON
    expected_revision: int = Field(..., ge=0)
    second_clause_no: Optional[str] = Field(default=None, max_length=60)
    second_clause_title: Optional[str] = Field(default=None, max_length=300)
    second_page_start: Optional[int] = Field(default=None, ge=1)


class ClauseCorrectionRequest(BaseModel):
    """Only the fields sent are changed. ``expected_revision`` is the record as read."""

    reason: str = _REASON
    expected_revision: int = Field(..., ge=0)
    text: Optional[str] = Field(default=None, max_length=200_000)
    clause_no: Optional[str] = Field(default=None, max_length=60)
    clause_title: Optional[str] = Field(default=None, max_length=300)
    page_start: Optional[int] = Field(default=None, ge=1)
    page_end: Optional[int] = Field(default=None, ge=1)
    document_type: Optional[str] = Field(default=None, max_length=80)
    contract_section: Optional[str] = Field(default=None, max_length=40)
    special_conditions_part: Optional[str] = Field(default=None, max_length=20)
    disciplines: Optional[List[str]] = Field(default=None, max_length=20)
    related_clause_nos: Optional[List[str]] = Field(default=None, max_length=50)
    #: A misprint in the contract itself: the wording stays as printed, the note says so.
    source_note: Optional[str] = Field(default=None, max_length=1000)


class ClauseBoundaryRequest(BaseModel):
    source_uid: str = Field(..., min_length=3, max_length=200)
    target_uid: str = Field(..., min_length=3, max_length=200)
    #: "end": the source's wording from split_at on moves to the start of the target.
    #: "start": the source's wording up to split_at moves to the end of the target.
    take: str = Field(..., pattern="^(end|start)$")
    split_at: int = Field(..., gt=0)
    reason: str = _REASON
    expected_revisions: Dict[str, int] = Field(default_factory=dict)


class ClauseAddRequest(BaseModel):
    clause_no: Optional[str] = Field(default=None, max_length=60)
    clause_title: Optional[str] = Field(default=None, max_length=300)
    text: str = Field(..., min_length=1, max_length=200_000)
    page_start: int = Field(..., ge=1)
    page_end: Optional[int] = Field(default=None, ge=1)
    contract_section: Optional[str] = Field(default=None, max_length=40)
    special_conditions_part: Optional[str] = Field(default=None, max_length=20)
    document_type: Optional[str] = Field(default=None, max_length=80)
    disciplines: Optional[List[str]] = Field(default=None, max_length=20)
    reason: str = _REASON


class ClauseReviewRequest(BaseModel):
    decision: str = Field(..., max_length=40)
    reason: str = _REASON
    expected_revision: int = Field(..., ge=0)
    superseded_by_clause_id: Optional[str] = Field(default=None, max_length=200)


class AmendmentTarget(BaseModel):
    base_clause_no: str = Field(..., min_length=1, max_length=40)
    #: clause, sub_clause, paragraph, sentence, sub_item, table or other.
    scope: str = Field(default="clause", max_length=20)
    #: Where in the clause: "first paragraph", "item (i)", "second sentence".
    locator: str = Field(default="", max_length=300)
    #: The General Conditions wording affected, quoted.
    affected_text: str = Field(default="", max_length=4000)


class StructureItemClassifyRequest(BaseModel):
    modification_id: str = Field(..., min_length=3, max_length=200)
    classification: str = Field(..., max_length=40)
    targets: List[AmendmentTarget] = Field(default_factory=list, max_length=20)
    #: The words of the Special Conditions that say a whole clause is replaced or deleted.
    express_basis: Optional[str] = Field(default=None, max_length=1000)
    disciplines: Optional[List[str]] = Field(default=None, max_length=20)
    #: The wording in force for this part's work, as the reviewer records it.
    effective_text: Optional[str] = Field(default=None, max_length=20_000)
    verified: bool = True
    reason: str = _REASON
    expected_revision: int = Field(..., ge=0)


class StructureItemCorrectRequest(BaseModel):
    modification_id: str = Field(..., min_length=3, max_length=200)
    reason: str = _REASON
    expected_revision: int = Field(..., ge=0)
    text: Optional[str] = Field(default=None, max_length=200_000)
    title: Optional[str] = Field(default=None, max_length=300)
    item_no: Optional[str] = Field(default=None, max_length=20)
    page_start: Optional[int] = Field(default=None, ge=1)
    page_end: Optional[int] = Field(default=None, ge=1)
    #: A misprint in the contract itself: kept as printed, noted here.
    source_note: Optional[str] = Field(default=None, max_length=1000)


class StructureItemSplitRequest(BaseModel):
    modification_id: str = Field(..., min_length=3, max_length=200)
    #: Position in the stored wording where the second provision begins.
    split_at: int = Field(..., ge=1)
    new_item_no: str = Field(..., min_length=1, max_length=20)
    new_title: str = Field(default="", max_length=300)
    new_page_start: Optional[int] = Field(default=None, ge=1)
    reason: str = _REASON
    expected_revision: int = Field(..., ge=0)


class StructureItemAddRequest(BaseModel):
    special_conditions_part: Optional[str] = Field(default=None, max_length=20)
    item_no: str = Field(..., min_length=1, max_length=20)
    title: str = Field(default="", max_length=300)
    text: str = Field(..., min_length=1, max_length=200_000)
    page_start: int = Field(..., ge=1)
    page_end: Optional[int] = Field(default=None, ge=1)
    reason: str = _REASON


class StructureSection(BaseModel):
    kind: str
    page_start: int = Field(..., ge=1)
    page_end: int = Field(..., ge=1)
    heading: Optional[str] = None
    part: Optional[str] = None
    part_scope: Optional[str] = None
    parent_kind: Optional[str] = None
    parent_part: Optional[str] = None
    label: Optional[str] = None


class StructureConfirmRequest(BaseModel):
    reason: str = Field(..., min_length=10, max_length=500)
    #: Omitted: the stored proposal is confirmed as it stands.
    sections: Optional[List[StructureSection]] = None


class GeneralConditionsRebuildRequest(BaseModel):
    reason: str = Field(..., min_length=10, max_length=500)


class StructureItemVerifyRequest(BaseModel):
    modification_id: str = Field(..., min_length=3, max_length=200)
    reason: str = Field(..., min_length=10, max_length=500)
    effect: Optional[str] = None
    base_clause_no: Optional[str] = Field(default=None, max_length=40)
    verified: bool = True


class PrecedenceEntryRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=20)
    name: str = Field(..., min_length=1, max_length=300)
    document_classes: List[str] = Field(default_factory=list)


class DisciplineRuleRequest(BaseModel):
    discipline: str = Field(..., min_length=1, max_length=80)
    special_conditions_part: str = Field(..., min_length=1, max_length=20)
    description: str = Field(default="", max_length=500)


class PrecedenceProfileRequest(BaseModel):
    contract_id: str = Field(default="primary", min_length=1, max_length=120)
    source_reference: str = Field(..., min_length=3, max_length=300)
    entries: List[PrecedenceEntryRequest] = Field(..., min_length=1)
    discrepancy_rule: str = Field(default="", max_length=2000)
    discipline_rules: List[DisciplineRuleRequest] = Field(default_factory=list)
    confirmed: bool = False
    reason: str = Field(..., min_length=10, max_length=500)


async def _contract_document(contract_service, document_id: str, current_user) -> dict:
    """Load the contract Document, answering a refusal as its own HTTP status.

    ``ContractService`` refuses with ``ContractError``. A ContraClaim Staff account
    can now pass the navbar selection for an allocated project while holding no
    contract scope, so the refusal has to reach the caller as 403 on this router
    itself and not depend on the application's error handler.
    """
    try:
        return await contract_service.get_contract_document(document_id, current_user)
    except ContractError as exc:
        raise HTTPException(status_code=exc.http_status, detail=str(exc)) from exc


async def _held_contract_document(document_id, contract_service, current_user, selection) -> dict:
    """The contract Document, held to the navbar selection (CL-4A)."""
    selection.require_selection()
    document = await _contract_document(contract_service, document_id, current_user)
    await selection.require_record(document, allow_unscoped=True)
    resolved_id = str(document.get("_id") or document_id)
    return {
        "document_id": resolved_id,
        "org_id": str(document.get("organization_id") or ""),
        "project_id": str(document.get("project_id") or ""),
        "contract_id": str(document.get("contract_id") or resolved_id),
    }


@router.post("/contracts/{document_id}/clauses/index", status_code=status.HTTP_202_ACCEPTED)
async def run_clause_indexing(
    document_id: str,
    db=Depends(get_db),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Kick off clause-wise indexing for a contract document (Phase 2/3 pipeline).

    Authorization + scope are checked synchronously (so a 403/422 surfaces here);
    the heavy extraction/embedding/graph work runs in the background.
    CL-4A: the contract Document is held to the navbar selection.
    """
    selection.require_selection()
    document = await _contract_document(contract_service, document_id, current_user)
    await selection.require_record(document, allow_unscoped=True)
    resolved_id = str(document.get("_id") or document_id)
    org_id = str(document.get("organization_id") or "")
    project_id = str(document.get("project_id") or "")
    contract_id = str(document.get("contract_id") or resolved_id)

    agent = ClauseChunkingAgent(db=db, policy_service=PolicyService(db=db))
    try:
        await agent.storage.authorize_processing_run(
            current_user,
            org_id=org_id,
            project_id=project_id,
            contract_id=contract_id,
            document_id=resolved_id,
        )
    except ClauseScopeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    task = asyncio.create_task(_run_clause_indexing(db, current_user, resolved_id))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return {"status": "processing", "document_id": resolved_id}


@router.get("/contracts/{document_id}/clauses")
async def list_document_clauses(
    document_id: str,
    include_retired: bool = Query(False),
    service: ClauseIndexService = Depends(get_clause_index_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """List clause records for a contract document (Clause Index tab).

    Records retired by a page-layout rebuild are left out unless
    ``include_retired=true``.

    CL-4A: the contract Document is held to the navbar selection.
    """
    selection.require_selection()
    document = await _contract_document(contract_service, document_id, current_user)
    await selection.require_record(document, allow_unscoped=True)
    org_id = str(document.get("organization_id") or "")
    project_id = str(document.get("project_id") or "")
    clauses = await service.list_clauses(
        current_user,
        document_id=document_id,
        org_id=org_id,
        project_id=project_id,
        include_retired=include_retired,
    )
    return {"document_id": document_id, "count": len(clauses), "clauses": clauses}


@router.post("/contracts/{document_id}/clauses/authorise")
async def authorise_document_clauses(
    document_id: str,
    payload: ClauseDocumentAuthoriseRequest,
    service: ClauseIndexService = Depends(get_clause_index_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Authorise every current clause of one contract document for AI use.

    One recorded decision by a Super Admin, with a reason. The contract Document
    is held to the navbar selection, like the other document-level clause routes.
    """
    selection.require_selection()
    document = await _contract_document(contract_service, document_id, current_user)
    await selection.require_record(document, allow_unscoped=True)
    resolved_id = str(document.get("_id") or document_id)
    try:
        return await service.authorise_document_clauses(
            current_user,
            document_id=resolved_id,
            org_id=str(document.get("organization_id") or ""),
            project_id=str(document.get("project_id") or ""),
            reason=payload.reason,
        )
    except ClauseAuthorisationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


def _correction_http_error(exc: Exception) -> HTTPException:
    """One mapping for the correction and review routes."""
    if isinstance(exc, (ClauseCorrectionNotFound, ClauseNotFoundError)):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clause not found")
    if isinstance(exc, ClauseRevisionConflict):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
            headers={"X-Current-Revision": str(exc.current_revision)},
        )
    if isinstance(exc, ClauseReviewForbidden):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, ClauseAuthorisationError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


_CORRECTION_ERRORS = (
    ClauseCorrectionNotFound,
    ClauseNotFoundError,
    ClauseRevisionConflict,
    ClauseReviewForbidden,
    ClauseAuthorisationError,
    ClauseCorrectionError,
)


async def _hold_clauses(clause_uids, service: ClauseCorrectionService, selection: ActiveScope) -> None:
    """Every clause named is held to the project selected in the navbar.

    A clause record carries its own organisation and project; the policy
    check runs against those. This is the second fence: a person working in
    one project cannot reach a clause of another by its identifier.
    """
    selection.require_selection()
    for clause_uid in clause_uids:
        try:
            row = await service.load(clause_uid)
        except ClauseCorrectionNotFound:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clause not found") from None
        await selection.require_record(
            {"organization_id": str(row.get("org_id") or ""), "project_id": str(row.get("project_id") or "")}
        )


@router.patch("/contracts/clauses/{clause_uid}")
async def update_clause(
    clause_uid: str,
    payload: ClauseUpdateRequest,
    service: ClauseIndexService = Depends(get_clause_index_service),
    corrections: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Quick actions of the Clause Index: edit title, mark verified, mark superseded.

    Each is recorded in the clause's revision history. Verifying and
    superseding are a Super Admin's decisions."""
    await _hold_clauses([clause_uid], corrections, selection)
    try:
        return await service.update_clause(
            current_user,
            clause_uid,
            clause_title=payload.clause_title,
            mark_verified=payload.mark_verified,
            is_superseded=payload.is_superseded,
            superseded_by_clause_id=payload.superseded_by_clause_id,
            reason=payload.reason,
            expected_revision=payload.expected_revision,
        )
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc


@router.post("/contracts/clauses/{clause_uid}/regenerate-embedding")
async def regenerate_clause_embedding(
    clause_uid: str,
    service: ClauseIndexService = Depends(get_clause_index_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Queue the clause for re-embedding."""
    try:
        return await service.regenerate_embedding(current_user, clause_uid)
    except ClauseNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clause not found")


# --------------------------------------------------------------------------- #
# Clause correction and review. The stored PDF is never changed; every write
# is recorded with who, when and why, and names the revision it was made on.
# --------------------------------------------------------------------------- #
@router.get("/contracts/clauses/{clause_uid}/review")
async def get_clause_review(
    clause_uid: str,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """What the review screen sets beside the PDF for one clause: its record,
    what was first extracted, the text of its source pages, its neighbours,
    the Special Conditions provisions that touch it (one answer per part),
    the project's order of priority and the full revision history."""
    await _hold_clauses([clause_uid], service, selection)
    try:
        return await service.detail(current_user, clause_uid)
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc


@router.get("/contracts/clauses/{clause_uid}/history")
async def get_clause_history(
    clause_uid: str,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Every correction and review decision on one clause, newest first."""
    await _hold_clauses([clause_uid], service, selection)
    try:
        return {"clause_uid": clause_uid, "history": await service.history(current_user, clause_uid)}
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc


@router.post("/contracts/clauses/{clause_uid}/corrections")
async def correct_clause(
    clause_uid: str,
    payload: ClauseCorrectionRequest,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Correct the wording, number, title, pages, classification or discipline
    of one clause. A material correction withdraws its verification and its
    authorisation for AI use until the corrected version is reviewed."""
    await _hold_clauses([clause_uid], service, selection)
    changes: Dict[str, Any] = payload.model_dump(exclude_unset=True, exclude={"reason", "expected_revision"})
    try:
        return await service.correct(
            current_user, clause_uid, changes=changes, reason=payload.reason,
            expected_revision=payload.expected_revision,
        )
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc


@router.post("/contracts/clauses/{clause_uid}/split")
async def split_clause(
    clause_uid: str,
    payload: ClauseSplitRequest,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Divide a record that holds two clauses, at a character offset of its wording."""
    await _hold_clauses([clause_uid], service, selection)
    try:
        parts = await service.split(
            current_user, clause_uid, split_at=payload.split_at, reason=payload.reason,
            expected_revision=payload.expected_revision, second_clause_no=payload.second_clause_no,
            second_clause_title=payload.second_clause_title, second_page_start=payload.second_page_start,
        )
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc
    return {"parts": parts}


@router.post("/contracts/clauses/merge")
async def merge_clauses(
    payload: ClauseMergeRequest,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Join fragments of one clause into the first. The others are retired, not deleted."""
    await _hold_clauses(payload.clause_uids, service, selection)
    try:
        return await service.merge(
            current_user, payload.clause_uids, reason=payload.reason,
            expected_revisions=payload.expected_revisions, separator=payload.separator,
            clause_no=payload.clause_no, clause_title=payload.clause_title,
        )
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc


@router.post("/contracts/clauses/boundary")
async def move_clause_boundary(
    payload: ClauseBoundaryRequest,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Move wording across the boundary between two clauses of one document.
    No word is added or lost; both clauses then await review."""
    await _hold_clauses([payload.source_uid, payload.target_uid], service, selection)
    try:
        clauses = await service.move_boundary(
            current_user, source_uid=payload.source_uid, target_uid=payload.target_uid, take=payload.take,
            split_at=payload.split_at, reason=payload.reason, expected_revisions=payload.expected_revisions,
        )
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc
    return {"clauses": clauses}


@router.post("/contracts/clauses/{clause_uid}/review")
async def review_clause(
    clause_uid: str,
    payload: ClauseReviewRequest,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin's decision on one clause: verify, authorise for AI,
    require correction, withhold, release, supersede or restore."""
    await _hold_clauses([clause_uid], service, selection)
    try:
        return await service.review(
            current_user, clause_uid, decision=payload.decision, reason=payload.reason,
            expected_revision=payload.expected_revision,
            superseded_by_clause_id=payload.superseded_by_clause_id,
        )
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc


@router.post("/contracts/{document_id}/clauses", status_code=status.HTTP_201_CREATED)
async def add_missing_clause(
    document_id: str,
    payload: ClauseAddRequest,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record a clause the readers missed, as a person read it on the page."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    try:
        return await service.add(
            current_user, **scope, clause_no=payload.clause_no, clause_title=payload.clause_title,
            text=payload.text, page_start=payload.page_start, page_end=payload.page_end, reason=payload.reason,
            contract_section=payload.contract_section, special_conditions_part=payload.special_conditions_part,
            document_type=payload.document_type, disciplines=payload.disciplines,
        )
    except ClauseScopeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    except _CORRECTION_ERRORS as exc:
        raise _correction_http_error(exc) from exc


@router.get("/contracts/{document_id}/clauses/review-summary")
async def get_clause_review_summary(
    document_id: str,
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """How many clause records of the document stand in each review state."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    return await service.summary(
        current_user, document_id=scope["document_id"], org_id=scope["org_id"], project_id=scope["project_id"]
    )


@router.get("/contracts/{document_id}/page-text")
async def get_contract_page_text(
    document_id: str,
    start: int = Query(..., ge=1),
    end: Optional[int] = Query(default=None, ge=1),
    service: ClauseCorrectionService = Depends(get_clause_correction_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The stored text of up to ten pages, to read beside the PDF."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    pages = await service.read_pages(
        current_user, document_id=scope["document_id"], org_id=scope["org_id"], project_id=scope["project_id"],
        start=start, end=end or start,
    )
    return {"document_id": scope["document_id"], "pages": pages}


# --------------------------------------------------------------------------- #
# Structure of a conditions-of-contract file, and the project's order of priority
# --------------------------------------------------------------------------- #
@router.post("/contracts/{document_id}/structure/propose")
async def propose_contract_structure(
    document_id: str,
    service: ContractStructureService = Depends(get_contract_structure_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Read the stored page text and keep a proposed section map. Changes no clause."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    try:
        return await service.propose(current_user, **scope)
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/contracts/{document_id}/structure")
async def get_contract_structure(
    document_id: str,
    service: ContractStructureService = Depends(get_contract_structure_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The stored section map, the Special Conditions items and the clause counts."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    return await service.get(
        current_user, document_id=scope["document_id"], org_id=scope["org_id"], project_id=scope["project_id"]
    )


@router.post("/contracts/{document_id}/structure/confirm")
async def confirm_contract_structure(
    document_id: str,
    payload: StructureConfirmRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin confirms how the file divides; clause records receive their section."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    try:
        return await service.confirm(
            current_user,
            **scope,
            reason=payload.reason,
            sections=None if payload.sections is None else [s.model_dump() for s in payload.sections],
        )
    except ContractStructureNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/contracts/{document_id}/structure/rebuild-general-conditions")
async def rebuild_general_conditions_clauses(
    document_id: str,
    payload: GeneralConditionsRebuildRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin has the General Conditions clause records rebuilt from the
    page layout of the stored PDF. Earlier records are retired, not deleted;
    nothing is authorised for AI."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    try:
        return await service.rebuild_general_conditions(current_user, **scope, reason=payload.reason)
    except ContractStructureNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/contract-structure/items/verify")
async def verify_special_condition_item(
    payload: StructureItemVerifyRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin confirms or corrects what one Special Conditions item does."""
    selection.require_selection()
    try:
        return await service.verify_item(
            current_user,
            modification_id=payload.modification_id,
            reason=payload.reason,
            effect=payload.effect,
            base_clause_no=payload.base_clause_no,
            verified=payload.verified,
            selection=selection,
        )
    except ContractStructureNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Special Conditions item not found")
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/contract-structure/items/classify")
async def classify_special_condition_item(
    payload: StructureItemClassifyRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin classifies a Special Conditions provision (supplement,
    partial modification, full substitution, deletion, new independent
    provision, clarification, or applicability requiring contractual review)
    and names the exact General Conditions clause, paragraph or sentence it
    affects. A whole clause is replaced or deleted only on the item's own words."""
    selection.require_selection()
    try:
        return await service.classify_item(
            current_user,
            modification_id=payload.modification_id,
            classification=payload.classification,
            reason=payload.reason,
            targets=[target.model_dump() for target in payload.targets],
            express_basis=payload.express_basis,
            disciplines=payload.disciplines,
            effective_text=payload.effective_text,
            verified=payload.verified,
            expected_revision=payload.expected_revision,
            selection=selection,
        )
    except ContractStructureNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Special Conditions item not found")
    except ClauseRevisionConflict as exc:
        raise _correction_http_error(exc) from exc
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/contract-structure/items/correct")
async def correct_special_condition_item(
    payload: StructureItemCorrectRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Correct the stored wording, heading, number or pages of one Special
    Conditions item. Its verification is withdrawn; the first reading is kept."""
    selection.require_selection()
    changes: Dict[str, Any] = payload.model_dump(
        exclude_unset=True, exclude={"reason", "expected_revision", "modification_id"}
    )
    try:
        return await service.correct_item(
            current_user, modification_id=payload.modification_id, changes=changes, reason=payload.reason,
            expected_revision=payload.expected_revision, selection=selection,
        )
    except ContractStructureNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Special Conditions item not found")
    except ClauseRevisionConflict as exc:
        raise _correction_http_error(exc) from exc
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/contract-structure/items/split")
async def split_special_condition_item(
    payload: StructureItemSplitRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Divide a stored item that holds more than one provision, so that each
    is classified on its own. No word is added or dropped."""
    selection.require_selection()
    try:
        return await service.split_item(
            current_user, modification_id=payload.modification_id, split_at=payload.split_at,
            new_item_no=payload.new_item_no, new_title=payload.new_title,
            new_page_start=payload.new_page_start, reason=payload.reason,
            expected_revision=payload.expected_revision, selection=selection,
        )
    except ContractStructureNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Special Conditions item not found")
    except ClauseRevisionConflict as exc:
        raise _correction_http_error(exc) from exc
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/contract-structure/items/history")
async def get_special_condition_item_history(
    modification_id: str = Query(..., min_length=3, max_length=200),
    service: ContractStructureService = Depends(get_contract_structure_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Every classification and correction of one Special Conditions item, newest first."""
    selection.require_selection()
    try:
        history = await service.item_history(current_user, modification_id=modification_id, selection=selection)
    except ContractStructureNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Special Conditions item not found")
    return {"modification_id": modification_id, "history": history}


@router.post("/contracts/{document_id}/structure/items", status_code=status.HTTP_201_CREATED)
async def add_special_condition_item(
    document_id: str,
    payload: StructureItemAddRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record a Special Conditions item the reader did not find, as printed."""
    scope = await _held_contract_document(document_id, contract_service, current_user, selection)
    try:
        return await service.add_item(
            current_user, **scope, special_conditions_part=payload.special_conditions_part,
            item_no=payload.item_no, title=payload.title, text=payload.text, page_start=payload.page_start,
            page_end=payload.page_end, reason=payload.reason,
        )
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/contract-structure/precedence-profile")
async def get_precedence_profile(
    contract_id: str = "primary",
    service: ContractStructureService = Depends(get_contract_structure_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The selected project's order of priority and discipline rules, if recorded."""
    project_id = selection.require_selection()
    profile = await service.get_profile(
        current_user, org_id=str(selection.organization_id or ""), project_id=project_id, contract_id=contract_id
    )
    return {"profile": profile}


@router.put("/contract-structure/precedence-profile")
async def put_precedence_profile(
    payload: PrecedenceProfileRequest,
    service: ContractStructureService = Depends(get_contract_structure_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin records the selected project's order of priority, as its contract states it."""
    project_id = selection.require_selection()
    try:
        return await service.put_profile(
            current_user,
            org_id=str(selection.organization_id or ""),
            project_id=project_id,
            contract_id=payload.contract_id,
            source_reference=payload.source_reference,
            entries=[entry.model_dump() for entry in payload.entries],
            discrepancy_rule=payload.discrepancy_rule,
            discipline_rules=[rule.model_dump() for rule in payload.discipline_rules],
            confirmed=payload.confirmed,
            reason=payload.reason,
        )
    except ContractStructureError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
