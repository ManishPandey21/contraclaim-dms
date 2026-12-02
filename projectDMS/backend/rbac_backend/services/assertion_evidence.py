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

Project documents (M2) - correspondence, Engineer's instructions and
determinations, programmes, payment records, registers' source documents,
site records - come from the existing project index through
``RetrievalService.search``. Authority is decided BEFORE retrieval:
``eligible_document_ids`` reads the actor's entitlement
(``build_scope_query``) intersected with the record's organisation and
project, keeps only consumable documents, and excludes contract documents
(contract text reaches drafting only through the clause universe above). That
set is pushed into the store filter, so nothing outside it is ever scored,
ranked or returned, and nothing outside it can reach a prompt.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable, Iterable, List, Optional, Sequence, Set, Tuple

from ..models.contract_document import CurrentState
from ..models.letter_drafting import SourceEvidence
from .contract_scope_resolver import resolve_authorized_project_universe
from .publication_policy import is_consumable

logger = logging.getLogger(__name__)

#: Upper bound on clause rows read for one project. The universe already limits
#: rows to eligible documents; this cap only bounds memory.
MAX_CLAUSE_ROWS = 3000
PASSAGE_CHARS = 1500
#: Upper bound on project documents considered eligible for one draft. The
#: query is already bounded by the actor's scope; this cap only bounds memory.
MAX_ELIGIBLE_DOCUMENTS = 5000
#: Document upload types whose text reaches drafting by another governed path.
#: Contract documents go through the clause universe (applicability,
#: projection currency); generic retrieval resolves neither.
_EXCLUDED_UPLOAD_TYPES = ("contract",)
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

    def __init__(
        self,
        db: Any,
        *,
        universe_resolver: Callable[..., Any] = resolve_authorized_project_universe,
        retrieval_factory: Optional[Callable[[], Awaitable[Any]]] = None,
    ) -> None:
        self.db = db
        self._resolve = universe_resolver
        self._retrieval_factory = retrieval_factory or self._default_retrieval
        self._retrieval: Any = None

    async def _default_retrieval(self) -> Any:
        from ..core.config import settings as app_settings
        from ..observability.service import ObservabilityService
        from ..retrieval.dependencies import get_embedding_client, get_llm_generator, get_vector_client
        from ..retrieval.reranker import RerankerService
        from ..retrieval.service import RetrievalService
        from .ai_guardrails import AIOutputGuardrailService

        llm_generator = get_llm_generator()
        return RetrievalService(
            db=self.db,
            embedding_client=get_embedding_client(),
            vector_client=get_vector_client(),
            llm_generator=llm_generator,
            observability=ObservabilityService(self.db),
            reranker=RerankerService.from_settings(app_settings, llm_generator),
            guardrails=AIOutputGuardrailService.from_settings(app_settings),
        )

    async def eligible_document_ids(
        self,
        organization_id: Optional[str],
        project_id: Optional[str],
        current_user: Any,
        *,
        exclude: Iterable[str] = (),
    ) -> Tuple[List[str], List[str]]:
        """Project documents this actor may draft from, decided before any retrieval.

        The actor's entitlement and the record's organisation and project are
        both in the query; publication authority is applied to each row before
        its id is kept. Contract documents are excluded (they have their own
        governed path). Fails closed: no actor, no organisation or project, or a
        lookup error answers no documents and a warning.
        """
        org, project = str(organization_id or ""), str(project_id or "")
        if self.db is None or not org or not project or current_user is None:
            return [], [
                "Project documents need the organisation, project and actor of the draft; none were retrieved."
            ]
        from ..core.security import build_scope_query

        try:
            scope = build_scope_query(current_user, organization_id=org, project_id=project)
        except Exception as exc:  # an unresolvable actor scope denies, never widens
            return [], [f"Project documents unavailable: {type(exc).__name__}"]
        query = {
            "$and": [
                scope,
                {"organization_id": org, "project_id": project},
                {"uploadType": {"$nin": list(_EXCLUDED_UPLOAD_TYPES)}},
            ]
        }
        skip = {str(i) for i in exclude if i}
        ids: List[str] = []
        try:
            cursor = self.db.documents.find(
                query,
                {"_id": 1, "processing_status": 1, "duplicate_status": 1, "lifecycle_state": 1},
            ).limit(MAX_ELIGIBLE_DOCUMENTS)
            async for row in cursor:
                doc_id = str(row.get("_id") or "")
                if doc_id and doc_id not in skip and is_consumable(row):
                    ids.append(doc_id)
        except Exception as exc:
            return [], [f"Project documents unavailable: {type(exc).__name__}"]
        return ids, []

    async def document_passages(
        self,
        organization_id: Optional[str],
        project_id: Optional[str],
        current_user: Any,
        query_text: str,
        eligible_document_ids: Sequence[str],
        *,
        limit: int = 3,
    ) -> Tuple[List[SourceEvidence], List[str]]:
        """Passages from the eligible project documents most relevant to ``query_text``.

        ``eligible_document_ids`` comes from :meth:`eligible_document_ids` and is
        pushed into the store filter by ``RetrievalService.search``; an empty
        list retrieves nothing. A retrieval failure is a warning and no
        passages, never a wider search.
        """
        org, project = str(organization_id or ""), str(project_id or "")
        text = (query_text or "").strip()
        if not eligible_document_ids or not text or not org or not project:
            return [], []
        from ..retrieval.models import SearchFilters, SearchRequest

        try:
            if self._retrieval is None:
                self._retrieval = await self._retrieval_factory()
            response = await self._retrieval.search(
                SearchRequest(
                    query=text[:2000],
                    filters=SearchFilters(org_id=org, project_id=project),
                    limit=max(1, min(limit * 2, 20)),
                ),
                current_user,
                log_run=False,
                eligible_document_ids=list(eligible_document_ids),
            )
        except Exception as exc:
            logger.warning("assertion evidence: document retrieval failed: %s", type(exc).__name__)
            return [], [f"Project document search unavailable: {type(exc).__name__}"]
        allowed = {str(i) for i in eligible_document_ids}
        passages: List[SourceEvidence] = []
        seen: Set[str] = set()
        for result in response.results:
            doc_id = str(result.document_id or "")
            if doc_id not in allowed:  # the search enforces this; never trust a single gate
                continue
            payload = result.payload or {}
            body = str(payload.get("text") or result.snippet or "").strip()
            if not body:
                continue
            source_id = f"document_passage:{doc_id}:{result.chunk_id}"
            if source_id in seen:
                continue
            seen.add(source_id)
            page = result.page if isinstance(result.page, int) else None
            label = str(
                payload.get("subject")
                or payload.get("letter_no")
                or payload.get("file_name")
                or payload.get("source_filename")
                or "Project document"
            )
            passages.append(
                SourceEvidence(
                    source_id=source_id,
                    source_type="context_document",
                    allowed_use="fact",
                    organization_id=org,
                    project_id=project,
                    label=label[:200],
                    text=body[:PASSAGE_CHARS],
                    snippet=body[:300],
                    document_id=doc_id,
                    page_numbers=[page] if page else [],
                    score=float(result.score),
                    metadata={"retrieved": True, "chunk_id": result.chunk_id},
                )
            )
            if len(passages) >= limit:
                break
        return passages, []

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
