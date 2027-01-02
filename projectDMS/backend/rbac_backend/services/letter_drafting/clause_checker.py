"""Relevant Clause Checking Agent (multi-agent workflow Phase 2).

Verifies the clauses cited in an incoming letter against the project's
structured clause records (``contract_clauses``) and enriches the analysis'
``CitedClauseEvaluation`` entries: existence, title, contract wording snippet,
a conservative applicability signal, and SCC/addendum-modification alerts.

Grounding rules honoured here:
- Never asserts a negative legal conclusion: ``applicable_to_issue`` is only
  ever True (clear keyword overlap) or None (left for the drafter).
- ``exists_in_contract=False`` is only set when the project actually has
  clause records — if the contract was never clause-indexed everything stays
  None with an explanatory drafter comment.
- Position effect stays "unknown": the human decides the contractual position.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from ...models.letter_drafting import CitedClauseEvaluation, IncomingLetterAnalysis

logger = logging.getLogger(__name__)

# "GCC 8.4", "SCC Clause 9.2", "Sub-Clause 8.4(a)" -> "8.4" / "9.2" / "8.4(a)"
_PREFIX_RE = re.compile(
    r"^(?:gcc|scc|pcc|er)?\s*(?:sub[-\s]?clauses?|clauses?|articles?|sections?)?\s*",
    re.IGNORECASE,
)
# "17.5(b)" -> clause "17.5", item "b". The contract is stored one row per
# printed clause, so a cited item is normally inside its clause's row.
_ITEM_RE = re.compile(r"^(\d+(?:\.\d+)*)\s*\(\s*([a-z]{1,4}|\d{1,2})\s*\)", re.IGNORECASE)
_STOPWORDS = {
    "the", "and", "for", "with", "shall", "this", "that", "from", "have",
    "been", "will", "under", "upon", "any", "all", "such", "may", "not",
}

_MODIFIER_TYPES = ("SCC", "PCC", "ADDEND", "CORRIG", "AMEND")


def _is_modifier(record: dict) -> bool:
    """A row of the Special Conditions or of an amending document.

    The section a person confirmed for the row decides where there is one: a
    file that binds General and Special Conditions together has one document
    type for both.
    """
    section = str(record.get("contract_section") or "")
    if section == "special_conditions":
        return True
    if section == "general_conditions":
        return False
    return str(record.get("document_type") or "").upper().startswith(_MODIFIER_TYPES)


def _modifier_label(record: dict) -> str:
    if str(record.get("contract_section") or "") == "special_conditions":
        part = record.get("special_conditions_part")
        return f"SCC Part {part}" if part else "SCC"
    return str(record.get("document_type") or "modifier")


def normalize_cited_clause(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    cleaned = _PREFIX_RE.sub("", str(value).strip()).strip(" .;:,")
    return cleaned or None


def parent_and_item(number: Optional[str]) -> Optional[tuple]:
    """("17.5", "b") for "17.5(b)"; None when no item is cited."""
    match = _ITEM_RE.match(number or "")
    return (match.group(1), match.group(2)) if match else None


def _item_start(text: str, item: str) -> Optional[int]:
    """Where the item's own marker stands in the clause wording, "(b)" or "b)"."""
    found = re.search(rf"(?:(?<=\s)|^|(?<=[:;.]))\(?{re.escape(item)}\)(?=\s)", text, re.IGNORECASE)
    return found.start() if found else None


def _terms(*texts: Optional[str]) -> set:
    combined = " ".join(t for t in texts if t)
    return {
        token
        for token in re.findall(r"[a-z]{4,}", combined.lower())
        if token not in _STOPWORDS
    }


class ClauseCheckingAgent:
    """Enrich cited-clause evaluations from structured clause records."""

    COLLECTION = "contract_clauses"
    APPLICABILITY_MIN_HITS = 2
    #: Rows read to learn whether the project has a usable clause index at all.
    #: More than one, because a row whose document is blocked does not count.
    INDEX_PROBE_ROWS = 50
    #: One clause number can have several rows: the base clause, the conditions
    #: that amend it, and the same number in another volume.
    ROWS_PER_CITED_CLAUSE = 50

    def __init__(self, db: Any) -> None:
        self.db = db

    async def enrich(
        self,
        analysis: IncomingLetterAnalysis,
        org_id: str,
        project_id: str,
    ) -> IncomingLetterAnalysis:
        if self.db is None or not org_id or not project_id:
            return analysis
        if not analysis.cited_clause_evaluations:
            return analysis

        cited = sorted(
            {
                number
                for number in (
                    normalize_cited_clause(evaluation.clause_number)
                    for evaluation in analysis.cited_clause_evaluations
                )
                if number
            }
        )
        parents = {item[0] for item in map(parent_and_item, cited) if item}
        cited = sorted({*cited, *parents})
        records = await self._load_records(org_id, project_id, clause_numbers=cited)
        # "Not found" is only said about a project that HAS an index. When none
        # of the cited numbers matched, that has to be asked separately: the
        # matching rows no longer say anything about the rest of the index.
        has_index = bool(records) or bool(
            await self._load_records(org_id, project_id, limit=self.INDEX_PROBE_ROWS)
        )
        modifications, profile_record, profile_problem = await self._load_structure(
            org_id, project_id, cited
        )
        by_no: Dict[str, List[dict]] = {}
        for record in records:
            key = str(record.get("clause_no") or "").strip()
            if key:
                by_no.setdefault(key, []).append(record)

        # Applicability is an evidence verdict, so it is judged against what
        # the letter says. AI reply advice (key_reply_points) is not that.
        issue_terms = _terms(
            analysis.subject,
            analysis.main_request,
        )

        enriched: List[CitedClauseEvaluation] = []
        for evaluation in analysis.cited_clause_evaluations:
            evaluated = self._evaluate(evaluation, by_no, has_index, issue_terms)
            enriched.append(
                self._with_special_conditions(
                    evaluated, modifications, profile_record, profile_problem
                )
            )
        return analysis.model_copy(update={"cited_clause_evaluations": enriched})

    async def _load_structure(self, org_id: str, project_id: str, cited: List[str]) -> tuple:
        """Special Conditions items touching the cited clauses, and the project's order of priority.

        Only from documents whose structure a person has confirmed and which
        may publish. A failure here is reported as nothing found, never as a
        clean bill: the base evaluation still stands on its own.
        """
        from ..contract_clause.structure_service import load_project_profile, load_standing_modifications
        from ..publication_policy import blocked_document_ids

        try:
            found = await load_standing_modifications(self.db, org_id, project_id, cited)
            documents = {str(item.get("document_id") or "") for items in found.values() for item in items}
            blocked = await blocked_document_ids(self.db, sorted(documents)) if documents else set()
            if blocked:
                found = {
                    number: [i for i in items if str(i.get("document_id") or "") not in blocked]
                    for number, items in found.items()
                }
            profile_record, profile_problem = await load_project_profile(self.db, org_id, project_id)
            if profile_record is not None:
                # Reported beside the order, never folded into it: the order in
                # force does not wait for the executed agreement, and a change
                # awaiting review is not applied.
                from ..contract_clause.precedence_governance import read_approved_precedence

                standing = await read_approved_precedence(self.db, org_id, project_id)
                profile_record = {
                    **profile_record,
                    "contract_agreement_verified": standing.agreement_verified,
                    "change_awaiting_review": standing.pending_change,
                }
        except Exception as exc:
            logger.warning("clause check: structure load failed: %s", exc)
            return {}, None, "the project's contract structure could not be read"
        return found, profile_record, profile_problem

    def _with_special_conditions(
        self,
        evaluation: CitedClauseEvaluation,
        modifications: Dict[str, List[dict]],
        profile_record: Optional[dict],
        profile_problem: Optional[str],
    ) -> CitedClauseEvaluation:
        """Say what each part of the Special Conditions does to the cited clause.

        One answer per part, never merged and never ranked against each other:
        which part governs depends on the work the letter concerns, and that is
        for the person to decide. Unverified readings are named as such.
        """
        from ..contract_clause.precedence import applicable_parts, effective_provisions
        from ..contract_clause.structure_service import (
            discipline_rules_from_record,
            modification_from_record,
            profile_from_record,
        )

        number = normalize_cited_clause(evaluation.clause_number) or ""
        items = modifications.get(number) or []
        if not items and (cited_item := parent_and_item(number)):
            # Special Conditions name the clause; an item cited from it is
            # affected with it, so they are shown for the clause.
            number = cited_item[0]
            items = modifications.get(number) or []
        if not items:
            return evaluation
        rules = discipline_rules_from_record(profile_record) if profile_record else []
        configured_parts, _ = applicable_parts(rules, [])
        parts: List[Optional[str]] = list(
            dict.fromkeys(
                [*configured_parts, *[i.get("special_conditions_part") for i in items if i.get("special_conditions_part")]]
            )
        ) or [None]
        scope_by_part = {rule.special_conditions_part: rule.description or rule.discipline for rule in rules}
        for item in items:
            part = item.get("special_conditions_part")
            if part and part not in scope_by_part and item.get("part_scope"):
                scope_by_part[part] = str(item["part_scope"])

        provisions = effective_provisions(
            number, [modification_from_record(item, number) for item in items], parts
        )
        # An item that leaves nothing of a clause reaches its sub-clauses: say which clause it names.
        stated_for = {
            (i.get("special_conditions_part"), str(i.get("item_no"))): i["stated_for_clause"]
            for i in items
            if i.get("stated_for_clause")
        }
        entries: List[Dict[str, Any]] = []
        lines: List[str] = []
        for provision in provisions:
            if not provision.modifications:
                continue
            label = f"SCC Part {provision.part}" if provision.part else "Special Conditions"
            scope = scope_by_part.get(provision.part or "")
            entries.append(
                {
                    "part": provision.part,
                    "part_scope": scope,
                    "status": provision.status.value,
                    "base_text_applies": provision.base_text_applies,
                    "review_reasons": list(provision.review_reasons),
                    "items": [
                        {
                            "item_no": m.item_no,
                            "effect": m.effect.value,
                            "effect_phrase": m.effect_phrase,
                            "page_start": m.page_start,
                            "page_end": m.page_end,
                            "verified": m.verified,
                            "wording": m.text[:600],
                        }
                        for m in provision.modifications
                    ],
                }
            )
            refs = ", ".join(
                f"item {m.item_no} (p. {m.page_start}"
                + (f"-{m.page_end}" if m.page_end and m.page_end != m.page_start else "")
                + ("" if m.verified else ", not verified")
                + (
                    f", stated for Clause {stated_for[(provision.part, str(m.item_no))]}"
                    if (provision.part, str(m.item_no)) in stated_for
                    else ""
                )
                + ")"
                for m in provision.modifications
            )
            lines.append(
                f"{label}{f' ({scope})' if scope else ''}: {provision.status.value.replace('_', ' ')}, {refs}"
            )
        if not entries:
            return evaluation

        notes = [f"Clause {number} is touched by the Special Conditions. " + "; ".join(lines) + "."]
        if len(entries) > 1:
            notes.append(
                "The parts amend this clause separately; read the part that applies to the work "
                "concerned, and both where the matter concerns both."
            )
        if profile_record and not profile_problem:
            try:
                profile = profile_from_record(profile_record)
                order = profile.compare("special_conditions", "general_conditions")
                special = profile.entry_for("special_conditions")
                general = profile.entry_for("general_conditions")
                if order is not None and special and general:
                    relation = {-1: "rank above", 1: "rank below", 0: "rank level with"}[order]
                    notes.append(
                        f"Order of priority ({profile.source_reference}): {special.label} {special.name} "
                        f"{relation} {general.label} {general.name}."
                    )
                    if profile_record.get("change_awaiting_review"):
                        notes.append(
                            "A change to this order has been proposed and awaits review; "
                            "the approved order above applies until it is approved."
                        )
                    if profile_record.get("contract_agreement_verified") is False:
                        notes.append(
                            "The executed Contract Agreement has not been verified in the system, "
                            "so nothing is cited from it."
                        )
                else:
                    notes.append(
                        "The project's order of priority does not place both sets of conditions; "
                        "contractual review is needed."
                    )
            except Exception:  # a stored profile that no longer validates
                notes.append("The project's order of priority could not be read; contractual review is needed.")
        else:
            notes.append(f"Contractual review is needed: {profile_problem}.")
        comment = " ".join(part for part in [evaluation.drafter_comment, *notes] if part)
        return evaluation.model_copy(
            update={
                "special_conditions": entries,
                "drafter_comment": comment,
                "legal_or_commercial_review_required": True,
            }
        )

    async def _load_records(
        self,
        org_id: str,
        project_id: str,
        *,
        clause_numbers: Optional[List[str]] = None,
        limit: int = 400,
    ) -> List[dict]:
        """Authorised, current clause rows of the project whose document may publish.

        ``clause_numbers`` asks for the cited numbers themselves, one query per
        number. Without it the first ``limit`` rows of the project were loaded
        and the cited numbers looked up among those, so in a project with more
        authorised clauses than the limit a clause that is in the contract was
        reported as not found.
        """
        base: Dict[str, Any] = {
            "org_id": org_id,
            "project_id": project_id,
            "is_current": True,
            "is_authorised_for_ai": True,
        }
        queries: List[Dict[str, Any]] = (
            [base]
            if clause_numbers is None
            else [{**base, "clause_no": number} for number in clause_numbers]
        )
        per_query = limit if clause_numbers is None else self.ROWS_PER_CITED_CLAUSE
        try:
            records: List[dict] = []
            for query in queries:
                cursor = self.db[self.COLLECTION].find(query).limit(per_query)
                records.extend([doc async for doc in cursor])
        except Exception as exc:
            logger.warning("clause check: record load failed: %s", exc)
            return []

        # A cover or contents line of a file whose structure is confirmed is
        # not a provision, whatever its authorisation flag says.
        records = [r for r in records if not r.get("excluded_from_ai")]

        # `is_authorised_for_ai` is a clause-level flag fixed at index time from
        # clause confidence; it is never revisited when the PARENT document's
        # authority later becomes adverse, and contract_clauses carries no
        # processing_status of its own. Resolve the canonical document through
        # the one shared retrieval filter - the sibling _clause_record_sources
        # path was already gated, and this checker must match it.
        from ..publication_policy import blocked_document_ids

        blocked = await blocked_document_ids(
            self.db, [record.get("document_id") for record in records]
        )
        if blocked:
            records = [r for r in records if str(r.get("document_id") or "") not in blocked]
        return records

    def _evaluate(
        self,
        evaluation: CitedClauseEvaluation,
        by_no: Dict[str, List[dict]],
        has_index: bool,
        issue_terms: set,
    ) -> CitedClauseEvaluation:
        normalized = normalize_cited_clause(evaluation.clause_number)
        if not has_index:
            return evaluation.model_copy(
                update={
                    "drafter_comment": (
                        "Contract is not clause-indexed for this project; "
                        "verify the clause manually or run clause indexing."
                    )
                }
            )
        matches = by_no.get(normalized or "", [])
        item_quote: Optional[str] = None
        cited_item = parent_and_item(normalized)
        if not matches and cited_item:
            parent, item = cited_item
            matches = by_no.get(parent, [])
            holder = next((m for m in matches if not _is_modifier(m)), matches[0] if matches else None)
            text = str((holder or {}).get("cleaned_text") or "")
            start = _item_start(text, item)
            if holder is not None and start is None:
                return evaluation.model_copy(
                    update={
                        "exists_in_contract": False,
                        "drafter_comment": (
                            f"Clause {parent} is in the project's clause index, but no item ({item}) was "
                            "found in its wording — confirm the reference before relying on it."
                        ),
                        "legal_or_commercial_review_required": True,
                    }
                )
            if start is not None:
                item_quote = text[start : start + 240]
        if not matches:
            return evaluation.model_copy(
                update={
                    "exists_in_contract": False,
                    "drafter_comment": (
                        f"Cited clause '{evaluation.clause_number}' was not found in the "
                        "project's clause index — confirm the reference before relying on it."
                    ),
                    "legal_or_commercial_review_required": True,
                }
            )

        # Base wording preference: GCC (or first record) provides the quote.
        base = next(
            (m for m in matches if not _is_modifier(m)),
            matches[0],
        )
        clause_text = str(base.get("cleaned_text") or "")
        clause_terms = _terms(clause_text, base.get("clause_title"))
        overlap = len(issue_terms & clause_terms)
        applicable: Optional[bool] = True if overlap >= self.APPLICABILITY_MIN_HITS else None

        modifiers = [m for m in matches if _is_modifier(m)]
        comment: Optional[str] = evaluation.drafter_comment
        if item_quote:
            comment = f"Read as an item of clause {base.get('clause_no')}."
        review_required = evaluation.legal_or_commercial_review_required
        if modifiers:
            modifier_types = sorted({_modifier_label(m) for m in modifiers})
            comment = f"{comment} " if item_quote else ""
            comment += (
                f"{'/'.join(modifier_types)} modifies clause "
                f"{base.get('clause_no')} — check the modified wording before citing the base clause."
            )
            review_required = True

        return evaluation.model_copy(
            update={
                "exists_in_contract": True,
                "clause_title": evaluation.clause_title or base.get("clause_title"),
                "quoted_text": evaluation.quoted_text or item_quote or (clause_text[:240] or None),
                "applicable_to_issue": applicable,
                "drafter_comment": comment,
                "legal_or_commercial_review_required": review_required,
            }
        )


__all__ = ["ClauseCheckingAgent", "normalize_cited_clause"]
