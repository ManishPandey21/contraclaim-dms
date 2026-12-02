"""Per-assertion contractual assessment (Letter Bench Phase 2, M3).

For each assertion of the incoming letter the reviewer sees one record with
eleven fields: what was asserted and by whom, the provisions that govern it
(with SCC amendments applied by ``resolve_precedence``), the evidence for and
against, our previous position, what is missing, the proposed response, its
citations, what must be confirmed and the risks.

Everything here is assembled from material the drafting step already had:
the passages the façade authorised for THIS assertion (the same passages the
paragraph prompt and the run ledger hold) and the grounding the run recorded
for the composed paragraph. Nothing is retrieved here and nothing is judged
by a model; the semantic verifier (M4) may later only downgrade what this
records.

Every field is either populated or carries an explicit reason in
``none_found``, so an empty field never reads as "checked and fine".
Contradicting evidence is never dropped.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Sequence

from ...models.letter_bench import AssertionAssessment, AssessmentItem, Assertion, ReplyParagraph
from ...models.letter_drafting import GroundingStatement, SourceEvidence

#: The eleven fields, in the order the design lists them.
ASSESSMENT_FIELDS = (
    "incoming_assertion",
    "party",
    "provisions",
    "supporting_evidence",
    "contradicting_evidence",
    "previous_position",
    "missing_information",
    "proposed_response",
    "citations",
    "facts_requiring_confirmation",
    "risks",
)

_CONFIRM = re.compile(r"\[CONFIRM:\s*([^\]]+)\]", re.IGNORECASE)
_SUPPORTING = {"supported", "partially_supported", "user_confirmed"}
#: Worst first: the status a source gets when several statements cite it.
_SEVERITY = ["contradicted", "unsupported", "partially_supported", "user_confirmed", "supported", "not_applicable"]

_NONE_FOUND = {
    "incoming_assertion": "The assertion has no quoted text.",
    "party": "The incoming letter names no sender.",
    "provisions": "No current, authorised contract clause matched this assertion.",
    "supporting_evidence": "No statement of the paragraph is backed by a project document, register or fact source.",
    "contradicting_evidence": "No contradicting passage was found by the deterministic check; the semantic verifier has not run.",
    "previous_position": "No earlier letter of the thread matched this assertion.",
    "missing_information": "Nothing was identified as missing.",
    "proposed_response": "No paragraph was written for this assertion.",
    "citations": "The paragraph was written without any source passage.",
    "facts_requiring_confirmation": "No fact was flagged for confirmation.",
    "risks": "No risk or reservation was recorded.",
}


def _norm(text: str) -> str:
    return " ".join((text or "").split()).lower()


def _clause_key(number: Optional[str]) -> str:
    return str(number or "").strip().rstrip(".").lower()


def _item(source: SourceEvidence, status: Optional[str] = None, note: Optional[str] = None) -> AssessmentItem:
    meta = source.metadata or {}
    return AssessmentItem(
        source_id=source.source_id,
        label=source.label or source.source_id,
        source_type=source.source_type,
        allowed_use=source.allowed_use,
        document_id=source.document_id,
        letter_id=source.letter_id,
        page_numbers=list(source.page_numbers or []),
        clause_number=source.clause_number,
        precedence=meta.get("precedence"),
        status=status,
        note=note,
    )


def _worst(statuses: Iterable[str]) -> Optional[str]:
    ranked = [s for s in statuses if s in _SEVERITY]
    return min(ranked, key=_SEVERITY.index) if ranked else None


def paragraph_statements(
    paragraph: Optional[ReplyParagraph], grounding: Sequence[GroundingStatement]
) -> List[GroundingStatement]:
    """The grounding statements whose sentence is part of this paragraph."""
    if paragraph is None or not (paragraph.text or "").strip():
        return []
    body = _norm(paragraph.text)
    return [g for g in grounding if _norm(g.text) and _norm(g.text) in body]


def build_assessment(
    assertion: Assertion,
    *,
    sender: Optional[str],
    paragraph: Optional[ReplyParagraph],
    passages: Sequence[SourceEvidence],
    grounding: Sequence[GroundingStatement],
    residual_risks: Sequence[str] = (),
) -> AssertionAssessment:
    """The eleven-field record for one assertion. Deterministic; never calls a model."""
    statements = paragraph_statements(paragraph, grounding)
    by_source: Dict[str, List[str]] = {}
    for statement in statements:
        if statement.source_id:
            by_source.setdefault(statement.source_id, []).append(statement.status)

    provisions = [
        _item(p, _worst(by_source.get(p.source_id, [])))
        for p in passages
        if p.allowed_use == "clause" or p.source_type == "contract_clause"
    ]
    history = [_item(p) for p in passages if p.allowed_use == "history_only"]
    supporting: List[AssessmentItem] = []
    for p in passages:
        if p.allowed_use in {"clause", "history_only"} or p.source_type == "contract_clause":
            continue
        status = _worst(by_source.get(p.source_id, []))
        if status in _SUPPORTING:
            supporting.append(_item(p, status))
    contradicting = [
        AssessmentItem(
            source_id=s.source_id or "statement",
            label=s.source_label or s.source_id or "Statement of the paragraph",
            document_id=s.document_id,
            status=s.status,
            note=s.contradiction or s.text,
        )
        for s in statements
        if s.status == "contradicted"
    ]

    text = (paragraph.text if paragraph else "") or ""
    confirm = [m.strip() for m in _CONFIRM.findall(text)]
    unsupported = [
        s.text.strip()
        for s in statements
        if (s.status == "unsupported" or s.requires_confirmation) and s.status != "user_confirmed"
    ]
    clause_keys = {_clause_key(p.clause_number) for p in provisions if p.clause_number}
    missing = [
        f"Clause {check.clause_number}: the sender cites it, but no current, authorised text of it was found."
        for check in assertion.clause_checks
        if check.clause_number and _clause_key(check.clause_number) not in clause_keys
    ]
    missing.extend(f"To confirm: {item}" for item in confirm)

    risks = [str(r) for r in residual_risks if str(r or "").strip()]
    risks.extend(f"Contradicting evidence: {c.label}" for c in contradicting)
    unresolved = sorted({p.clause_number for p in provisions if p.precedence == "unresolved" and p.clause_number})
    risks.extend(f"Clause {n}: which instrument governs is not settled; confirm before relying on it." for n in unresolved)

    record = AssertionAssessment(
        assertion_id=assertion.assertion_id,
        incoming_assertion=assertion.quoted_text or "",
        party=(sender or "").strip() or None,
        party_basis="Sender of the incoming letter" if (sender or "").strip() else None,
        provisions=provisions,
        supporting_evidence=supporting,
        contradicting_evidence=contradicting,
        previous_position=history,
        missing_information=list(dict.fromkeys(missing)),
        proposed_response=text.strip() or None,
        proposed_paragraph_id=paragraph.paragraph_id if paragraph else None,
        citations=[_item(p, _worst(by_source.get(p.source_id, []))) for p in passages],
        facts_requiring_confirmation=list(dict.fromkeys([*confirm, *unsupported])),
        risks=list(dict.fromkeys(risks)),
        verifier="not_run",
    )
    record.none_found = {
        name: reason for name, reason in _NONE_FOUND.items() if not getattr(record, name)
    }
    return record
