"""Semantic verification of a composed paragraph (Letter Bench Phase 2, M4).

The deterministic grounding check (Phase 1) says whether a sentence is tied to
a source. It cannot say whether the source actually says it, whether the right
party is named, or whether a date, a cause or an entitlement was invented
around a real citation. This module asks a model that, through
``SkillExecutor`` with the strict ``grounding_judge.v1`` schema, and combines
the answer with the deterministic status under one rule:

    **the verifier can only lower a status, never raise it.**

* The final status is the more severe of the deterministic status and the
  verifier's.
* ``insufficient``, a missing judgement or a degraded call gives at most
  ``partially_supported`` with ``review_required`` - never ``supported``.
* A wrong party, a wrong date or amount, unsupported causation, chronology or
  entitlement each gives at most ``partially_supported`` with a named flag and
  ``review_required``.
* Only statements that currently claim support are judged: downgrade-only
  means nothing else could change. A human confirmation (``user_confirmed``)
  and ``not_applicable`` are never touched.
* The verifier sees only the passages the façade authorised for this
  assertion. It reads no document itself, and it never overrides access
  control or the approval gate.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from ...models.letter_bench import GroundingJudgement, GroundingJudgeOutput
from ...models.letter_drafting import GroundingStatement, SourceEvidence
from ..assertion_evidence import render_passages
from .prompts import GROUNDING_JUDGE_PROMPT_KEY

logger = logging.getLogger(__name__)

SCHEMA_KEY = "grounding_judge.v1"
#: Statuses the verifier may examine. Everything else is already as low as the
#: verifier could make it, or is a human decision.
JUDGED = frozenset({"supported", "partially_supported"})
#: Most severe first.
_SEVERITY = ["contradicted", "unsupported", "partially_supported", "supported"]
_VERDICT_STATUS = {
    "supports": "supported",
    "partially": "partially_supported",
    "contradicts": "contradicted",
    "insufficient": "partially_supported",
}
_FLAG_CHECKS = (
    ("party_correct", "party_misattributed"),
    ("dates_amounts_match", "dates_or_amounts_differ"),
    ("causation_supported", "causation_unsupported"),
    ("chronology_consistent", "chronology_inconsistent"),
    ("entitlement_supported", "entitlement_unsupported"),
)


def _more_severe(a: str, b: str) -> str:
    return a if _SEVERITY.index(a) <= _SEVERITY.index(b) else b


def combine(
    statement: GroundingStatement,
    judgement: Optional[GroundingJudgement],
    *,
    model: Optional[str] = None,
    prompt_version: Optional[int] = None,
) -> GroundingStatement:
    """The statement after verification. Its status is never higher than before."""
    if statement.status not in JUDGED:
        return statement
    flags: List[str] = []
    review = False
    verdict: Optional[str]
    proposed: str
    rationale: Optional[str]
    if judgement is None:
        verdict, proposed, rationale = None, "partially_supported", "Not judged: the verifier gave no answer."
        flags.append("not_verified")
        review = True
    else:
        verdict = judgement.verdict
        proposed = _VERDICT_STATUS.get(verdict, "partially_supported")
        rationale = (judgement.rationale or "").strip()[:500] or None
        if verdict == "insufficient":
            flags.append("insufficient_evidence")
            review = True
        for attribute, flag in _FLAG_CHECKS:
            if getattr(judgement, attribute) is False:
                flags.append(flag)
                proposed = _more_severe(proposed, "partially_supported")
                review = True
        if verdict in {"partially", "contradicts"}:
            review = True
    final = _more_severe(statement.status, proposed)
    return statement.model_copy(
        update={
            "status": final,
            "deterministic_status": statement.status,
            "verifier_verdict": verdict,
            "verifier_flags": flags,
            "verifier_rationale": rationale,
            "verifier_model": model,
            "verifier_prompt_version": prompt_version,
            "review_required": statement.review_required or review or final != statement.status,
        }
    )


@dataclass
class ParagraphVerification:
    statements: Dict[int, GroundingStatement] = field(default_factory=dict)
    outcome: str = "not_needed"  # not_needed | completed | degraded
    omitted_contrary_evidence: bool = False
    rationale: Optional[str] = None


async def verify_paragraph(
    executor: Any,
    version: Any,
    *,
    role: str,
    sender: Optional[str],
    assertion_text: str,
    statements: Sequence[GroundingStatement],
    grounding: Sequence[GroundingStatement],
    passages: Sequence[SourceEvidence],
    fence: Any = lambda text: text,
    skip_llm: Optional[str] = None,
) -> ParagraphVerification:
    """Judge one paragraph's statements that claim support.

    ``statements`` are elements of ``grounding``; the result is keyed by their
    position in ``grounding`` so the caller replaces them in place.
    """
    index = {id(item): position for position, item in enumerate(grounding)}
    judged = [s for s in statements if s.status in JUDGED and id(s) in index]
    if not judged:
        return ParagraphVerification()
    numbered = "\n".join(f"{n}. {fence(s.text)}" for n, s in enumerate(judged, start=1))
    try:
        result = await executor.run(
            version=version,
            role=role,
            prompt_key=GROUNDING_JUDGE_PROMPT_KEY,
            payload={
                "sender": fence(sender or "not stated"),
                "assertion": fence(assertion_text),
                "sources": render_passages(passages, fence) or "None.",
                "statements": numbered,
            },
            fallback=lambda: GroundingJudgeOutput(judgements=[]),
            schema_key=SCHEMA_KEY,
            max_tokens=1200,
            skip_llm=skip_llm,
        )
        output = GroundingJudgeOutput.model_validate(result.output)
        degraded, model, prompt_version = bool(result.degraded), result.model, result.prompt_version
    except Exception as exc:  # a failed verifier is a review, never a pass
        logger.warning("semantic verifier failed: %s", type(exc).__name__)
        output, degraded, model, prompt_version = GroundingJudgeOutput(judgements=[]), True, None, None
    by_number = {j.statement: j for j in output.judgements}
    verification = ParagraphVerification(
        outcome="degraded" if degraded else "completed",
        omitted_contrary_evidence=bool(output.omitted_contrary_evidence) and not degraded,
        rationale=(output.rationale or "").strip()[:500] or None,
    )
    for number, statement in enumerate(judged, start=1):
        judgement = None if degraded else by_number.get(number)
        verification.statements[index[id(statement)]] = combine(
            statement, judgement, model=model, prompt_version=prompt_version
        )
    return verification
