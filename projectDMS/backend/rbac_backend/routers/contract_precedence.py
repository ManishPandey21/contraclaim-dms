"""Order of priority between a project's contract documents: confirm, change under review, history.

The order itself is recorded with ``PUT /contract-structure/precedence-profile``
(see ``contract_clauses``). These routes govern it once recorded: a reviewer
confirms it, a change is proposed and takes effect only when a reviewer
approves it, supporting documents are linked, and every step is kept. The
executed Contract Agreement's verification is a separate record on the same
screen. All of it is held to the project selected in the navbar.
"""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ORG_HEADERS, PROJECT_HEADERS, ActiveScope, _first_header, resolve_active_scope
from ..services.contract_clause.precedence_governance import (
    ContractPrecedenceService,
    PrecedenceConflict,
    PrecedenceForbidden,
    PrecedenceGovernanceError,
    PrecedenceNotFound,
)
from ..services.policy_service import PolicyService
from ..services.scope_service import ScopeService

router = APIRouter(tags=["contract-precedence"])

_ERRORS = (PrecedenceNotFound, PrecedenceForbidden, PrecedenceConflict, PrecedenceGovernanceError)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PrecedenceNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, PrecedenceForbidden):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, PrecedenceConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


async def active_scope(
    request: Request,
    db=Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> ActiveScope:
    """The navbar selection, also open to ContraClaim Staff allocated to the project.

    A staff account belongs to no client organisation, so the general selection check
    refuses it. Here a staff account is admitted to exactly the organisation and
    project of a live allocation of its own (one made for a single letter or package
    does not count); every route then still asks the policy
    service for the permission, which that allocation has to name. Every other
    account goes through the general check unchanged.
    """
    organization_id = _first_header(request, ORG_HEADERS)
    project_id = _first_header(request, PROJECT_HEADERS)
    scope = ScopeService(db)
    if project_id and organization_id and scope.is_staff(current_user) and not scope.is_superadmin(current_user):
        if await scope.project_belongs_to_organization(project_id=project_id, organization_id=organization_id):
            allocations = await scope.active_expert_allocations(
                current_user, organization_id=organization_id, project_id=project_id
            )
            if any(
                not (row.get("package_id") or row.get("letter_id") or row.get("drafting_request_id"))
                for row in allocations
            ):
                return ActiveScope(db, current_user, str(organization_id), str(project_id))
    return await resolve_active_scope(db, current_user, organization_id=organization_id, project_id=project_id)


async def get_contract_precedence_service(db=Depends(get_db)) -> ContractPrecedenceService:
    return ContractPrecedenceService(db=db, policy_service=PolicyService(db=db))


_CONTRACT = Field(default="primary", min_length=1, max_length=120)
_REASON = Field(..., min_length=10, max_length=1000)


class _Entry(BaseModel):
    label: str = Field(..., min_length=1, max_length=40)
    name: str = Field(..., min_length=1, max_length=300)
    document_classes: List[str] = Field(default_factory=list)


class _DisciplineRule(BaseModel):
    discipline: str = Field(..., min_length=1, max_length=80)
    special_conditions_part: str = Field(..., min_length=1, max_length=20)
    description: str = Field(default="", max_length=500)


class ConfirmRequest(BaseModel):
    contract_id: str = _CONTRACT
    expected_revision: int = Field(..., ge=1)
    reason: str = _REASON


class ChangeRequest(BaseModel):
    contract_id: str = _CONTRACT
    source_reference: str = Field(..., min_length=3, max_length=300)
    entries: List[_Entry] = Field(..., min_length=1, max_length=60)
    discrepancy_rule: str = Field(default="", max_length=2000)
    discipline_rules: List[_DisciplineRule] = Field(default_factory=list, max_length=40)
    contractual_reference: str = Field(..., min_length=5, max_length=500)
    justification: str = Field(..., min_length=20, max_length=4000)
    supporting_document_ids: List[str] = Field(default_factory=list, max_length=20)


class DecisionRequest(BaseModel):
    approve: bool
    reason: str = _REASON


class WithdrawRequest(BaseModel):
    reason: str = _REASON


class LinkDocumentsRequest(BaseModel):
    contract_id: str = _CONTRACT
    document_ids: List[str] = Field(..., min_length=1, max_length=20)
    note: str = _REASON


class UnlinkDocumentRequest(BaseModel):
    contract_id: str = _CONTRACT
    document_id: str = Field(..., min_length=3, max_length=120)
    reason: str = _REASON


class AgreementRequest(BaseModel):
    contract_id: str = _CONTRACT
    action: str = Field(..., pattern="^(link_document|verify_reviewed|confirm_provisions|withdraw)$")
    document_id: Optional[str] = Field(default=None, max_length=120)
    statement: str = Field(default="", max_length=4000)
    effect_on_order: str = Field(default="not_assessed", pattern="^(none|changes_order|not_assessed)$")
    reason: str = _REASON


def _scope(selection: ActiveScope) -> dict:
    """A named project is needed: "All Projects" cannot own an order of priority."""
    project_id = selection.require_selection()
    return {"org_id": str(selection.organization_id or ""), "project_id": str(project_id)}


@router.get("/contract-structure/precedence")
async def get_precedence_overview(
    contract_id: str = "primary",
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The order in force, any change awaiting review, the Contract Agreement record and the history."""
    try:
        return await service.overview(current_user, **_scope(selection), contract_id=contract_id)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contract-structure/precedence/confirm")
async def confirm_precedence(
    payload: ConfirmRequest,
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin confirms the recorded order as the one in force."""
    try:
        return await service.confirm(
            current_user, **_scope(selection), contract_id=payload.contract_id,
            expected_revision=payload.expected_revision, reason=payload.reason,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contract-structure/precedence/changes", status_code=status.HTTP_201_CREATED)
async def propose_precedence_change(
    payload: ChangeRequest,
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Propose a changed order with its contractual reference and justification. Nothing takes effect."""
    try:
        return await service.propose_change(
            current_user, **_scope(selection), contract_id=payload.contract_id,
            source_reference=payload.source_reference,
            entries=[entry.model_dump() for entry in payload.entries],
            discrepancy_rule=payload.discrepancy_rule,
            discipline_rules=[rule.model_dump() for rule in payload.discipline_rules],
            contractual_reference=payload.contractual_reference, justification=payload.justification,
            supporting_document_ids=payload.supporting_document_ids,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contract-structure/precedence/changes/{change_id}/decision")
async def decide_precedence_change(
    change_id: str,
    payload: DecisionRequest,
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin approves (the change takes effect) or rejects a proposed change."""
    try:
        return await service.decide_change(
            current_user, **_scope(selection), change_id=change_id, approve=payload.approve, reason=payload.reason
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contract-structure/precedence/changes/{change_id}/withdraw")
async def withdraw_precedence_change(
    change_id: str,
    payload: WithdrawRequest,
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The proposer, or a Super Admin, withdraws a proposal that is awaiting review."""
    try:
        return await service.withdraw_change(
            current_user, **_scope(selection), change_id=change_id, reason=payload.reason
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contract-structure/precedence/documents")
async def link_precedence_documents(
    payload: LinkDocumentsRequest,
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Link documents held for the project to its order of priority."""
    try:
        return await service.link_documents(
            current_user, **_scope(selection), contract_id=payload.contract_id,
            document_ids=payload.document_ids, note=payload.note,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contract-structure/precedence/documents/unlink")
async def unlink_precedence_document(
    payload: UnlinkDocumentRequest,
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A Super Admin removes a link; the history keeps that it existed."""
    try:
        return await service.unlink_document(
            current_user, **_scope(selection), contract_id=payload.contract_id,
            document_id=payload.document_id, reason=payload.reason,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contract-structure/precedence/agreement")
async def update_contract_agreement_verification(
    payload: AgreementRequest,
    service: ContractPrecedenceService = Depends(get_contract_precedence_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record where verification of the executed Contract Agreement stands. Separate from the order."""
    try:
        return await service.update_agreement(
            current_user, **_scope(selection), contract_id=payload.contract_id, action=payload.action,
            document_id=payload.document_id, statement=payload.statement,
            effect_on_order=payload.effect_on_order, reason=payload.reason,
        )
    except _ERRORS as exc:
        raise _http_error(exc) from exc
