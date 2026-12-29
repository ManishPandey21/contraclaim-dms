"""Answers given to the probing questions are offered again on the next run.

The earlier drafting screen starts a new run on every generate. Each new run
stopped with the same questions and empty boxes, so the drafter's saved answers
looked lost.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

from rbac_backend.models.letter_drafting import DraftRunCreateRequest, UserDirectionAnswer, UserDirectionRequest
from rbac_backend.tests.test_letter_bench_service import DOC_ID, ORG, PROJECT, StubLLM, _bench, _user

pytestmark = pytest.mark.asyncio


@pytest.fixture
def drafting(monkeypatch):
    bench, db, _ = _bench(monkeypatch, StubLLM(down=True))
    service = bench.drafts
    letter = SimpleNamespace(
        id="letter1", organization_id=ORG, project_id=PROJECT, title="Reply", subject="Re: Notice of delay",
        recipient="ABC Infra Ltd", content="", status="Draft", strategy_role="engineer", strategy_plan=None,
        reference_document_id=DOC_ID, context_document_ids=[DOC_ID],
    )

    async def load(*_: Any, **__: Any) -> Any:
        return letter

    monkeypatch.setattr(service, "_load_and_authorize", load)

    async def generate(points: str = "Reply to the notice.") -> Any:
        return await service.create_run(
            "letter1",
            DraftRunCreateRequest(
                mode="draft", draft_type="reply", role="engineer", subject=letter.subject,
                recipient=letter.recipient, points=points, incoming_document_id=DOC_ID,
            ),
            _user(),
        )

    async def answer(run: Any, text: str) -> Any:
        answers: List[UserDirectionAnswer] = [
            UserDirectionAnswer(question_id=q.question_id, answer=f"{text} {q.question_id}")
            for q in run.probing_questions
        ]
        return await service.provide_user_direction(
            "letter1", run.run_id, UserDirectionRequest(answers=answers, directions=f"{text} overall"), _user()
        )

    return SimpleNamespace(service=service, db=db, generate=generate, answer=answer)


def _by_id(answers: List[UserDirectionAnswer]) -> dict:
    return {item.question_id: item.answer for item in answers}


async def test_the_next_run_offers_the_saved_answers_and_still_waits(drafting) -> None:
    first = await drafting.generate()
    assert first.status == "awaiting_user_direction" and first.earlier_directions == []
    await drafting.answer(first, "First")

    second = await drafting.generate()
    asked = {question.question_id for question in second.probing_questions}
    assert second.status == "awaiting_user_direction"  # the drafter confirms; nothing is assumed
    assert second.user_directions == []
    assert _by_id(second.earlier_directions) == {**{q: f"First {q}" for q in asked}, "free_text": "First overall"}


async def test_answers_survive_a_run_that_was_left_unanswered(drafting) -> None:
    await drafting.answer(await drafting.generate(), "First")
    await drafting.generate()
    third = await drafting.generate()
    assert _by_id(third.earlier_directions)["free_text"] == "First overall"
    assert len(third.earlier_directions) == len(third.probing_questions) + 1


async def test_a_changed_answer_replaces_the_old_one_in_the_drafting_inputs(drafting) -> None:
    await drafting.answer(await drafting.generate(), "First")
    resumed = await drafting.answer(await drafting.generate(), "Second")
    assert "Second overall" in resumed.inputs["points"]
    assert "First" not in resumed.inputs["points"]
    assert _by_id((await drafting.generate()).earlier_directions)["free_text"] == "Second overall"


async def test_an_answer_is_not_offered_for_a_question_that_now_reads_differently(drafting) -> None:
    first = await drafting.generate()
    await drafting.answer(first, "First")
    changed = first.probing_questions[0].question_id
    for doc in drafting.db.letter_draft_runs.docs:
        for question in doc["probing_questions"]:
            if question["question_id"] == changed:
                question["question"] = "Another question"
    offered = _by_id((await drafting.generate()).earlier_directions)
    assert changed not in offered and offered["free_text"] == "First overall"


async def test_a_failed_lookup_leaves_the_boxes_empty(drafting, monkeypatch) -> None:
    async def broken(_: str) -> None:
        raise RuntimeError("read failed")

    monkeypatch.setattr(drafting.service.repository, "latest_answered", broken)
    run = await drafting.generate()
    assert run.status == "awaiting_user_direction" and run.earlier_directions == []
