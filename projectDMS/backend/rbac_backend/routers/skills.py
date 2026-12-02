"""Skill registry API.

Reading the skills in force is open to drafters in scope. Importing,
publishing, deprecating and pinning change legal output and are restricted:
publish and deprecate are platform-level (system skills only in this release),
pinning is per organisation or project.
"""

from __future__ import annotations

import json
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import ValidationError as PydanticValidationError

from ..core.config import settings
from ..core.database import get_database
from ..services.reviewer_assignments import platform_reviewer_roles
from ..core.security import CurrentUser, get_current_user
from ..models.skill import (
    EffectiveSkill,
    SkillAdminListResponse,
    SkillApproval,
    SkillApprovalListResponse,
    SkillApprovalRequest,
    SkillApprovalRevokeRequest,
    SkillBinding,
    SkillBindingRequest,
    SkillImportOptions,
    SkillManifest,
    SkillPublishRequest,
    SkillReviewQueueItem,
    SkillReviewQueueResponse,
    SkillReviewQueueReview,
    SkillVersion,
)
from ..services.ai_guardrails import AIOutputGuardrailService
from ..services.letter_drafting.bench import bench_rollout
from ..services.policy_service import PolicyService
from ..services.skills.approvals import SkillApprovalService, manifest_policy_hash, required_reviews
from ..services.skills.evaluation import EvalRunRequest, SkillEvalRun, SkillEvalRunService
from ..services.skills.loader import MAX_BUNDLE_BYTES, SkillBundleError, load_skill_zip
from ..services.skills.registry import SkillRegistry
from ..services.upload_streaming import read_upload_within_limit
from ..utils.error_handler import handle_exceptions
from ..utils.rate_limiter import RateLimiter

def require_bench_rollout(current_user: CurrentUser = Depends(get_current_user)) -> None:
    """The registry is dark while LETTER_BENCH_ROLLOUT_MODE is off, like every
    Bench route. System skills reach every organisation, and has_permission
    treats drafting.admin as covering drafting.skill.*, so without this a role
    holding drafting.admin could import, publish or pin skills on deploy.

    In canary mode it is dark for everyone outside the pilot (organisation and,
    when set, user allow-list). Super Admin keeps access: system skills are
    administered from outside any organisation."""
    availability = bench_rollout(
        getattr(current_user, "organization_id", None),
        settings,
        user_id=str(getattr(current_user, "id", "") or ""),
    )
    if availability.enabled:
        return
    is_superadmin = "superadmin" in {str(r).lower() for r in (getattr(current_user, "roles", None) or [])}
    if availability.rollout_mode == "canary" and is_superadmin:
        return
    raise HTTPException(status_code=404, detail="The Letter Bench is not enabled")


router = APIRouter(prefix="/skills", tags=["skills"], dependencies=[Depends(require_bench_rollout)])
skill_admin_limiter = RateLimiter(max_requests=20, window_seconds=60, scope="skill_registry_admin")
# A run calls the model once per matter of the golden set: few an hour.
skill_eval_limiter = RateLimiter(max_requests=6, window_seconds=3600, scope="skill_eval_runs")


async def get_skill_registry() -> SkillRegistry:
    return SkillRegistry(await get_database())


async def get_policy_service() -> PolicyService:
    return PolicyService(await get_database())


async def get_approval_service() -> SkillApprovalService:
    return SkillApprovalService(await get_database())


async def get_eval_run_service() -> SkillEvalRunService:
    return SkillEvalRunService(await get_database())


async def _is_named_reviewer(record: SkillVersion, current_user: CurrentUser, db) -> bool:
    """True when the user holds, at platform scope, a reviewer role this version asks an approval from.

    ``db`` is the database the route's own service was given, so the answer is
    read from the same place as the approvals it guards.
    """
    wanted = {item.reviewer_role for item in required_reviews(record)}
    return bool(wanted & await platform_reviewer_roles(db, current_user))


def _user_id(current_user: CurrentUser) -> str:
    return str(getattr(current_user, "id", "") or "")


async def _require_explicit_skill_admin(policy: PolicyService, current_user: CurrentUser, permission: str) -> None:
    """Skills are system-wide: administering them needs the permission itself.

    PolicyService.has_permission lets drafting.admin satisfy any drafting.*
    check, and tenant-assignable roles hold drafting.admin. That implication is
    not enough to change what every organisation's drafts are built from, so
    the role must hold ``permission`` by name (or ``*``), or be Super Admin.
    """
    if policy.scope_service.is_superadmin(current_user):
        return
    if not await policy.permission_service.user_has_permission(_user_id(current_user), permission, log=False):
        raise HTTPException(status_code=403, detail=f"Administering skills requires the {permission} permission")


@router.get("", response_model=List[EffectiveSkill])
@handle_exceptions
async def list_effective_skills(
    organization_id: Optional[str] = None,
    project_id: Optional[str] = None,
    registry: SkillRegistry = Depends(get_skill_registry),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Skills in force for an organisation and project, with pinned version and supported roles."""
    organization_id = organization_id or getattr(current_user, "organization_id", None)
    await policy.authorize(
        current_user,
        "drafting.skill.read",
        resource_type="skill",
        organization_id=organization_id,
        project_id=project_id,
    )
    return await registry.list_effective(organization_id, project_id)


@router.get("/admin", response_model=SkillAdminListResponse)
@handle_exceptions
async def list_skills_for_admin(
    organization_id: Optional[str] = None,
    registry: SkillRegistry = Depends(get_skill_registry),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Every skill and version, including drafts, plus bindings."""
    await _require_explicit_skill_admin(policy, current_user, "drafting.skill.publish")
    await policy.authorize(current_user, "drafting.skill.publish", resource_type="skill")
    return await registry.admin_list(organization_id)


async def _authorize_reader_or_reviewer(
    record: Optional[SkillVersion], current_user: CurrentUser, policy: PolicyService, db, **scope: Optional[str]
) -> None:
    """Admit a drafter in scope, or a reviewer this version asks an approval from.

    A reviewer holds an identity, not a permission bundle (plan D-06), so a pure
    reviewer has no ``drafting.skill.read``. What admits them is a live platform
    assignment for a role the version names, and only to that version.
    """
    if record is not None and await _is_named_reviewer(record, current_user, db):
        return
    await policy.authorize(
        current_user,
        "drafting.skill.read",
        resource_type="skill",
        resource_id=record.skill_key if record is not None else None,
        **scope,
    )


@router.get("/review-queue", response_model=SkillReviewQueueResponse)
@handle_exceptions
async def skill_review_queue(
    registry: SkillRegistry = Depends(get_skill_registry),
    approvals: SkillApprovalService = Depends(get_approval_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Draft versions that ask a review from a role the caller holds at platform scope.

    Open to any signed-in user; someone who holds no platform reviewer role gets
    an empty queue, which says nothing about what drafts exist.
    """
    my_roles = await platform_reviewer_roles(approvals.db, current_user)
    if not my_roles:
        return SkillReviewQueueResponse()
    me = _user_id(current_user)
    items: List[SkillReviewQueueItem] = []
    for record in await registry.draft_versions():
        required = required_reviews(record)
        if not {item.reviewer_role for item in required} & my_roles:
            continue
        live = await approvals.live_approvals(record.skill_key, record.version)
        current = [item for item in live if item.content_hash == record.content_hash]
        reviews = []
        for requirement in required:
            matching = [
                item for item in current
                if item.kind == requirement.kind and item.reviewer_role == requirement.reviewer_role
            ]
            reviews.append(
                SkillReviewQueueReview(
                    kind=requirement.kind,
                    reviewer_role=requirement.reviewer_role,
                    mine=requirement.reviewer_role in my_roles,
                    given=bool(matching),
                    given_by_me=any(item.reviewer_user_id == me for item in matching),
                )
            )
        items.append(
            SkillReviewQueueItem(
                skill_key=record.skill_key,
                version=record.version,
                name=record.name,
                kind=record.kind,
                content_hash=record.content_hash,
                created_at=record.created_at,
                reviews=reviews,
                waiting_on_me=any(item.mine and not item.given for item in reviews),
            )
        )
    items.sort(key=lambda item: (not item.waiting_on_me, item.skill_key, item.version))
    return SkillReviewQueueResponse(my_roles=sorted(my_roles), items=items)


@router.get("/{skill_key}/versions/{version}", response_model=SkillVersion)
@handle_exceptions
async def get_skill_version(
    skill_key: str,
    version: str,
    organization_id: Optional[str] = None,
    project_id: Optional[str] = None,
    registry: SkillRegistry = Depends(get_skill_registry),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Full text, references, manifest and hash of one version.

    Skill text is the method itself, so this needs an explicit
    `drafting.skill.read` grant. Drafters see only names and versions, through
    `GET /letters/{id}/bench/skills`.
    """
    organization_id = organization_id or getattr(current_user, "organization_id", None)
    record = await registry.get_version(skill_key, version)
    await _authorize_reader_or_reviewer(
        record, current_user, policy, registry.db, organization_id=organization_id, project_id=project_id
    )
    if record is None:
        raise HTTPException(status_code=404, detail="Skill version not found")
    if record.status == "draft" and not await _is_named_reviewer(record, current_user, registry.db):
        # Drafts are unpublished, unreviewed text: not visible through the drafter
        # route. The reviewers a draft names must be able to read what they sign.
        raise HTTPException(status_code=404, detail="Skill version not found")
    return record


@router.post("/import", response_model=SkillVersion, status_code=201)
@handle_exceptions
async def import_skill_bundle(
    file: UploadFile = File(...),
    version: str = Form(...),
    kind: str = Form(...),
    manifest: str = Form(...),
    registry: SkillRegistry = Depends(get_skill_registry),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Upload a zip as a DRAFT version. It is untrusted until published."""
    await _require_explicit_skill_admin(policy, current_user, "drafting.skill.publish")
    await policy.authorize(current_user, "drafting.skill.publish", resource_type="skill")
    await skill_admin_limiter.check_user_limit(_user_id(current_user))
    # Capped while reading: the request is refused with 413 on the byte that
    # crosses the limit, before the bundle is parsed or anything is stored.
    data = await read_upload_within_limit(file, MAX_BUNDLE_BYTES)
    try:
        options = SkillImportOptions(
            version=version, kind=kind, manifest=SkillManifest(**json.loads(manifest))
        )
        loaded = load_skill_zip(data)
    except (SkillBundleError, json.JSONDecodeError, PydanticValidationError) as exc:
        raise HTTPException(status_code=422, detail=f"Bundle rejected: {str(exc)[:500]}") from exc
    guardrails = AIOutputGuardrailService.from_settings(settings)
    findings = guardrails.scan_evidence([loaded.skill_md, *[ref.text for ref in loaded.references]])
    return await registry.create_draft(
        loaded,
        version=options.version,
        kind=options.kind,
        manifest=options.manifest,
        created_by=_user_id(current_user),
        guardrail_findings=[finding.model_dump(mode="json") for finding in findings],
    )


@router.post("/{skill_key}/versions/{version}/publish", response_model=SkillVersion)
@handle_exceptions
async def publish_skill_version(
    skill_key: str,
    version: str,
    payload: SkillPublishRequest,
    registry: SkillRegistry = Depends(get_skill_registry),
    runs: SkillEvalRunService = Depends(get_eval_run_service),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Publish a draft on a passing server-side evaluation run. Published versions are immutable."""
    await _require_explicit_skill_admin(policy, current_user, "drafting.skill.publish")
    await policy.authorize(
        current_user, "drafting.skill.publish", resource_type="skill", resource_id=skill_key
    )
    await skill_admin_limiter.check_user_limit(_user_id(current_user))
    record = await registry.get_version(skill_key, version)
    if record is None:
        raise HTTPException(status_code=404, detail="Skill version not found")
    run, report = await runs.report_for(record, payload.eval_run_id)
    return await registry.publish(skill_key, version, report, _user_id(current_user), eval_run_id=run.id)


@router.post("/{skill_key}/versions/{version}/eval-runs", response_model=SkillEvalRun, status_code=201)
@handle_exceptions
async def run_skill_evaluation(
    skill_key: str,
    version: str,
    payload: EvalRunRequest,
    registry: SkillRegistry = Depends(get_skill_registry),
    runs: SkillEvalRunService = Depends(get_eval_run_service),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Run the version's golden set on the server (4B-41, D-21).

    The run records the session user as its evaluator, the suite, pack, policy and
    model it ran against, and the configured threshold; none can be supplied.
    """
    # A run spends model budget on a system skill: drafting.admin alone must not start one.
    await _require_explicit_skill_admin(policy, current_user, "drafting.skill.publish")
    await policy.authorize(
        current_user, "drafting.skill.publish", resource_type="skill", resource_id=skill_key
    )
    await skill_eval_limiter.check_user_limit(_user_id(current_user))
    record = await registry.get_version(skill_key, version)
    if record is None:
        raise HTTPException(status_code=404, detail="Skill version not found")
    return await runs.run(record, payload, _user_id(current_user))


@router.get("/{skill_key}/versions/{version}/eval-runs", response_model=List[SkillEvalRun])
@handle_exceptions
async def list_skill_evaluations(
    skill_key: str,
    version: str,
    registry: SkillRegistry = Depends(get_skill_registry),
    runs: SkillEvalRunService = Depends(get_eval_run_service),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Every run of this version, newest first, with its per-matter results. Runs are kept."""
    record = await registry.get_version(skill_key, version)
    await _authorize_reader_or_reviewer(record, current_user, policy, runs.db)
    if record is None:
        raise HTTPException(status_code=404, detail="Skill version not found")
    return await runs.list(skill_key, version)


@router.get(
    "/{skill_key}/versions/{version}/approvals", response_model=SkillApprovalListResponse
)
@handle_exceptions
async def list_skill_approvals(
    skill_key: str,
    version: str,
    registry: SkillRegistry = Depends(get_skill_registry),
    approvals: SkillApprovalService = Depends(get_approval_service),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Reviews a version calls for, and every approval recorded against it."""
    record = await registry.get_version(skill_key, version)
    await _authorize_reader_or_reviewer(record, current_user, policy, approvals.db)
    if record is None:
        raise HTTPException(status_code=404, detail="Skill version not found")
    return SkillApprovalListResponse(
        skill_key=record.skill_key,
        version=record.version,
        content_hash=record.content_hash,
        policy_hash=manifest_policy_hash(record.manifest),
        required=required_reviews(record),
        approvals=await approvals.list(skill_key, version),
    )


@router.post(
    "/{skill_key}/versions/{version}/approvals", response_model=SkillApproval, status_code=201
)
@handle_exceptions
async def record_skill_approval(
    skill_key: str,
    version: str,
    payload: SkillApprovalRequest,
    registry: SkillRegistry = Depends(get_skill_registry),
    approvals: SkillApprovalService = Depends(get_approval_service),
    runs: SkillEvalRunService = Depends(get_eval_run_service),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Record a technical or legal approval of a draft, bound to its text and evaluation.

    The permission lets a user reach the route; the approval itself belongs to
    the named reviewer role, which no platform role substitutes for.
    """
    record = await registry.get_version(skill_key, version)
    await _authorize_reader_or_reviewer(record, current_user, policy, approvals.db)
    await skill_admin_limiter.check_user_limit(_user_id(current_user))
    if record is None:
        raise HTTPException(status_code=404, detail="Skill version not found")
    run, report = await runs.report_for(record, payload.eval_run_id)
    return await approvals.record(record, payload, current_user, report, eval_run_id=run.id)


@router.post("/approvals/{approval_id}/revoke", response_model=SkillApproval)
@handle_exceptions
async def revoke_skill_approval(
    approval_id: str,
    payload: SkillApprovalRevokeRequest,
    registry: SkillRegistry = Depends(get_skill_registry),
    approvals: SkillApprovalService = Depends(get_approval_service),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Withdraw an approval. A published version that relied on it is deprecated.

    The deprecation is made in the same transaction as the revocation
    (SkillApprovalService.revoke), so neither can happen without the other.
    """
    # A reviewer may withdraw their own approval, or a peer's in the same role
    # (decided by the service), without holding any drafting permission.
    if not await platform_reviewer_roles(approvals.db, current_user):
        await policy.authorize(current_user, "drafting.skill.read", resource_type="skill")
    await skill_admin_limiter.check_user_limit(_user_id(current_user))
    revoked = await approvals.revoke(approval_id, payload.reason, current_user)
    await registry.refresh_published_pointer(revoked.skill_key, revoked.version)
    return revoked


@router.post("/{skill_key}/versions/{version}/deprecate", response_model=SkillVersion)
@handle_exceptions
async def deprecate_skill_version(
    skill_key: str,
    version: str,
    registry: SkillRegistry = Depends(get_skill_registry),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Stop new use of a version. Runs that used it stay readable."""
    await _require_explicit_skill_admin(policy, current_user, "drafting.skill.publish")
    await policy.authorize(
        current_user, "drafting.skill.publish", resource_type="skill", resource_id=skill_key
    )
    await skill_admin_limiter.check_user_limit(_user_id(current_user))
    return await registry.deprecate(skill_key, version, _user_id(current_user))


@router.put("/bindings", response_model=SkillBinding)
@handle_exceptions
async def set_skill_binding(
    payload: SkillBindingRequest,
    registry: SkillRegistry = Depends(get_skill_registry),
    policy: PolicyService = Depends(get_policy_service),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Pin a version, or turn a skill off, for an organisation or project."""
    await _require_explicit_skill_admin(policy, current_user, "drafting.skill.bind")
    await policy.authorize(
        current_user,
        "drafting.skill.bind",
        resource_type="skill_binding",
        resource_id=payload.skill_key,
        organization_id=payload.organization_id,
        project_id=payload.project_id,
    )
    await skill_admin_limiter.check_user_limit(_user_id(current_user))
    return await registry.set_binding(payload, _user_id(current_user))
