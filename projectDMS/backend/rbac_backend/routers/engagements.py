"""Represented party of a project, and the conflict-of-interest review of staff allocations.

Two things kept apart on purpose:

* ``/engagements/*`` is a client's own record: which contractual party its work
  on a project is done for. Anyone who may view the project's documents may read
  it; an Organisation Admin of that organisation, or a Super Admin, sets it.
  Reading or setting it never widens what an account can reach.
* ``/conflict-of-interest/*`` is ContraClaim's internal review. It names clients
  to each other, so every route is for the reviewer (a Super Admin) alone and
  each change needs step-up verification.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..core.permissions import Permissions
from ..core.security import CurrentUser, get_current_user
from ..models.engagement import (
    ConflictDecisionRequest,
    ProjectLinkRequest,
    RemoveProjectLinkRequest,
    RepresentedPartyRequest,
)
from ..services.conflict_of_interest_service import ConflictOfInterestService, is_conflict_reviewer
from ..services.engagement_service import EngagementService, may_set_by_role
from ..services.policy_service import PolicyService
from ..services.step_up_service import require_step_up

router = APIRouter(tags=["engagements"])

STEP_UP_ACTION = "conflict_of_interest.review"
#: Not held by any role: the policy service treats an unlisted permission as
#: platform administration, which only a Super Admin passes.
REVIEW_PERMISSION = "platform.conflict_of_interest.review"


def get_policy_service() -> PolicyService:
    return PolicyService()


async def _authorize_read(policy: PolicyService, current_user: CurrentUser, organization_id: str, project_id: str) -> None:
    await policy.authorize(
        current_user,
        Permissions.DOCUMENT_VIEW,
        resource_type="project_engagement",
        organization_id=organization_id,
        project_id=project_id,
    )


async def _require_reviewer(current_user: CurrentUser, policy: PolicyService) -> None:
    """Admit the reviewer and nobody else.

    The role is checked first so the refusal says who does the review. The
    policy service is then asked for a platform permission no role holds: it
    admits a Super Admin by name, refuses everyone else, and writes the audit
    event either way.
    """
    if not is_conflict_reviewer(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Conflict-of-interest review is carried out by a Super Admin",
        )
    await policy.authorize(current_user, REVIEW_PERMISSION, resource_type="conflict_review")


# --------------------------------------------------------------------------- #
# Represented party
# --------------------------------------------------------------------------- #
@router.get("/engagements/represented-party", response_model=Dict[str, Any])
async def read_represented_party(
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _authorize_read(policy, current_user, organization_id, project_id)
    return await EngagementService().get(organization_id, project_id)


@router.get("/engagements/context", response_model=Dict[str, Any])
async def read_engagement_context(
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    """Whose position this account's analysis and drafting on the project is prepared for."""
    await _authorize_read(policy, current_user, organization_id, project_id)
    return await EngagementService().context(current_user, organization_id, project_id)


@router.get("/engagements/represented-party/history", response_model=List[Dict[str, Any]])
async def read_represented_party_history(
    organization_id: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(..., min_length=1, max_length=120),
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _authorize_read(policy, current_user, organization_id, project_id)
    return await EngagementService().history(organization_id, project_id)


@router.put("/engagements/represented-party", response_model=Dict[str, Any])
async def set_represented_party(
    payload: RepresentedPartyRequest,
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    # The role decides who may state it; the policy service decides where. An
    # Organisation Admin is held to their own organisation's projects by the
    # same check that governs editing the project itself.
    if not may_set_by_role(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The represented party of a project is set by an Organisation Admin or a Super Admin",
        )
    await policy.authorize(
        current_user,
        Permissions.PROJECT_MANAGE,
        resource_type="project_engagement",
        organization_id=payload.organization_id,
        project_id=payload.project_id,
    )
    return await EngagementService().set(payload, current_user)


# --------------------------------------------------------------------------- #
# Conflict-of-interest review (Super Admin)
# --------------------------------------------------------------------------- #
@router.get("/conflict-of-interest/reviews", response_model=List[Dict[str, Any]])
async def list_conflict_reviews(
    state: Optional[str] = Query(None, pattern="^(open|approved|rejected|withdrawn)$"),
    allocation_id: Optional[str] = Query(None, max_length=120),
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _require_reviewer(current_user, policy)
    return await ConflictOfInterestService().list_reviews(state=state, allocation_id=allocation_id)


@router.get("/conflict-of-interest/reviews/{review_id}", response_model=Dict[str, Any])
async def read_conflict_review(
    review_id: str,
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _require_reviewer(current_user, policy)
    return await ConflictOfInterestService().get_review(review_id)


@router.post("/conflict-of-interest/reviews/{review_id}/decision", response_model=Dict[str, Any])
async def decide_conflict_review(
    review_id: str,
    payload: ConflictDecisionRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _require_reviewer(current_user, policy)
    await require_step_up(request, current_user, action=STEP_UP_ACTION)
    return await ConflictOfInterestService().decide(review_id, payload, current_user)


@router.post("/conflict-of-interest/reassess", response_model=Dict[str, Any])
async def reassess_conflicts(
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    """Look again at every standing allocation, for facts changed outside these routes
    (a contract code typed later, a project added under an organisation-wide allocation)."""
    await _require_reviewer(current_user, policy)
    await require_step_up(request, current_user, action=STEP_UP_ACTION)
    raised = await ConflictOfInterestService().reassess(actor_id=current_user.id, trigger="requested_by_reviewer")
    return {"allocations_raised_for_review": raised}


@router.get("/conflict-of-interest/project-links", response_model=List[Dict[str, Any]])
async def list_project_links(
    include_removed: bool = Query(False),
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _require_reviewer(current_user, policy)
    return await ConflictOfInterestService().list_links(include_removed=include_removed)


@router.post("/conflict-of-interest/project-links", response_model=Dict[str, Any])
async def create_project_link(
    payload: ProjectLinkRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _require_reviewer(current_user, policy)
    await require_step_up(request, current_user, action=STEP_UP_ACTION)
    return await ConflictOfInterestService().create_link(payload, current_user)


@router.post("/conflict-of-interest/project-links/{link_id}/remove", response_model=Dict[str, Any])
async def remove_project_link(
    link_id: str,
    payload: RemoveProjectLinkRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    policy: PolicyService = Depends(get_policy_service),
):
    await _require_reviewer(current_user, policy)
    await require_step_up(request, current_user, action=STEP_UP_ACTION)
    return await ConflictOfInterestService().remove_link(link_id, payload.reason, current_user)
