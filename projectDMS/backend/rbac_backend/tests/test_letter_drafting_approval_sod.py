"""Revision-bound approval and separation of duties, at the service level.

The real-Mongo suite (integration/test_letter_bench_approval_sod_mongo.py)
proves atomicity against a replica set; this module pins the rules: an
approval names the revision it approved, a later material change voids it, the
drafter, reviewer and final approver are three different people with no
permission-based exemption, and every approval path (stage API, legacy
``/approve``, the wizard workflow, ``accept_draft``) applies the same rules.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException

from rbac_backend.models.letter_drafting import (
    ApprovalStep,
    ApproveStageRequest,
    DraftArtifact,
    DraftRun,
    GroundingStatement,
    ValidationReport,
)
from rbac_backend.services.letter_drafting.approval_binding import (
    bound_step,
    chain_problems,
    draft_hash,
    revision_fingerprint,
    separation_problem,
    stale_approvals,
)
from rbac_backend.services.letter_drafting.repository import revision_guard
from rbac_backend.services.letter_drafting.service import DraftRunService
from rbac_backend.tests.test_letter_drafting_phase4 import FakePolicy, FakeRepo


def _run(**overrides: Any) -> DraftRun:
    base: Dict[str, Any] = dict(
        run_id="run-1",
        letter_id="letter-1",
        mode="draft",
        status="completed",
        role="contractor",
        plan="1. Drafting posture: firm.",
        draft_artifact=DraftArtifact(draft_letter="Dear Sir, we do not accept the claim."),
        validation_report=ValidationReport(blocking=False, findings=[]),
        created_by="drafter-1",
    )
    base.update(overrides)
    return DraftRun(**base)


def _service(run: DraftRun, admins: Optional[set] = None) -> DraftRunService:
    service = DraftRunService.__new__(DraftRunService)
    service.repository = FakeRepo(run)
    service.policy_service = FakePolicy(admins)

    async def _load_and_authorize(letter_id, current_user, action, drafting_permission=None, **kw):
        return SimpleNamespace(id=letter_id, graph_run_id="run-1", governed_draft_hash=None)

    async def _emit_notification(*args, **kwargs):
        return None

    service._load_and_authorize = _load_and_authorize
    service._emit_notification = _emit_notification
    return service


async def _approve(service: DraftRunService, stage: str, user_id: str, **extra: Any) -> DraftRun:
    return await service.approve_stage(
        "letter-1", "run-1", ApproveStageRequest(stage=stage, **extra), SimpleNamespace(id=user_id)
    )


# --------------------------------------------------------------------------- #
# Revision binding
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "change",
    [
        {"plan": "1. Drafting posture: conciliatory."},
        {"draft_artifact": DraftArtifact(draft_letter="Dear Sir, we accept the claim.")},
        {"board_version": 7},
        {"grounding": [GroundingStatement(text="It was late.", classification="verified_fact", status="supported")]},
        {"run_id": "run-2"},
    ],
    ids=["plan", "text", "board", "grounding", "run"],
)
def test_every_material_change_moves_the_fingerprint(change: Dict[str, Any]) -> None:
    run = _run(board_version=3)
    assert revision_fingerprint(run) != revision_fingerprint(run.model_copy(update=change))


def test_non_material_fields_do_not_move_the_fingerprint() -> None:
    run = _run()
    changed = run.model_copy(update={"approval_status": "under_review", "warnings": ["x"], "state_version": 9})
    assert revision_fingerprint(run) == revision_fingerprint(changed)


def test_a_step_names_its_revision_and_goes_stale_when_the_draft_changes() -> None:
    from datetime import datetime, timezone

    run = _run(board_version=3)
    step = bound_step(run, "drafter", "drafter-1", datetime.now(timezone.utc), None)
    assert (step.run_id, step.board_version, step.draft_hash) == ("run-1", 3, draft_hash(run))
    approved = run.model_copy(update={"approvals": [step]})
    assert stale_approvals(approved) == []
    edited = approved.model_copy(update={"plan": "1. Drafting posture: soft."})
    assert stale_approvals(edited)


def test_an_unbound_legacy_step_approves_nothing() -> None:
    run = _run(approvals=[ApprovalStep(stage="drafter", approved_by="drafter-1")])
    assert stale_approvals(run)


@pytest.mark.asyncio
async def test_a_later_stage_refuses_a_voided_earlier_approval() -> None:
    service = _service(_run())
    await _approve(service, "drafter", "drafter-1")
    service.repository.run = service.repository.run.model_copy(update={"plan": "1. Drafting posture: soft."})
    with pytest.raises(HTTPException) as exc:
        await _approve(service, "reviewer", "reviewer-1")
    assert exc.value.status_code == 409
    assert [s.stage for s in service.repository.run.approvals] == ["drafter"]


@pytest.mark.asyncio
async def test_an_approver_naming_another_revision_is_refused() -> None:
    service = _service(_run(board_version=None))
    with pytest.raises(HTTPException) as exc:
        await _approve(service, "drafter", "drafter-1", expected_draft_hash="0" * 64)
    assert exc.value.status_code == 409
    run = await _approve(service, "drafter", "drafter-1", expected_draft_hash=draft_hash(_run()))
    assert [s.stage for s in run.approvals] == ["drafter"]


@pytest.mark.asyncio
async def test_a_run_changed_between_check_and_commit_is_not_approved() -> None:
    service = _service(_run())
    repo = service.repository
    original_commit = repo.commit_approval

    async def racing_commit(letter_id, expected, *args, **kwargs):
        # Another writer lands between the checks and the commit.
        repo.run = repo.run.model_copy(update={"plan": "1. Drafting posture: soft."})
        return await original_commit(letter_id, expected, *args, **kwargs)

    repo.commit_approval = racing_commit
    with pytest.raises(HTTPException) as exc:
        await _approve(service, "drafter", "drafter-1")
    assert exc.value.status_code == 409
    assert repo.run.approvals == []


def test_the_commit_filter_pins_the_checked_revision() -> None:
    run = _run(state_version=4, board_version=2, assigned_reviewer_id="r-1",
               approvals=[ApprovalStep(stage="drafter", approved_by="drafter-1")])
    guard = revision_guard(run, ["completed"])
    assert guard["state_version"] == 4
    assert guard["approvals"] == {"$size": 1}
    assert guard["status"] == {"$in": ["completed"]}
    assert guard["draft_artifact.draft_letter"] == run.draft_artifact.draft_letter
    assert guard["plan"] == run.plan
    assert guard["board_version"] == 2
    assert guard["assigned_reviewer_id"] == "r-1"


# --------------------------------------------------------------------------- #
# Separation of duties: three people, no exemption
# --------------------------------------------------------------------------- #
def test_separation_rules() -> None:
    run = _run(approvals=[ApprovalStep(stage="drafter", approved_by="drafter-1"),
                          ApprovalStep(stage="reviewer", approved_by="reviewer-1")])
    assert separation_problem(_run(), "drafter", "someone-else")
    assert separation_problem(_run(), "drafter", "drafter-1") is None
    assert separation_problem(_run(), "reviewer", "drafter-1")
    assert separation_problem(run, "final", "drafter-1")
    assert separation_problem(run, "final", "reviewer-1")
    assert separation_problem(run, "final", "manager-1") is None
    assert separation_problem(run, "final", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["reviewer", "final"])
async def test_drafting_admin_cannot_approve_its_own_draft(stage: str) -> None:
    service = _service(_run(), admins={"drafter-1"})
    await _approve(service, "drafter", "drafter-1")
    if stage == "final":
        await _approve(service, "reviewer", "reviewer-1")
    with pytest.raises(HTTPException) as exc:
        await _approve(service, stage, "drafter-1")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_drafting_admin_cannot_sign_off_someone_elses_draft_as_drafter() -> None:
    service = _service(_run(), admins={"admin-1"})
    with pytest.raises(HTTPException) as exc:
        await _approve(service, "drafter", "admin-1")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_drafting_admin_cannot_override_the_assigned_reviewer() -> None:
    service = _service(_run(assigned_reviewer_id="assigned-1"), admins={"admin-1"})
    await _approve(service, "drafter", "drafter-1")
    with pytest.raises(HTTPException) as exc:
        await _approve(service, "reviewer", "admin-1")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_the_creator_of_a_revision_is_its_drafter() -> None:
    # A revision (revise_run / section edit) belongs to whoever made it: the
    # reviewer who rewrote it cannot then review or finally approve it.
    service = _service(_run(created_by="reviewer-1", revision_of_run_id="run-0"))
    await _approve(service, "drafter", "reviewer-1")
    with pytest.raises(HTTPException) as exc:
        await _approve(service, "reviewer", "reviewer-1")
    assert exc.value.status_code == 403


# --------------------------------------------------------------------------- #
# Alternate approval paths
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_the_wizard_workflow_applies_the_same_separation() -> None:
    service = _service(_run(), admins={"drafter-1"})
    text = _run().draft_artifact.draft_letter
    await service.approve_legacy_workflow_stage("letter-1", "drafter", text, SimpleNamespace(id="drafter-1"),
                                                run_id="run-1")
    with pytest.raises(HTTPException) as exc:
        await service.approve_legacy_workflow_stage("letter-1", "reviewer", text,
                                                    SimpleNamespace(id="drafter-1"), run_id="run-1")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_the_legacy_approve_endpoint_applies_the_same_separation() -> None:
    service = _service(_run(), admins={"drafter-1"})
    await service.approve_run("letter-1", "run-1", SimpleNamespace(id="drafter-1"))
    with pytest.raises(HTTPException) as exc:
        await service.approve_run("letter-1", "run-1", SimpleNamespace(id="drafter-1"))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_accept_draft_has_no_drafting_admin_self_approval() -> None:
    service = _service(_run(), admins={"drafter-1"})
    with pytest.raises(HTTPException) as exc:
        await service.accept_draft("letter-1", "run-1", SimpleNamespace(id="drafter-1"))
    assert exc.value.status_code == 403
    assert service.repository.accepted == []


# --------------------------------------------------------------------------- #
# Export and issue need the whole, independent, current chain
# --------------------------------------------------------------------------- #
def _chain(run: DraftRun, actors: List[str]) -> DraftRun:
    from datetime import datetime, timezone

    steps = [bound_step(run, stage, actor, datetime.now(timezone.utc), None)
             for stage, actor in zip(("drafter", "reviewer", "final"), actors)]
    return run.model_copy(update={"approvals": steps, "status": "approved"})


def test_a_complete_independent_current_chain_passes() -> None:
    assert chain_problems(_chain(_run(), ["drafter-1", "reviewer-1", "manager-1"])) == []


@pytest.mark.parametrize(
    "actors",
    [["drafter-1", "reviewer-1", "reviewer-1"], ["drafter-1", "drafter-1", "manager-1"],
     ["someone", "reviewer-1", "manager-1"], ["drafter-1", "reviewer-1"]],
    ids=["final-is-reviewer", "reviewer-is-drafter", "drafter-not-creator", "incomplete"],
)
def test_a_broken_chain_cannot_be_exported(actors: List[str]) -> None:
    assert chain_problems(_chain(_run(), actors))


def test_an_edit_after_final_approval_blocks_export() -> None:
    approved = _chain(_run(), ["drafter-1", "reviewer-1", "manager-1"])
    assert chain_problems(approved.model_copy(update={"plan": "1. Drafting posture: soft."}))


def test_a_legacy_unbound_chain_cannot_be_exported() -> None:
    run = _run(status="approved", approvals=[
        ApprovalStep(stage="drafter", approved_by="drafter-1"),
        ApprovalStep(stage="reviewer", approved_by="reviewer-1"),
        ApprovalStep(stage="final", approved_by="manager-1"),
    ])
    assert chain_problems(run)
