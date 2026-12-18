"""Clause Index API — read + editorial actions for the contract viewer (Phase 4)."""

from __future__ import annotations

import asyncio
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ActiveScope, active_scope
from ..services.contract_clause.agent import ClauseChunkingAgent
from ..services.contract_clause.index_service import (
    ClauseAuthorisationError,
    ClauseIndexService,
    ClauseMergeError,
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


async def get_contract_service() -> ContractService:
    return ContractService()


async def get_contract_structure_service(db=Depends(get_db)) -> ContractStructureService:
    return ContractStructureService(db=db, policy_service=PolicyService(db=db))


class ClauseUpdateRequest(BaseModel):
    clause_title: Optional[str] = None
    mark_verified: bool = False
    is_superseded: Optional[bool] = None
    superseded_by_clause_id: Optional[str] = None


class ClauseMergeRequest(BaseModel):
    clause_uids: List[str] = Field(..., min_length=2)


class ClauseDocumentAuthoriseRequest(BaseModel):
    reason: str = Field(..., min_length=10, max_length=500)


class ClauseSplitRequest(BaseModel):
    split_at: int = Field(..., gt=0)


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


async def _held_contract_document(document_id, contract_service, current_user, selection) -> dict:
    """The contract Document, held to the navbar selection (CL-4A)."""
    selection.require_selection()
    document = await contract_service.get_contract_document(document_id, current_user)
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
    document = await contract_service.get_contract_document(document_id, current_user)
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
    service: ClauseIndexService = Depends(get_clause_index_service),
    contract_service: ContractService = Depends(get_contract_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """List clause records for a contract document (Clause Index tab).

    CL-4A: the contract Document is held to the navbar selection.
    """
    selection.require_selection()
    document = await contract_service.get_contract_document(document_id, current_user)
    await selection.require_record(document, allow_unscoped=True)
    org_id = str(document.get("organization_id") or "")
    project_id = str(document.get("project_id") or "")
    clauses = await service.list_clauses(
        current_user, document_id=document_id, org_id=org_id, project_id=project_id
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
    document = await contract_service.get_contract_document(document_id, current_user)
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


@router.patch("/contracts/clauses/{clause_uid}")
async def update_clause(
    clause_uid: str,
    payload: ClauseUpdateRequest,
    service: ClauseIndexService = Depends(get_clause_index_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Edit clause title, mark verified, or mark superseded."""
    try:
        return await service.update_clause(
            current_user,
            clause_uid,
            clause_title=payload.clause_title,
            mark_verified=payload.mark_verified,
            is_superseded=payload.is_superseded,
            superseded_by_clause_id=payload.superseded_by_clause_id,
        )
    except ClauseNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clause not found")
    except ClauseAuthorisationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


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


@router.post("/contracts/clauses/{clause_uid}/split")
async def split_clause(
    clause_uid: str,
    payload: ClauseSplitRequest,
    service: ClauseIndexService = Depends(get_clause_index_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Split a clause into two parts at a character offset."""
    try:
        return {"parts": await service.split_clause(current_user, clause_uid, payload.split_at)}
    except ClauseNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clause not found")
    except ClauseMergeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post("/contracts/clauses/merge")
async def merge_clauses(
    payload: ClauseMergeRequest,
    service: ClauseIndexService = Depends(get_clause_index_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Merge multiple clauses into the first."""
    try:
        return await service.merge_clauses(current_user, payload.clause_uids)
    except ClauseNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clause not found")
    except ClauseMergeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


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
