"""Letter Bench Phase 2, M4: the semantic verifier can only downgrade.

* ``combine`` never raises a status, for every status, verdict and flag
  combination (exhaustive, not sampled).
* ``insufficient``, no answer, a degraded call or an exception gives at most
  ``partially_supported`` with ``review_required`` - never ``supported``.
* A wrong party, date or amount, cause, chronology or entitlement is a named
  flag and a review.
* Only statements that claim support are judged; a human confirmation is
  never touched; the verifier sees only the passages it was given.
* On the Bench: the run's own grounding is untouched, the board's grounding
  carries the verifier's result, and a statement the verifier found
  contradicted blocks approval like a deterministic one.
"""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from rbac_backend.models.letter_bench import GroundingJudgement
from rbac_backend.models.letter_drafting import DraftRun, GroundingStatement, SourceEvidence
from rbac_backend.services.letter_drafting.bench import bench_approval_blockers
from rbac_backend.services.letter_drafting.semantic_verifier import combine, verify_paragraph
from rbac_backend.tests import test_letter_bench_service as harness

STATUSES = ["supported", "partially_supported", "contradicted", "unsupported", "user_confirmed", "not_applicable"]
RANK = {"contradicted": 0, "unsupported": 1, "partially_supported": 2, "supported": 3}
VERDICTS = ["supports", "partially", "contradicts", "insufficient"]
FLAGS = ["party_correct", "dates_amounts_match", "causation_supported", "chronology_consistent", "entitlement_supported"]


def _statement(text: str = "Handover was on 4 March 2026.", status: str = "supported") -> GroundingStatement:
    return GroundingStatement(text=text, classification="verified_fact", status=status, material=True, source_id="s1")


def test_the_verifier_never_raises_a_status() -> None:
    for status in STATUSES:
        for verdict in [None, *VERDICTS]:
            for values in itertools.product([None, True, False], repeat=len(FLAGS)):
                judgement = (
                    None
                    if verdict is None
                    else GroundingJudgement(statement=1, verdict=verdict, **dict(zip(FLAGS, values)))
                )
                before = _statement(status=status)
                after = combine(before, judgement)
                if status not in RANK or status == "unsupported" or status == "contradicted":
                    assert after == before  # nothing to lower, or a human decision
                    continue
                assert RANK[after.status] <= RANK[status], (status, verdict, values)
                if after.status == "supported":
                    assert verdict == "supports" and False not in values and not after.review_required
                assert after.deterministic_status == status


def test_insufficient_or_no_answer_is_a_review_never_a_pass() -> None:
    for judgement in (None, GroundingJudgement(statement=1, verdict="insufficient")):
        after = combine(_statement(), judgement)
        assert after.status == "partially_supported" and after.review_required
        assert after.verifier_flags in (["not_verified"], ["insufficient_evidence"])


def test_a_wrong_party_is_flagged_and_sent_to_review() -> None:
    judgement = GroundingJudgement(
        statement=1, verdict="supports", attributed_party="Employer", party_correct=False, rationale="EI-14 is the Engineer's."
    )
    after = combine(_statement(), judgement, model="m", prompt_version=3)
    assert after.status == "partially_supported" and after.review_required
    assert after.verifier_flags == ["party_misattributed"]
    assert (after.verifier_model, after.verifier_prompt_version, after.verifier_rationale) == ("m", 3, "EI-14 is the Engineer's.")


class _Executor:
    def __init__(self, output: Optional[Dict[str, Any]] = None, *, degraded: bool = False, fail: bool = False):
        self.calls: List[Dict[str, Any]] = []
        self.output, self.degraded, self.fail = output, degraded, fail

    async def run(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("boom")
        output = self.output if not self.degraded else kwargs["fallback"]().model_dump()
        return SimpleNamespace(output=output, degraded=self.degraded, model=None if self.degraded else "judge-m", prompt_version=2)


def _passage() -> SourceEvidence:
    return SourceEvidence(
        source_id="s1", source_type="context_document", allowed_use="fact", organization_id="o", project_id="p",
        label="Handover record", text="Handover of chainage 10 to 14 on 4 March 2026.",
    )


async def test_verify_paragraph_judges_only_statements_that_claim_support() -> None:
    grounding = [
        _statement("Handover was on 4 March 2026."),
        _statement("The Contractor states the delay was 46 days.", status="unsupported"),
        _statement("Confirmed by the reviewer.", status="user_confirmed"),
        _statement("Notice was given on 9 March 2026.", status="partially_supported"),
    ]
    executor = _Executor(
        {
            "judgements": [
                {"statement": 1, "verdict": "supports", "rationale": "Handover record."},
                {"statement": 2, "verdict": "contradicts", "rationale": "Notice was 19 March."},
            ],
            "omitted_contrary_evidence": True,
        }
    )
    result = await verify_paragraph(
        executor, SimpleNamespace(), role="employer", sender="ABC Infra", assertion_text="Site handed over late",
        statements=grounding, grounding=grounding, passages=[_passage()],
    )
    assert result.outcome == "completed" and result.omitted_contrary_evidence
    assert sorted(result.statements) == [0, 3]
    assert result.statements[0].status == "supported" and result.statements[0].verifier_model == "judge-m"
    assert result.statements[3].status == "contradicted" and result.statements[3].review_required
    payload = executor.calls[0]["payload"]
    assert "1. Handover was on 4 March 2026." in payload["statements"]
    assert "2. Notice was given on 9 March 2026." in payload["statements"]
    assert "46 days" not in payload["statements"] and "reviewer" not in payload["statements"]
    assert payload["sources"].count("- ") == 1 and "Handover record" in payload["sources"]
    assert executor.calls[0]["schema_key"] == "grounding_judge.v1"


async def test_a_degraded_or_failed_verifier_never_leaves_a_statement_supported() -> None:
    for executor in (_Executor(degraded=True), _Executor(fail=True)):
        grounding = [_statement()]
        result = await verify_paragraph(
            executor, SimpleNamespace(), role="employer", sender=None, assertion_text="x",
            statements=grounding, grounding=grounding, passages=[_passage()],
        )
        assert result.outcome == "degraded"
        assert result.statements[0].status == "partially_supported" and result.statements[0].review_required
        assert result.statements[0].verifier_flags == ["not_verified"]


async def test_nothing_to_judge_means_no_model_call() -> None:
    executor = _Executor({"judgements": []})
    grounding = [_statement(status="unsupported")]
    result = await verify_paragraph(
        executor, SimpleNamespace(), role="employer", sender=None, assertion_text="x",
        statements=grounding, grounding=grounding, passages=[],
    )
    assert result.outcome == "not_needed" and executor.calls == []


# --------------------------------------------------------------------------- #
# On the Bench

REFERENCE = "We refer to your letter CTR/2026/118 dated 02-11-2026."


class _JudgedLLM(harness.StubLLM):
    """Writes the point as the incoming letter's reference; the judge contradicts it."""

    def __init__(self, verdict: str) -> None:
        super().__init__(analysis={"assertions": []})
        self.verdict = verdict

    async def __call__(self, prompt: str, max_tokens: int) -> str:
        if "write the reply paragraph" in prompt:
            self.calls.append(prompt)
            return json.dumps({"text": REFERENCE, "clause_refs": []})
        if "check each numbered statement" in prompt:
            self.calls.append(prompt)
            count = sum(1 for line in prompt.split("Statements to check:")[1].splitlines() if line[:1].isdigit())
            return json.dumps(
                {
                    "judgements": [
                        {"statement": n, "verdict": self.verdict, "party_correct": True, "rationale": "Checked."}
                        for n in range(1, count + 1)
                    ]
                }
            )
        return await super().__call__(prompt, max_tokens)


async def _bench_with(verdict: str, monkeypatch) -> Any:
    llm = _JudgedLLM(verdict)
    service, db, _ = harness._bench(monkeypatch, llm)
    letter_id = await harness._opened(service)
    bench = await harness._composed(service, letter_id)
    run = DraftRun(**next(d for d in db.letter_draft_runs.docs if d["run_id"] == bench.board.draft_run_id))
    return llm, db, bench, run


async def test_a_contradicting_verdict_lowers_the_board_and_blocks_approval(monkeypatch) -> None:
    llm, db, bench, run = await _bench_with("contradicts", monkeypatch)
    assert llm.count("check each numbered statement") >= 1
    deterministic = [s for s in run.grounding if s.text == REFERENCE]
    assert deterministic and all(s.status == "supported" for s in deterministic)  # the run is untouched
    lowered = [s for s in bench.board.grounding if s.text == REFERENCE and s.deterministic_status == "supported"]
    assert lowered and all(s.status == "contradicted" and s.review_required for s in lowered)
    assert all(a.verifier == "completed" for a in bench.board.assessments)
    assert any(a.contradicting_evidence for a in bench.board.assessments)
    blockers = await bench_approval_blockers(db, run)
    assert any("according to the semantic check" in b for b in blockers)


async def test_a_supporting_verdict_changes_nothing_and_adds_no_blocker(monkeypatch) -> None:
    llm, db, bench, run = await _bench_with("supports", monkeypatch)
    judged = [s for s in bench.board.grounding if s.text == REFERENCE and s.deterministic_status]
    assert judged and all(s.status == "supported" and not s.review_required for s in judged)
    blockers = await bench_approval_blockers(db, run)
    assert not any("semantic check" in b for b in blockers)
