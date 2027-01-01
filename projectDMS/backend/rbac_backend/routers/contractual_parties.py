"""Contractual Parties of a project, and the sender and recipient of its letters.

The project's own list of who is the Employer, the Contractor, the Engineer,
the Engineer's Representative, the General Consultant and every other
participant under its Contract, with the names each answers to. The records
are the event register's party list; these routes work for any project,
whether or not the register is switched on for it, because a party list is
part of registering a project.

Reading needs the right to view the project's documents. Registering or
changing a party, merging two records, saving a new name and applying a
reconciliation need the right to administer the project's chronology, as
setting a party's role always has. Confirming who wrote one letter needs the
right to edit the chronology. Every change takes a reason and is kept in the
record's history. Rules: ``services/contractual_parties``.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..services.contractual_parties.service import ContractualPartyService
from ..services.event_register.service import RegisterNotFound
from ..services.event_register.store import RegisterConflict, RegisterError
from ..services.policy_service import PolicyService
from ..utils.error_handler import BaseDomainError

router = APIRouter(tags=["contractual-parties"])

_ERRORS = (RegisterNotFound, RegisterConflict, RegisterError)
_ROLE = ("^(employer|engineer|engineers_representative|general_consultant|project_management_consultant|contractor|"
         "subcontractor|designer|authority|other|unidentified)$")
_APPOINTED = ("^(employer|engineer|engineers_representative|general_consultant|project_management_consultant|contractor|"
              "subcontractor|designer|authority|other)$")


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, RegisterNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, RegisterConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


async def get_contractual_party_service(db=Depends(get_db)) -> ContractualPartyService:
    return ContractualPartyService(db, PolicyService(db=db))


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AppointmentBody(_Body):
    appointment_id: Optional[str] = Field(None, max_length=64)
    role: str = Field(..., pattern=_APPOINTED)
    effective_from: Optional[date] = None
    effective_to: Optional[date] = None
    authority: Optional[str] = Field(None, max_length=2000)
    document_ids: List[str] = Field(default_factory=list, max_length=50)
    active: bool = True


class RepresentativeBody(_Body):
    representative_id: Optional[str] = Field(None, max_length=64)
    name: str = Field(..., min_length=1, max_length=200)
    designation: Optional[str] = Field(None, max_length=200)
    email: Optional[str] = Field(None, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    authority: Optional[str] = Field(None, max_length=2000)
    effective_from: Optional[date] = None
    effective_to: Optional[date] = None
    document_ids: List[str] = Field(default_factory=list, max_length=50)
    active: bool = True


class PartyBody(_Body):
    """A contractual party of the project. There is no field for an account, an account's role or the represented party."""

    party_label: str = Field(..., min_length=1, max_length=300)
    party_role: str = Field(..., pattern=_ROLE)
    short_name: Optional[str] = Field(None, max_length=120)
    abbreviation: Optional[str] = Field(None, max_length=40)
    aliases: List[str] = Field(default_factory=list, max_length=100)
    email_domains: List[str] = Field(default_factory=list, max_length=20)
    #: How this party's own letter numbers begin. A letter whose number begins like another party's is not matched by name alone.
    letter_number_prefixes: List[str] = Field(default_factory=list, max_length=20)
    appointments: List[AppointmentBody] = Field(default_factory=list, max_length=20)
    representatives: List[RepresentativeBody] = Field(default_factory=list, max_length=100)
    active: bool = True
    address_book_party_id: Optional[str] = Field(None, max_length=120)
    reason: str = Field(..., min_length=10, max_length=2000)

    def record(self) -> Dict[str, Any]:
        return self.model_dump(exclude={"reason"})


class MergeBody(_Body):
    into_party_key: str = Field(..., min_length=1, max_length=200)
    reason: str = Field(..., min_length=10, max_length=2000)


class ApplyBody(_Body):
    #: From the preview. Applying is refused when the party list or the letters changed since.
    fingerprint: str = Field(..., min_length=64, max_length=64)
    reason: str = Field(..., min_length=10, max_length=2000)


class ConfirmBody(_Body):
    side: str = Field(..., pattern="^(sender|recipient)$")
    #: The party the name on the letter is. ``null``: the name is no registered party.
    party_key: Optional[str] = Field(None, min_length=1, max_length=200)
    #: Keep the spelling on this letter as a name of the party for later letters.
    save_as_alias: bool = False
    #: The role the party wrote or received this letter in, when it holds more than one.
    capacity: Optional[str] = Field(None, pattern=_ROLE)
    reason: str = Field(..., min_length=10, max_length=2000)


@router.get("/contractual-parties")
async def list_contractual_parties(
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    include_merged: bool = Query(False),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """The contractual parties of one project, with the names each answers to and the roles in force today."""
    try:
        return await service.list_parties(current_user, org_id=organization_id, project_id=project_id,
                                          include_merged=include_merged)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contractual-parties", status_code=status.HTTP_201_CREATED)
async def register_contractual_party(
    body: PartyBody,
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Register a party of the project. Its identifier is made from its official name and never changes."""
    try:
        return await service.save_party(current_user, org_id=organization_id, project_id=project_id, party_key=None,
                                        payload=body.record(), reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/contractual-parties/reconciliation/preview")
async def preview_party_reconciliation(
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """What matching every letter of the project against its party list would give. Writes nothing."""
    try:
        return await service.preview(current_user, org_id=organization_id, project_id=project_id)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contractual-parties/reconciliation/apply")
async def apply_party_reconciliation(
    body: ApplyBody,
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Write the previewed result beside each letter's sender and recipient. The text on the letter is kept."""
    try:
        return await service.apply(current_user, org_id=organization_id, project_id=project_id,
                                   fingerprint=body.fingerprint, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/contractual-parties/documents/{document_id}")
async def read_document_parties(
    document_id: str,
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Who the sender and the recipient of one letter are, beside the text as written."""
    try:
        return await service.document_parties(current_user, org_id=organization_id, project_id=project_id,
                                              document_id=document_id)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contractual-parties/documents/{document_id}/confirm")
async def confirm_document_party(
    document_id: str,
    body: ConfirmBody,
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """A person says who the sender or recipient of a letter is, and may keep the spelling as a name of that party."""
    try:
        return await service.confirm_document_party(
            current_user, org_id=organization_id, project_id=project_id, document_id=document_id, side=body.side,
            party_key=body.party_key, save_as_alias=body.save_as_alias, reason=body.reason,
            capacity=body.capacity)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/contractual-parties/{party_key}")
async def read_contractual_party(
    party_key: str,
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """One party with the history of its record."""
    try:
        return await service.get_party(current_user, org_id=organization_id, project_id=project_id, party_key=party_key)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.put("/contractual-parties/{party_key}")
async def change_contractual_party(
    party_key: str,
    body: PartyBody,
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Change a party's record, with a reason. Earlier values stay in the history."""
    try:
        return await service.save_party(current_user, org_id=organization_id, project_id=project_id,
                                        party_key=party_key, payload=body.record(), reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/contractual-parties/{party_key}/merge")
async def merge_contractual_party(
    party_key: str,
    body: MergeBody,
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    service: ContractualPartyService = Depends(get_contractual_party_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Two records are one party: this one becomes names of the other and is kept as history."""
    try:
        return await service.merge_parties(current_user, org_id=organization_id, project_id=project_id,
                                           party_key=party_key, into_party_key=body.into_party_key, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc
