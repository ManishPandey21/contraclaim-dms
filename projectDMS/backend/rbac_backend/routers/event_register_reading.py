"""The register as drafting reads it (Phase 9): one read route.

``GET /api/event-register/drafting-reading`` returns the evidence-grade
entries of the selected project that a letter, a claim, an assessment or a
pleading may rely on, each attributed to the party that made the statement.
It answers 404 until the register and its drafting switch are both on and the
project is in the pilot list. Rules: ``services/event_register/reading.py``.
"""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ..core.config import settings
from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user
from ..core.tenant_context import ActiveScope
from ..services.event_register.reading import RegisterReadingService
from ..services.event_register.service import RegisterNotFound
from ..services.event_register.store import RegisterError
from ..services.policy_service import PolicyService
from .decision_documents import _scope, active_scope

router = APIRouter(tags=["event-register"])

_PURPOSE = "^(letter|claim_preparation|claim_assessment|statement_of_claim|statement_of_defence|rejoinder)$"


async def drafting_reading_enabled() -> None:
    if not (settings.EVENT_REGISTER_ENABLED and settings.EVENT_REGISTER_DRAFTING):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drafting does not read the event register")


async def get_register_reading_service(db=Depends(get_db)) -> RegisterReadingService:
    return RegisterReadingService(db=db, policy_service=PolicyService(db=db))


@router.get("/event-register/drafting-reading", dependencies=[Depends(drafting_reading_enabled)])
async def drafting_reading(
    purpose: str = Query(..., pattern=_PURPOSE),
    event: Optional[List[str]] = Query(None, max_length=50, description="Event IDs to keep the reading to"),
    claim_id: Optional[str] = Query(None, max_length=120),
    variation_id: Optional[str] = Query(None, max_length=120),
    limit: int = Query(200, ge=1, le=500),
    service: RegisterReadingService = Depends(get_register_reading_service),
    current_user: CurrentUser = Depends(get_current_user),
    selection: ActiveScope = Depends(active_scope),
):
    """Evidence-grade register entries for a draft. A party's position is returned as that party's case."""
    try:
        return await service.read(
            current_user, **_scope(selection), purpose=purpose, event_references=event,
            claim_id=claim_id, variation_id=variation_id, limit=limit,
        )
    except RegisterNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RegisterError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
