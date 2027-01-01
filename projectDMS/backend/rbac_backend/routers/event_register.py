"""The Master Contractual Event Register: read routes (Phase 1).

Events with their developments in one of three computed views, contractual
provisions and their occurrences, the Potential Claims Register and the
history of any record. All of it is held to the project selected in the
navbar and answers nothing until ``EVENT_REGISTER_ENABLED`` is set. Rules:
``services/event_register``.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from ..core.config import settings
from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ActiveScope
from ..services.event_register.claim_service import ClaimService
from ..services.event_register.exports import ExportService
from ..services.event_register.review_service import ReviewService
from ..services.event_register.service import EventRegisterService, RegisterNotFound
from ..services.event_register.statement_proposer import build_statement_service
from ..services.event_register.statement_service import StatementService
from ..services.event_register.store import RegisterConflict, RegisterError
from ..services.policy_service import PolicyService
from ..utils.error_handler import BaseDomainError
from .decision_documents import _scope, active_scope

router = APIRouter(tags=["event-register"])

_ERRORS = (RegisterNotFound, RegisterConflict, RegisterError)
_VIEW = "^(live_working|reviewed|evidence_grade)$"
_KIND = "^(assertion|development|event|issue|provision_entry|obligation_instance|potential_claim|party_role|record_link)$"


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, RegisterNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, RegisterConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


async def register_enabled() -> None:
    if not settings.EVENT_REGISTER_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The event register is not switched on")


async def get_event_register_service(db=Depends(get_db)) -> EventRegisterService:
    return EventRegisterService(db=db, policy_service=PolicyService(db=db))


def _instant(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@router.get("/event-register/events", dependencies=[Depends(register_enabled)])
async def list_events(
    view: str = Query("live_working", pattern=_VIEW),
    as_of: Optional[datetime] = Query(None, description="Show the register as it stood at this time"),
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Events of the project in one view; every development carries its label."""
    try:
        return await service.list_events(current_user, **_scope(selection), view=view, as_of=_instant(as_of))
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/events/{reference}", dependencies=[Depends(register_enabled)])
async def get_event(
    reference: str,
    view: str = Query("live_working", pattern=_VIEW),
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """One event by its Event ID or identifier. An identifier of a merged event leads to the event it joined."""
    try:
        return await service.get_event(current_user, **_scope(selection), reference=reference, view=view)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/views", dependencies=[Depends(register_enabled)])
async def list_views(
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The thirteen views of the register. Each is a selection and grouping of the same records."""
    try:
        return await service.list_views(current_user, **_scope(selection))
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/views/{view_key}", dependencies=[Depends(register_enabled)])
async def read_view(
    view_key: str,
    reading: str = Query("live_working", pattern=_VIEW),
    as_of_date: Optional[date] = Query(None, description="Show the chronology as it stood on this day"),
    reference: Optional[str] = Query(None, max_length=64, description="For the event view: an Event ID"),
    group: Optional[str] = Query(None, pattern="^(location|asset)$"),
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """One view through one reading, today or as of a day. Unreviewed entries appear only in the Live Working reading."""
    try:
        return await service.read_view(current_user, **_scope(selection), view_key=view_key, reading=reading,
                                       as_of_date=as_of_date, reference=reference, group=group)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/issues", dependencies=[Depends(register_enabled)])
async def list_issues(
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    try:
        return await service.list_issues(current_user, **_scope(selection))
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/provisions", dependencies=[Depends(register_enabled)])
async def list_provisions(
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Obligations, rights, notice requirements and time limits, each derived from one authorised clause."""
    try:
        return await service.list_provisions(current_user, **_scope(selection))
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/obligations", dependencies=[Depends(register_enabled)])
async def list_obligations(
    as_of: Optional[date] = Query(None, description="The day the states are computed for; today by default"),
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Occurrences of provisions in the project, with the due date, its basis and the state on the given day."""
    try:
        return await service.list_obligations(current_user, **_scope(selection), as_of=as_of)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/revisions/{record_kind}/{record_id}", dependencies=[Depends(register_enabled)])
async def list_revisions(
    record_id: str,
    record_kind: str,
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Every change to one record, oldest first."""
    try:
        return await service.revisions(current_user, **_scope(selection), record_kind=record_kind, record_id=record_id)
    except _ERRORS as exc:
        raise _http_error(exc) from exc


# --------------------------------------------------------------------------- #
# Phase 2: statements of letters and the party role map
# --------------------------------------------------------------------------- #
_REVIEW_STATE = "^(unreviewed|reviewed|verified|rejected)$"
_STANCE = "^(alleges|admits|denies|disputes|reserves|requests|instructs|undertakes|notifies)$"
_ROLE = ("^(employer|engineer|engineers_representative|general_consultant|project_management_consultant|contractor|"
         "subcontractor|designer|authority|other|unidentified)$")
_DATE_TYPE = "^(occurrence|document|notified|received|due|period_start|period_end)$"
_PRECISION = "^(exact|month|approximate|not_stated)$"


async def get_statement_service(db=Depends(get_db)) -> StatementService:
    return build_statement_service(db, PolicyService(db=db))


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoteRequest(_Body):
    note: Optional[str] = Field(None, max_length=2000)


class ReasonRequest(_Body):
    reason: str = Field(..., min_length=10, max_length=2000)


class DateMentionBody(_Body):
    date_type: str = Field(..., pattern=_DATE_TYPE)
    value: Optional[date] = None
    text_as_written: Optional[str] = Field(None, max_length=120)
    precision: str = Field("exact", pattern=_PRECISION)


class CorrectionRequest(_Body):
    """How the statement should have been read. There is no field for whether it is true."""

    reason: str = Field(..., min_length=10, max_length=2000)
    stance: Optional[str] = Field(None, pattern=_STANCE)
    event_type: Optional[str] = Field(None, min_length=2, max_length=80)
    dates: Optional[List[DateMentionBody]] = Field(None, max_length=20)
    proposition: Optional[str] = Field(None, min_length=3, max_length=300)
    #: A party of the project's role map.
    party_key: Optional[str] = Field(None, min_length=1, max_length=200)
    #: Only ``position``: a correction cannot make a statement a record.
    kind: Optional[str] = Field(None, pattern="^position$")


class PartyRoleRequest(_Body):
    party_label: str = Field(..., min_length=1, max_length=300)
    party_role: str = Field(..., pattern=_ROLE)
    aliases: List[str] = Field(default_factory=list, max_length=50)
    reason: str = Field(..., min_length=10, max_length=2000)


@router.post("/event-register/documents/{document_id}/statements", dependencies=[Depends(register_enabled)])
async def take_statements(
    document_id: str,
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Take the statements of one letter from its page text. Doing it again for the same revision adds nothing."""
    try:
        return await service.extract_document(current_user, **_scope(selection), document_id=document_id,
                                              selection=selection)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/statements", dependencies=[Depends(register_enabled)])
async def list_statements(
    document_id: Optional[str] = Query(None, max_length=120),
    review_state: Optional[str] = Query(None, pattern=_REVIEW_STATE),
    include_replaced: bool = Query(False),
    limit: int = Query(200, ge=1, le=500),
    skip: int = Query(0, ge=0),
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Statements of the project's letters, each with whose statement it is, its page and its revision."""
    try:
        return await service.list_statements(current_user, **_scope(selection), document_id=document_id,
                                             review_state=review_state, include_replaced=include_replaced,
                                             limit=limit, skip=skip)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/statements/{assertion_id}", dependencies=[Depends(register_enabled)])
async def get_statement(
    assertion_id: str,
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """One statement with the words it cites, read from the page."""
    try:
        return await service.get_statement(current_user, **_scope(selection), assertion_id=assertion_id,
                                           selection=selection)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/statements/{assertion_id}/review", dependencies=[Depends(register_enabled)])
async def review_statement(
    assertion_id: str,
    body: NoteRequest,
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record that the statement matches the page. This does not say the statement is true."""
    try:
        return await service.review(current_user, **_scope(selection), assertion_id=assertion_id, note=body.note)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/statements/{assertion_id}/verify", dependencies=[Depends(register_enabled)])
async def verify_statement(
    assertion_id: str,
    body: NoteRequest,
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A second, different person confirms the statement matches the page."""
    try:
        return await service.verify(current_user, **_scope(selection), assertion_id=assertion_id, note=body.note)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/statements/{assertion_id}/reject", dependencies=[Depends(register_enabled)])
async def reject_statement(
    assertion_id: str,
    body: ReasonRequest,
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record that the statement was not read correctly from the page. The record is kept."""
    try:
        return await service.reject(current_user, **_scope(selection), assertion_id=assertion_id, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/statements/{assertion_id}/correct", dependencies=[Depends(register_enabled)])
async def correct_statement(
    assertion_id: str,
    body: CorrectionRequest,
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Replace how a statement was read with a named person's reading. The earlier reading is kept."""
    changes: Dict[str, Any] = body.model_dump(exclude={"reason"}, exclude_none=True, mode="json")
    try:
        return await service.correct(current_user, **_scope(selection), assertion_id=assertion_id, changes=changes,
                                     reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/party-roles", dependencies=[Depends(register_enabled)])
async def list_party_roles(
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Who is the Employer, the Engineer and the Contractor under the Contract of this project."""
    try:
        return await service.list_party_roles(current_user, **_scope(selection))
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/party-roles/propose", dependencies=[Depends(register_enabled)])
async def propose_party_roles(
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """List the senders and recipients of the project's letters as parties with no role yet."""
    try:
        return await service.propose_party_roles(current_user, **_scope(selection))
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.put("/event-register/party-roles/{party_key}", dependencies=[Depends(register_enabled)])
async def set_party_role(
    party_key: str,
    body: PartyRoleRequest,
    service: StatementService = Depends(get_statement_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record who a named party is under the Contract, with a reason. Earlier values stay in the history."""
    try:
        return await service.set_party_role(current_user, **_scope(selection), party_key=party_key,
                                            party_label=body.party_label, party_role=body.party_role,
                                            aliases=body.aliases, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------------- #
# Review of events and developments (Phase 6)
# ---------------------------------------------------------------------- #
async def get_review_service(db=Depends(get_db)) -> ReviewService:
    return ReviewService(db=db, policy_service=PolicyService(db=db))


class EventCorrectionRequest(_Body):
    """The descriptive fields of an event. There is no field here for responsibility, entitlement or outcome."""

    reason: str = Field(..., min_length=10, max_length=2000)
    expected_revision: Optional[int] = Field(None, ge=1)
    title: Optional[str] = Field(None, min_length=1, max_length=300)
    description: Optional[str] = Field(None, max_length=4000)
    category: Optional[str] = Field(None, max_length=80)
    asset_type: Optional[str] = Field(None, max_length=120)
    location: Optional[str] = Field(None, max_length=300)
    work_type: Optional[str] = Field(None, max_length=120)
    issue_nature: Optional[str] = Field(None, max_length=120)


class MergeRequest(_Body):
    into: str = Field(..., min_length=3, max_length=64, description="Event ID or identifier of the event to join")
    reason: str = Field(..., min_length=10, max_length=2000)


class SplitRequest(_Body):
    development_ids: List[str] = Field(..., min_length=1, max_length=200)
    title: str = Field(..., min_length=1, max_length=300)
    reason: str = Field(..., min_length=10, max_length=2000)


class MoveRequest(_Body):
    into: str = Field(..., min_length=3, max_length=64)
    development_ids: List[str] = Field(..., min_length=1, max_length=200)
    reason: str = Field(..., min_length=10, max_length=2000)


@router.post("/event-register/events/{reference}/review", dependencies=[Depends(register_enabled)])
async def review_event(
    reference: str,
    body: NoteRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record that a person compared the event with its sources. This does not say what happened."""
    try:
        return await service.review_event(current_user, **_scope(selection), reference=reference, note=body.note)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/events/{reference}/verify", dependencies=[Depends(register_enabled)])
async def verify_event(
    reference: str,
    body: NoteRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A second, different person confirms the event against its sources."""
    try:
        return await service.review_event(current_user, **_scope(selection), reference=reference, note=body.note, verify=True)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/events/{reference}/correct", dependencies=[Depends(register_enabled)])
async def correct_event(
    reference: str,
    body: EventCorrectionRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Correct how the event is described. The corrected fields are kept from later automatic runs."""
    try:
        return await service.correct_event(
            current_user, **_scope(selection), reference=reference, reason=body.reason, expected_revision=body.expected_revision,
            changes=body.model_dump(exclude_unset=True, exclude={"reason", "expected_revision"}),
        )
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/events/{reference}/merge", dependencies=[Depends(register_enabled)])
async def merge_event(
    reference: str,
    body: MergeRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Merge this event into another. Its Event ID keeps leading to the event it joined."""
    try:
        return await service.merge_event(current_user, **_scope(selection), reference=reference, into_reference=body.into, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/events/{reference}/unmerge", dependencies=[Depends(register_enabled)])
async def unmerge_event(
    reference: str,
    body: ReasonRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Undo a merge: the event is active again under its own Event ID."""
    try:
        return await service.unmerge_event(current_user, **_scope(selection), reference=reference, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/events/{reference}/split", dependencies=[Depends(register_enabled)])
async def split_event(
    reference: str,
    body: SplitRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Open a new event from some of this event's developments."""
    try:
        return await service.split_event(current_user, **_scope(selection), reference=reference, development_ids=body.development_ids,
                                           title=body.title, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/events/{reference}/move-developments", dependencies=[Depends(register_enabled)])
async def move_developments(
    reference: str,
    body: MoveRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Move developments to another existing event."""
    try:
        return await service.move_developments(current_user, **_scope(selection), reference=reference, into_reference=body.into,
                                                 development_ids=body.development_ids, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/developments/{development_id}/review", dependencies=[Depends(register_enabled)])
async def review_development(
    development_id: str,
    body: NoteRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Record that a person compared the development with its source."""
    try:
        return await service.review_development(current_user, **_scope(selection), development_id=development_id, note=body.note)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/developments/{development_id}/verify", dependencies=[Depends(register_enabled)])
async def verify_development(
    development_id: str,
    body: NoteRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A second, different person confirms the development against its source."""
    try:
        return await service.review_development(current_user, **_scope(selection), development_id=development_id, note=body.note, verify=True)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/developments/{development_id}/reject", dependencies=[Depends(register_enabled)])
async def reject_development(
    development_id: str,
    body: ReasonRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Reject a development: it leaves every reading and stays on record."""
    try:
        return await service.reject_development(current_user, **_scope(selection), development_id=development_id, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/developments/{development_id}/restore", dependencies=[Depends(register_enabled)])
async def restore_development(
    development_id: str,
    body: ReasonRequest,
    service: ReviewService = Depends(get_review_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Undo a rejection. The development returns unreviewed."""
    try:
        return await service.restore_development(current_user, **_scope(selection), development_id=development_id, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------------- #
# Links to claims and variations, and the Potential Claims Register (Phase 5)
# ---------------------------------------------------------------------- #
_TARGET = "^(claim|variation)$"
_RELATION = ("^(relates_to|supports_claim|rebuts_claim|indicates_potential_cause_of_delay|"
             "indicates_potential_cause_of_variation|indicates_potential_breach|indicates_potential_entitlement)$")


async def get_claim_service(db=Depends(get_db)) -> ClaimService:
    return ClaimService(db=db, policy_service=PolicyService(db=db))


class RecordLinkRequest(_Body):
    """A link between an event and a claim or variation. No relation says caused, established or entitled."""

    target_type: str = Field(..., pattern=_TARGET)
    target_id: str = Field(..., min_length=1, max_length=64)
    relation: str = Field(..., pattern=_RELATION)
    basis_development_ids: List[str] = Field(default_factory=list, max_length=200)
    note: Optional[str] = Field(None, max_length=1000)


class ExposureBody(_Body):
    value: float = Field(..., ge=0)
    unit: str = Field(..., min_length=1, max_length=40)
    note: Optional[str] = Field(None, max_length=1000)


class PotentialClaimBody(_Body):
    """An assessment for the represented party. Its perspective follows the project's record and is not typed in."""

    title: Optional[str] = Field(None, min_length=1, max_length=300)
    event_references: Optional[List[str]] = Field(None, max_length=200)
    issue_uuids: Optional[List[str]] = Field(None, max_length=200)
    provision_entry_ids: Optional[List[str]] = Field(None, max_length=200)
    supporting_development_ids: Optional[List[str]] = Field(None, max_length=500)
    contrary_development_ids: Optional[List[str]] = Field(None, max_length=500)
    potential_time_exposure: Optional[List[ExposureBody]] = Field(None, max_length=20)
    potential_cost_exposure: Optional[List[ExposureBody]] = Field(None, max_length=20)
    evidence_gaps: Optional[List[str]] = Field(None, max_length=50)
    recommended_actions: Optional[List[str]] = Field(None, max_length=50)


class PotentialClaimCreate(PotentialClaimBody):
    title: str = Field(..., min_length=1, max_length=300)


class PotentialClaimChange(PotentialClaimBody):
    reason: str = Field(..., min_length=10, max_length=2000)


class SubmittedClaimRequest(_Body):
    claim_id: str = Field(..., min_length=1, max_length=64)
    reason: str = Field(..., min_length=10, max_length=2000)


@router.get("/event-register/record-links", dependencies=[Depends(register_enabled)])
async def list_record_links(
    reference: Optional[str] = Query(None, max_length=64),
    target_type: Optional[str] = Query(None, pattern=_TARGET),
    target_id: Optional[str] = Query(None, max_length=64),
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Links between events and claims or variations. Each is a proposal or a checked link, never a finding."""
    try:
        return await service.list_links(current_user, **_scope(selection), reference=reference, target_type=target_type,
                                        target_id=target_id)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/events/{reference}/record-links", dependencies=[Depends(register_enabled)])
async def link_event_to_record(
    reference: str,
    body: RecordLinkRequest,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Link an event to a claim or variation of the same project. Does not establish entitlement, causation or responsibility."""
    try:
        return await service.link(
            current_user, **_scope(selection), reference=reference, target_type=body.target_type, target_id=body.target_id,
            relation=body.relation, basis_development_ids=body.basis_development_ids, note=body.note,
        )
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/record-links/{link_id}/review", dependencies=[Depends(register_enabled)])
async def review_record_link(
    link_id: str,
    body: NoteRequest,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """One named person records that the link was checked against the event and the record."""
    try:
        return await service.review_link(current_user, **_scope(selection), link_id=link_id, note=body.note)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/record-links/{link_id}/verify", dependencies=[Depends(register_enabled)])
async def verify_record_link(
    link_id: str,
    body: NoteRequest,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A second, different person confirms the link."""
    try:
        return await service.review_link(current_user, **_scope(selection), link_id=link_id, note=body.note, verify=True)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/record-links/{link_id}/withdraw", dependencies=[Depends(register_enabled)])
async def withdraw_record_link(
    link_id: str,
    body: ReasonRequest,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Withdraw a link. It stays on record with who withdrew it and why."""
    try:
        return await service.withdraw_link(current_user, **_scope(selection), link_id=link_id, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.get("/event-register/potential-claims", dependencies=[Depends(register_enabled)])
async def list_potential_claims(
    include_earlier: bool = Query(False),
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The Potential Claims Register of the represented party. Assessments, not claims."""
    try:
        return await service.list_potential_claims(current_user, **_scope(selection), include_earlier=include_earlier)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/potential-claims", dependencies=[Depends(register_enabled)])
async def create_potential_claim(
    body: PotentialClaimCreate,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Prepare an assessment for the represented party."""
    try:
        return await service.create_potential_claim(current_user, **_scope(selection),
                                                    body=body.model_dump(exclude_unset=True))
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/potential-claims/{potential_claim_uuid}/change", dependencies=[Depends(register_enabled)])
async def change_potential_claim(
    potential_claim_uuid: str,
    body: PotentialClaimChange,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Change an assessment. It returns to unreviewed."""
    try:
        return await service.update_potential_claim(
            current_user, **_scope(selection), potential_claim_uuid=potential_claim_uuid, reason=body.reason,
            body=body.model_dump(exclude_unset=True, exclude={"reason"}),
        )
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/potential-claims/{potential_claim_uuid}/review", dependencies=[Depends(register_enabled)])
async def review_potential_claim(
    potential_claim_uuid: str,
    body: NoteRequest,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """A different person from the author records a review of the assessment."""
    try:
        return await service.review_potential_claim(current_user, **_scope(selection),
                                                    potential_claim_uuid=potential_claim_uuid, note=body.note)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/potential-claims/{potential_claim_uuid}/withdraw", dependencies=[Depends(register_enabled)])
async def withdraw_potential_claim(
    potential_claim_uuid: str,
    body: ReasonRequest,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Withdraw an assessment. It stays on record."""
    try:
        return await service.withdraw_potential_claim(current_user, **_scope(selection),
                                                      potential_claim_uuid=potential_claim_uuid, reason=body.reason)
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/event-register/potential-claims/{potential_claim_uuid}/link-claim", dependencies=[Depends(register_enabled)])
async def link_potential_claim_to_claim(
    potential_claim_uuid: str,
    body: SubmittedClaimRequest,
    service: ClaimService = Depends(get_claim_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Point the assessment at the claim that was submitted. The claim is not changed."""
    try:
        return await service.link_submitted_claim(
            current_user, **_scope(selection), potential_claim_uuid=potential_claim_uuid, claim_id=body.claim_id, reason=body.reason,
        )
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc


# --------------------------------------------------------------------------- #
# Exports (Phase 7)
# --------------------------------------------------------------------------- #
async def get_export_service(db=Depends(get_db)) -> ExportService:
    return ExportService(db, PolicyService(db))


def _link_base(request: Request) -> Optional[str]:
    """The address of the application the person is using, taken only when it is one this server serves."""
    origin = (request.headers.get("origin") or "").rstrip("/")
    allowed = {str(item).rstrip("/") for item in (settings.CORS_ORIGINS or [])}
    return origin if origin and origin in allowed else None


@router.get("/event-register/export", dependencies=[Depends(register_enabled)])
async def export_register(
    request: Request,
    file_format: str = Query("xlsx", alias="format", pattern="^(xlsx|docx|pdf)$"),
    reading: str = Query("live_working", pattern=_VIEW),
    as_of_date: Optional[date] = Query(None, description="Export the chronology as it stood on this day"),
    service: ExportService = Depends(get_export_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The register as a file, from one reading. The file names its reading; the export is written to the audit trail."""
    try:
        made = await service.export(current_user, **_scope(selection), file_format=file_format, reading=reading,
                                    as_of_date=as_of_date, link_base=_link_base(request))
    except (BaseDomainError, HTTPException):
        raise
    except _ERRORS as exc:
        raise _http_error(exc) from exc
    return Response(content=made["content"], media_type=made["media_type"], headers={
        "Content-Disposition": f'attachment; filename="{made["filename"]}"',
        "X-Register-Reading": reading, "X-Register-Digest": made["digest"], "Cache-Control": "no-store",
    })
