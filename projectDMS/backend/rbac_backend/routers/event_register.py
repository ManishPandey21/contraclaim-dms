"""The Master Contractual Event Register: read routes (Phase 1).

Events with their developments in one of three computed views, contractual
provisions and their occurrences, the Potential Claims Register and the
history of any record. All of it is held to the project selected in the
navbar and answers nothing until ``EVENT_REGISTER_ENABLED`` is set. Rules:
``services/event_register``.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ..core.config import settings
from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ActiveScope
from ..services.event_register.service import EventRegisterService, RegisterNotFound
from ..services.event_register.store import RegisterConflict, RegisterError
from ..services.policy_service import PolicyService
from .decision_documents import _scope, active_scope

router = APIRouter(tags=["event-register"])

_ERRORS = (RegisterNotFound, RegisterConflict, RegisterError)
_VIEW = "^(live_working|reviewed|evidence_grade)$"
_KIND = "^(assertion|development|event|issue|provision_entry|obligation_instance|potential_claim|party_role)$"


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


@router.get("/event-register/potential-claims", dependencies=[Depends(register_enabled)])
async def list_potential_claims(
    service: EventRegisterService = Depends(get_event_register_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """The Potential Claims Register of the represented party. Assessments, not claims."""
    try:
        return await service.list_potential_claims(current_user, **_scope(selection))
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
