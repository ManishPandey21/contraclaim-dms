"""Authorised evidence passages for one assertion: the shared seam for drafting.

The Letter Bench used to write each reply paragraph from the assertion, the
decided position and the *numbers and titles* of the clauses the sender cited.
With no clause text, the model invented justifications, and the grounding check
then matched the draft against a ledger the model never saw. That ledger came
from the first sixty eligible clause rows, not from the clauses in dispute.

This module retrieves real passages before drafting, for any consumer
(Letter Bench now; Claim Bench, Arbitration Bench and EOT next). It adds no
second retrieval or authority system:

* **Who may see what** is decided by ``resolve_authorized_project_universe``,
  which checks the actor's entitlement and returns only the documents that are
  applicable, canonically resolvable, consumable and projection-current. That
  set is part of the query, so an ineligible row is never read. When it cannot
  be resolved, the answer is no evidence and a warning. Nothing widens to
  generic search.
* **What a passage is** is ``SourceEvidence``, the model the drafting pipeline,
  the grounding check and the reviewer panel already use.

Selection is deterministic: cited clauses first (exact number, then
sub-clauses), then lexical relevance, inside a character budget. Semantic
ranking is a later milestone; a deterministic first cut keeps every passage
explainable.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterable, List, Optional, Sequence, Set, Tuple

from ..models.contract_document import CurrentState
from ..models.letter_drafting import SourceEvidence
from .contract_scope_resolver import resolve_authorized_project_universe

#: Upper bound on clause rows read for one project. The universe already limits
#: rows to eligible documents; this cap only bounds memory.
MAX_CLAUSE_ROWS = 3000
PASSAGE_CHARS = 1500
_WORD = re.compile(r"[a-z0-9][a-z0-9.\-/]*", re.IGNORECASE)
_STOP = {
    "shall", "which", "where", "there", "their", "these", "those", "under", "within", "without", "about",
    "would", "should", "could", "other", "such", "upon", "with", "from", "that", "this", "have", "been",
    "being", "into", "your", "ours", "will", "also", "said", "same", "time", "days", "date", "letter",
}


def _terms(text: str) -> Set[str]:
    return {w.lower().strip(".-/") for w in _WORD.findall(text or "") if len(w) > 3 and w.lower() not in _STOP}


def _cited(clause_no: Optional[str], cited: Iterable[str]) -> int:
    """2 for the clause itself, 1 for a sub-clause of it, 0 otherwise."""
    number = str(clause_no or "").strip().rstrip(".")
    if not number:
        return 0
    best = 0
    for wanted in cited:
        wanted = str(wanted or "").strip().rstrip(".")
        if not wanted:
            continue
        if number == wanted:
            return 2
        if number.startswith(wanted + ".") or number.startswith(wanted + "("):
            best = 1
    return best


class AssertionEvidence:
    """Clause passages a given actor may rely on, selected per assertion."""

    def __init__(self, db: Any, *, universe_resolver: Callable[..., Any] = resolve_authorized_project_universe) -> None:
        self.db = db
        self._resolve = universe_resolver

    async def clause_ledger(
        self, organization_id: Optional[str], project_id: Optional[str], current_user: Any
    ) -> Tuple[List[SourceEvidence], List[str]]:
        """Every current, AI-authorised clause of the project's eligible documents.

        Organisation and project come from the record being drafted, never from
        the request. The actor is passed to the universe resolver, which applies
        their entitlement.
        """
        org, project = str(organization_id or ""), str(project_id or "")
        if self.db is None or not org or not project:
            return [], ["Contract evidence needs the letter's organisation and project; none was retrieved."]
        try:
            universe = await self._resolve(
                self.db, current_user, organization_id=org, project_id=project, mode=CurrentState()
            )
        except Exception as exc:  # fail closed: no partial or widened answer
            return [], [f"Contract evidence unavailable: {exc}"]
        eligible = sorted(getattr(universe, "eligible_document_ids", None) or [])
        if not eligible:
            return [], []
        cursor = self.db.contract_clauses.find(
            {
                "org_id": org,
                "project_id": project,
                "is_current": True,
                "is_authorised_for_ai": True,
                "document_id": {"$in": eligible},
            }
        ).limit(MAX_CLAUSE_ROWS)
        ledger: List[SourceEvidence] = []
        async for record in cursor:
            text = str(record.get("cleaned_text") or record.get("text") or "").strip()
            if not text:
                continue
            clause_no = record.get("clause_no")
            pages = sorted({int(p) for p in (record.get("page_start"), record.get("page_end")) if p})
            document_type = str(record.get("document_type") or "").strip()
            label = " ".join(
                part for part in (f"Clause {clause_no}" if clause_no else "Clause", record.get("clause_title"),
                                  f"({document_type})" if document_type else "") if part
            )
            ledger.append(
                SourceEvidence(
                    source_id=f"clause_record:{record.get('clause_uid') or record.get('_id')}",
                    source_type="contract_clause",
                    allowed_use="clause",
                    organization_id=org,
                    project_id=project,
                    label=label,
                    text=text[:PASSAGE_CHARS],
                    snippet=text[:300],
                    document_id=str(record.get("document_id") or "") or None,
                    clause_number=clause_no,
                    clause_title=record.get("clause_title"),
                    page_numbers=pages,
                    metadata={"document_type": document_type or None, "structured": True},
                )
            )
        return ledger, []


def select_for_assertion(
    ledger: Sequence[SourceEvidence],
    assertion_text: str,
    cited_clauses: Iterable[str] = (),
    *,
    limit: int = 4,
    char_budget: int = 4000,
    min_overlap: float = 0.2,
) -> List[SourceEvidence]:
    """The passages most relevant to one assertion, cited clauses first.

    A clause the sender cited is always offered when it exists, because
    replying to it without its words is how an interpretation gets invented.
    Other clauses must share at least ``min_overlap`` of the assertion's terms.
    """
    cited = [str(c) for c in cited_clauses if str(c or "").strip()]
    terms = _terms(assertion_text)
    scored: List[Tuple[float, int, SourceEvidence]] = []
    for index, source in enumerate(ledger):
        citation = _cited(source.clause_number, cited)
        overlap = len(terms & _terms(f"{source.clause_title or ''} {source.text or ''}")) / max(len(terms), 1)
        if citation == 0 and overlap < min_overlap:
            continue
        scored.append((citation * 10 + overlap, -index, source))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    chosen: List[SourceEvidence] = []
    used = 0
    for _, _, source in scored:
        size = len(source.text or "")
        if chosen and used + size > char_budget:
            continue
        chosen.append(source)
        used += size
        if len(chosen) >= limit:
            break
    return chosen


def render_passages(passages: Sequence[SourceEvidence], fence: Callable[[str], str] = lambda s: s) -> str:
    """Prompt text for the passages: label, then the clause words, verbatim."""
    return "\n".join(f"- {p.label}: \"{fence(p.text or '')}\"" for p in passages)
