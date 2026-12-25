"""The last signature on a letter asks the approver for their password first.

Three routes can record it. Each is tried without proof, with proof for
another action, and with the right proof; the earlier stages are tried too,
because they must go on working without any.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from rbac_backend.models.letter_drafting import ApproveStageRequest
from rbac_backend.routers import letter_drafting, letters
from rbac_backend.services.step_up_service import LETTER_FINAL_APPROVAL_ACTION, StepUpService

USER = SimpleNamespace(id="approver-1", email="approver@example.com", credential_version=3)


def _request(action: str | None = LETTER_FINAL_APPROVAL_ACTION, *, user=USER):
    headers = {}
    if action is not None:
        headers["x-step-up-token"] = StepUpService().create_token(
            user_id=user.id, action=action, credential_version=user.credential_version
        )
    return SimpleNamespace(headers=headers, state=SimpleNamespace(auth_session_id=None))


def _refused(call) -> None:
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 403
    assert "Step-up" in str(exc.value.detail)


# --- the staged chain ------------------------------------------------------
class _Runs:
    def __init__(self, approvals=()):
        self.recorded: list = []
        self.approvals = list(approvals)
        self.repository = SimpleNamespace(get=self._get)

    async def _get(self, letter_id, run_id):
        return SimpleNamespace(approvals=self.approvals)

    @staticmethod
    def next_approval_stage(approvals):
        done = [step.stage for step in approvals]
        return next((stage for stage in ("drafter", "reviewer", "final") if stage not in done), None)

    async def approve_stage(self, letter_id, run_id, payload, current_user, *, confirm_final=None):
        # As the real service does: the proof is asked for at the final stage only.
        if payload.stage == "final" and confirm_final is not None:
            await confirm_final()
        self.recorded.append(payload.stage)
        return {"stage": payload.stage}

    async def approve_run(self, letter_id, run_id, current_user, *, confirm_final=None):
        stage = self.next_approval_stage(self.approvals)
        return await self.approve_stage(
            letter_id, run_id, ApproveStageRequest(stage=stage), current_user, confirm_final=confirm_final
        )


def _stage(stage: str, request, runs: _Runs):
    return letter_drafting.approve_draft_stage(
        "letter-1", "run-1", ApproveStageRequest(stage=stage), request=request, service=runs, current_user=USER
    )


@pytest.mark.parametrize("request_", [_request(None), _request("users.delete")], ids=["no proof", "proof for another action"])
def test_the_final_stage_is_refused_without_proof_for_it_and_records_nothing(request_) -> None:
    runs = _Runs()
    _refused(_stage("final", request_, runs))
    assert runs.recorded == []


def test_the_final_stage_is_refused_on_another_persons_proof() -> None:
    runs = _Runs()
    other = SimpleNamespace(id="someone-else", credential_version=3)
    _refused(_stage("final", _request(user=other), runs))
    assert runs.recorded == []


def test_the_final_stage_is_recorded_with_proof() -> None:
    runs = _Runs()
    asyncio.run(_stage("final", _request(), runs))
    assert runs.recorded == ["final"]


@pytest.mark.parametrize("stage", ["drafter", "reviewer"])
def test_the_earlier_stages_ask_for_nothing(stage) -> None:
    runs = _Runs()
    asyncio.run(_stage(stage, _request(None), runs))
    assert runs.recorded == [stage]


def _advance(request, runs: _Runs):
    return letter_drafting.approve_draft_run("letter-1", "run-1", request=request, service=runs, current_user=USER)


def test_the_single_approve_route_asks_only_when_the_step_it_would_take_is_the_last() -> None:
    drafter_done = [SimpleNamespace(stage="drafter")]
    earlier = _Runs(drafter_done)
    asyncio.run(_advance(_request(None), earlier))
    assert earlier.recorded == ["reviewer"]

    last = _Runs(drafter_done + [SimpleNamespace(stage="reviewer")])
    _refused(_advance(_request(None), last))
    assert last.recorded == []
    asyncio.run(_advance(_request(), last))
    assert last.recorded == ["final"]


# --- the letter workflow ---------------------------------------------------
class _Workflow:
    """`complete_letter` with everything around the proof replaced by a recorder."""

    def __init__(self, monkeypatch, *, allowed: bool = True, at_stage: bool = True):
        self.events: list = []
        workflow = self

        class _Signatures:
            def __init__(self, db):
                pass

            async def approve_legacy_workflow_stage(self, letter_id, stage, *args, **kwargs):
                workflow.events.append(f"signed:{stage}")

        async def _access(*args, **kwargs):
            if not allowed:
                raise HTTPException(status_code=403, detail="Not allowed to approve this letter")

        async def _status(letter_id, status, *args, **kwargs):
            workflow.events.append(f"status:{status}")
            return {"status": status}

        async def _letter(letter_id):
            return SimpleNamespace(id=letter_id, content="text")

        def _transition(letter, target):
            if not at_stage:
                raise HTTPException(status_code=409, detail="Letter is not awaiting final approval")

        async def _target(letter):
            return None

        monkeypatch.setattr(letters, "DraftRunService", _Signatures)
        monkeypatch.setattr(letters, "_enforce_letter_separation_of_duties", lambda letter, user: None)
        monkeypatch.setattr(letters, "_enforce_letter_transition", _transition)
        self.controller = SimpleNamespace(
            letter_service=SimpleNamespace(get_letter=_letter, change_status=_status, db=None),
            auth_service=SimpleNamespace(check_letter_access=_access),
        )
        self.selection = SimpleNamespace(require_target=_target)

    def complete(self, request):
        return letters.complete_letter(
            "letter-1",
            payload=None,
            controller=self.controller,
            current_user=USER,
            selection=self.selection,
            request=request,
        )


@pytest.mark.parametrize("request_", [_request(None), _request("users.delete")], ids=["no proof", "proof for another action"])
def test_completing_a_letter_is_refused_without_proof_and_signs_nothing(monkeypatch, request_) -> None:
    workflow = _Workflow(monkeypatch)
    _refused(workflow.complete(request_))
    assert workflow.events == []


def test_completing_a_letter_with_proof_signs_and_completes_it(monkeypatch) -> None:
    workflow = _Workflow(monkeypatch)
    asyncio.run(workflow.complete(_request()))
    assert workflow.events == ["signed:final", "status:Completed"]


def test_someone_who_may_not_approve_is_told_so_and_never_asked_for_a_password(monkeypatch) -> None:
    workflow = _Workflow(monkeypatch, allowed=False)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(workflow.complete(_request(None)))
    assert "Not allowed" in str(exc.value.detail)


def test_a_letter_at_the_wrong_stage_is_refused_for_that_reason_first(monkeypatch) -> None:
    workflow = _Workflow(monkeypatch, at_stage=False)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(workflow.complete(_request(None)))
    assert exc.value.status_code == 409
