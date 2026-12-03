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
Correspondence thread and registers (M2) - the letters of this conversation
come only from ``ConversationService.get_authorized_conversation_chain`` (the
actor's canonical letter visibility, narrowed to the anchor's workspace), and
each letter's body is read through the publication policy. They are history,
never proof (``allowed_use="history_only"``): what a party said earlier is
not evidence that it is true. Register rows (key dates, variations, claims
and EOT, hindrances, IPC bills, bank guarantees) are read with the actor's
``build_scope_query`` intersected with the draft's organisation and project.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..models.contract_document import ApplicableInstrument, CurrentState
from ..models.letter_drafting import SourceEvidence
from .contract_qa_evidence import resolve_precedence
from .contract_scope_resolver import resolve_authorized_project_universe
from .publication_policy import consumable_fact_text, is_consumable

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
#: Letters of the conversation thread offered to drafting (most recent last).
THREAD_LETTERS = 6
#: Most recent rows read from each register.
REGISTER_ROWS = 5
THREAD_CHARS = 1200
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

    async def thread_passages(
        self,
        letter_id: Optional[str],
        organization_id: Optional[str],
        project_id: Optional[str],
        current_user: Any,
        chain_loader: Optional[Callable[[str, Any], Awaitable[Sequence[Any]]]],
        *,
        exclude_document_ids: Iterable[str] = (),
    ) -> Tuple[List[SourceEvidence], List[str]]:
        """Earlier letters of this conversation that the actor may read, as history.

        ``chain_loader`` is ``ConversationService.get_authorized_conversation_chain``:
        the one seam that re-authorises every thread member against the actor.
        A member outside the draft's organisation and project is dropped as
        well (never trust a single gate), and so is any letter whose body the
        publication policy withholds. A failure is a warning and no letters.
        """
        org, project = str(organization_id or ""), str(project_id or "")
        if not letter_id or not org or not project or current_user is None or chain_loader is None:
            return [], []
        try:
            chain = list(await chain_loader(str(letter_id), current_user))
        except Exception as exc:
            logger.warning("assertion evidence: thread unavailable: %s", type(exc).__name__)
            return [], [f"Correspondence thread unavailable: {type(exc).__name__}"]
        skip_docs = {str(i) for i in exclude_document_ids if i}
        passages: List[SourceEvidence] = []
        withheld = 0
        for entry in chain[-(THREAD_LETTERS + 1):]:
            row = _mapping(entry)
            entry_id = str(row.get("id") or row.get("_id") or "")
            if not entry_id or entry_id == str(letter_id):
                continue
            if str(row.get("organization_id") or "") != org or str(row.get("project_id") or "") != project:
                withheld += 1
                continue
            if skip_docs & {str(row.get(k) or "") for k in ("document_id", "source_document_id")}:
                continue
            if not is_consumable(row):
                withheld += 1
                continue
            body = (consumable_fact_text(row) or str(row.get("content") or "")).strip()
            if not body:
                continue
            letter_no = row.get("letter_no")
            date = _date_label(row.get("date") or row.get("created_at"))
            label = " - ".join(str(p) for p in (letter_no, row.get("subject"), date) if p) or "Earlier letter"
            passages.append(
                SourceEvidence(
                    source_id=f"thread:{entry_id}",
                    source_type="prior_correspondence",
                    allowed_use="history_only",
                    organization_id=org,
                    project_id=project,
                    label=f"Earlier letter: {label}"[:200],
                    text=body[:THREAD_CHARS],
                    snippet=body[:300],
                    letter_id=entry_id,
                    metadata={"retrieved": True, "thread": True, "letter_no": letter_no, "date": date},
                )
            )
        warnings = [f"{withheld} letter(s) of the thread were not used."] if withheld else []
        return passages[-THREAD_LETTERS:], warnings

    async def register_passages(
        self,
        organization_id: Optional[str],
        project_id: Optional[str],
        current_user: Any,
        permission_check: Optional[Callable[[Any, str], Awaitable[bool]]],
    ) -> Tuple[List[SourceEvidence], List[str]]:
        """The project's most recent register rows the actor may see, as facts.

        A register is read only when ``permission_check`` (``PolicyService.has_permission``)
        grants the actor that register's view permission; with no checker,
        nothing is read.

        Each register is read with the actor's ``build_scope_query`` AND the
        draft's organisation and project, so a row of another workspace is
        never read. An unreadable register is a warning naming the register
        and the error type, never a wider read.
        """
        org, project = str(organization_id or ""), str(project_id or "")
        if self.db is None or not org or not project or current_user is None or permission_check is None:
            return [], []
        from ..core.security import build_scope_query

        try:
            scope = build_scope_query(current_user, organization_id=org, project_id=project)
        except Exception as exc:  # an unresolvable actor scope denies, never widens
            return [], [f"Registers unavailable: {type(exc).__name__}"]
        query = {"$and": [scope, {"organization_id": org, "project_id": project}]}
        passages: List[SourceEvidence] = []
        warnings: List[str] = []
        for register, (collection, sort_field, permission, render) in _REGISTERS.items():
            try:
                allowed = await permission_check(current_user, permission)
            except Exception as exc:
                warnings.append(f"Register {register} unavailable: {type(exc).__name__}")
                continue
            if not allowed:
                continue
            try:
                cursor = self.db[collection].find(query).sort(sort_field, -1).limit(REGISTER_ROWS)
                rows = [row async for row in cursor]
            except Exception as exc:
                warnings.append(f"Register {register} unavailable: {type(exc).__name__}")
                continue
            for row in rows:
                if str(row.get("organization_id") or "") != org or str(row.get("project_id") or "") != project:
                    continue  # the query enforces this; never trust a single gate
                label, text = render(row)
                if not text:
                    continue
                passages.append(
                    SourceEvidence(
                        source_id=f"register:{register}:{row.get('_id')}",
                        source_type="context_document",
                        allowed_use="fact",
                        organization_id=org,
                        project_id=project,
                        label=label[:200],
                        text=text[:PASSAGE_CHARS],
                        snippet=text[:300],
                        metadata={"retrieved": True, "register": register},
                    )
                )
        return passages, warnings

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
        instruments: Dict[str, ApplicableInstrument] = {
            str(item.document_id): item for item in getattr(universe, "instruments", None) or ()
        }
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
                    metadata=_instrument_metadata(
                        {"document_type": document_type or None, "structured": True},
                        instruments.get(str(record.get("document_id") or "")),
                    ),
                )
            )
        warnings = apply_clause_precedence(
            ledger, list(instruments.values()), list(getattr(universe, "legal_effects", None) or ())
        )
        return ledger, warnings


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
    return _complete_precedence(chosen, ledger)


def render_passages(passages: Sequence[SourceEvidence], fence: Callable[[str], str] = lambda s: s) -> str:
    """Prompt text for the passages: label, then the words, verbatim.

    A history-only source (an earlier letter) is marked as such: it shows what
    was said, never that it is true.
    """
    return "\n".join(
        f"- {_marker(p)}{p.label}: \"{fence(p.text or '')}\""
        for p in passages
    )


_HISTORY_MARK = "[history only - what was said, not proof] "


def _marker(passage: SourceEvidence) -> str:
    if passage.allowed_use == "history_only":
        return _HISTORY_MARK
    meta = passage.metadata or {}
    state = meta.get("precedence")
    if state == "superseded":
        return f"[amended - does not govern; {meta.get('governed_by') or 'another instrument'} governs] "
    if state == "governs" and meta.get("supersedes"):
        return "[governs - amends the clause below] "
    if state == "unresolved":
        return "[precedence unresolved - confirm which instrument governs] "
    return ""


#: Precedence (M3) --------------------------------------------------------- #


def _clause_key(number: Optional[str]) -> str:
    return str(number or "").strip().rstrip(".").lower()


def _instrument_metadata(meta: Dict[str, Any], instrument: Optional[ApplicableInstrument]) -> Dict[str, Any]:
    if instrument is None:
        return meta
    kind = instrument.contract_document_type
    return {
        **meta,
        "contract_id": instrument.contract_id,
        "contract_document_id": instrument.contract_document_id,
        "contract_document_type": getattr(kind, "value", kind),
    }


def apply_clause_precedence(
    ledger: List[SourceEvidence],
    instruments: Sequence[ApplicableInstrument],
    legal_effects: Sequence[Dict[str, Any]],
) -> List[str]:
    """Mark which instrument governs each clause that more than one instrument contains.

    ``resolve_precedence`` decides at INSTRUMENT level from canonical legal
    effects only (an SCC that OVERRIDES the GCC). It applies to a clause only
    where both instruments carry that clause number in the same contract: a
    clause found in one instrument alone has nothing to be amended by. No
    passage is removed - the amended wording stays, marked as not governing,
    because a reply that cannot see what was amended cannot say so. When no
    canonical effect separates them the clause is marked unresolved and the
    prompt asks for confirmation; relevance never picks a winner.
    """
    by_contract_document = {item.contract_document_id: item for item in instruments}
    groups: Dict[Tuple[str, str], List[SourceEvidence]] = {}
    for source in ledger:
        meta = source.metadata or {}
        key = _clause_key(source.clause_number)
        if not key or not meta.get("contract_document_id") or not meta.get("contract_id"):
            continue
        groups.setdefault((str(meta["contract_id"]), key), []).append(source)
    warnings: List[str] = []
    for (contract_id, key), members in groups.items():
        ids = sorted({str(m.metadata["contract_document_id"]) for m in members})
        if len(ids) < 2:
            continue
        group_instruments = [by_contract_document[i] for i in ids if i in by_contract_document]
        if len(group_instruments) != len(ids):
            continue
        try:
            outcome = resolve_precedence(group_instruments, legal_effects=legal_effects)
        except Exception as exc:  # an unreadable precedence is unresolved, never a pick
            warnings.append(f"Precedence for clause {key} unavailable: {type(exc).__name__}")
            outcome = None
        governor = outcome.governing if outcome is not None and not outcome.unresolved else None
        governing = governor.contract_document_id if governor is not None else None
        governing_label = next(
            (m.label for m in members if governing and m.metadata.get("contract_document_id") == governing), None
        )
        group = f"{contract_id}:{key}"
        for member in members:
            mine = member.metadata.get("contract_document_id")
            if governing is None:
                state = "unresolved"
            elif mine == governing:
                state = "governs"
            else:
                state = "superseded"
            member.metadata = {
                **member.metadata,
                "precedence": state,
                "precedence_group": group,
                "governed_by": governing_label if state == "superseded" else None,
                "supersedes": state == "governs",
            }
    return warnings


def _complete_precedence(chosen: List[SourceEvidence], ledger: Sequence[SourceEvidence]) -> List[SourceEvidence]:
    """A chosen clause brings the rest of its precedence group with it.

    Offering the GCC wording without the SCC that amends it is how a reply
    relies on a superseded clause; offering the SCC alone hides what changed.
    """
    groups = {(c.metadata or {}).get("precedence_group") for c in chosen} - {None}
    if not groups:
        return chosen
    have = {c.source_id for c in chosen}
    extra = [
        s for s in ledger if (s.metadata or {}).get("precedence_group") in groups and s.source_id not in have
    ]
    return [*chosen, *extra]


def _date_label(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).date().isoformat()
    return str(value)[:10] if value else None


def _mapping(entry: Any) -> Dict[str, Any]:
    if isinstance(entry, dict):
        return entry
    dump = getattr(entry, "model_dump", None)
    if callable(dump):
        data = dump()
        return data if isinstance(data, dict) else {}
    return dict(getattr(entry, "__dict__", {}) or {})


def _short(value: Any, width: int = 240) -> Optional[str]:
    text = " ".join(str(value or "").split())
    return text[:width] if text else None


def _join(parts: Iterable[Any]) -> str:
    return " - ".join(str(p) for p in parts if p not in (None, ""))


def _key_date(row: Dict[str, Any]) -> Tuple[str, str]:
    date = _date_label(row.get("current_approved_key_date") or row.get("original_planned_key_date"))
    name = row.get("title") or row.get("milestone_ref") or "milestone"
    return f"Key date: {name}", _join([row.get("milestone_ref"), row.get("title"), date, _short(row.get("remarks"), 200)])


def _variation(row: Dict[str, Any]) -> Tuple[str, str]:
    return f"Variation {row.get('variation_number') or ''}".strip(), _join(
        [
            row.get("variation_number"),
            _short(row.get("description")),
            f"submitted {row.get('submitted_amount')}" if row.get("submitted_amount") else None,
            f"approved {row.get('approved_amount')}" if row.get("approved_amount") else None,
            row.get("status"),
            row.get("letter_reference"),
        ]
    )


def _claim(row: Dict[str, Any]) -> Tuple[str, str]:
    return f"Claim {row.get('claim_ref') or row.get('title') or ''}".strip(), _join(
        [
            row.get("claim_ref"),
            row.get("title"),
            _short(row.get("description")),
            f"status {row.get('status')}" if row.get("status") else None,
            f"event {_date_label(row.get('event_date'))}" if row.get("event_date") else None,
            f"notice {_date_label(row.get('notice_date'))}" if row.get("notice_date") else None,
            f"amount claimed {row.get('amount_claimed')} {row.get('currency') or ''}".strip()
            if row.get("amount_claimed") is not None
            else None,
            f"EOT claimed {row.get('eot_days_claimed')} days" if row.get("eot_days_claimed") is not None else None,
            f"EOT granted {row.get('eot_days_granted')} days" if row.get("eot_days_granted") is not None else None,
        ]
    )


def _hindrance(row: Dict[str, Any]) -> Tuple[str, str]:
    ref = row.get("hindrance_ref") or row.get("delay_ref") or ""
    return f"Hindrance {ref}".strip(), _join(
        [
            ref,
            row.get("title"),
            _short(row.get("description")),
            row.get("cause"),
            f"from {_date_label(row.get('start_date'))}" if row.get("start_date") else None,
            f"to {_date_label(row.get('end_date'))}" if row.get("end_date") else None,
            row.get("status"),
        ]
    )


def _ipc(row: Dict[str, Any]) -> Tuple[str, str]:
    return f"IPC {row.get('ipc_number') or ''}".strip(), _join(
        [
            row.get("ipc_number"),
            f"period {_date_label(row.get('period_from'))} to {_date_label(row.get('period_to'))}"
            if row.get("period_from") or row.get("period_to")
            else None,
            f"submitted {_date_label(row.get('submission_date'))}" if row.get("submission_date") else None,
            f"status {row.get('status')}" if row.get("status") else None,
        ]
    )


def _guarantee(row: Dict[str, Any]) -> Tuple[str, str]:
    expiry = _date_label(row.get("bg_expiry_date"))
    return f"Bank guarantee {row.get('bg_number') or ''}".strip(), _join(
        [
            row.get("bg_number"),
            row.get("bg_type"),
            f"amount {row.get('bg_amount')} {row.get('currency') or ''}".strip() if row.get("bg_amount") else None,
            f"expires {expiry}" if expiry else None,
            row.get("bg_status"),
        ]
    )


#: register name -> (collection, newest-first sort field, view permission, renderer)
_REGISTERS: Dict[str, Tuple[str, str, str, Callable[[Dict[str, Any]], Tuple[str, str]]]] = {
    "key_dates": ("key_date_milestones", "current_approved_key_date", "dms.keydate.view", _key_date),
    "variations": ("variations", "created_at", "dms.variation.view", _variation),
    "claims": ("claims", "created_at", "dms.claim.view", _claim),
    "hindrances": ("delay_events", "start_date", "dms.hindrance.view", _hindrance),
    "ipc": ("ipc_bills", "submission_date", "dms.ipc.view", _ipc),
    "bank_guarantees": ("bank_guarantees", "bg_expiry_date", "dms.bankguarantee.view", _guarantee),
}
