"""The three readings of the register, computed when a record is read.

Nothing here is stored. A development is labelled from where it came from
(``origin``), how far people have checked it (``review_state``) and whether
its source still stands, and each view is a filter over those labels:

``live_working``    every active development, the moment it is recorded,
                    including unreviewed proposals of a rule or an AI model.
                    Each carries its label, so an unreviewed suggestion is
                    never read as checked.
``reviewed``        developments one authorised person has compared with the
                    source (or two), resting on a statement with a page
                    citation, whose source has not changed since.
``evidence_grade``  developments a second, different person has verified,
                    resting on a statement that is itself reviewed, cited to
                    page and span of the current revision, with no open flag.

An event appears in a view when at least one of its developments does, and is
then shown with those developments only.

Reviewed and verified say that the record matches the document. Neither says
that what the document states is true: a party's position stays that party's
position in every view (``evidence_standing`` gives the vocabulary).
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional

from ...models.event_register import Origin, RecordState, ReviewState
from ..evidence_standing import Standing

__all__ = [
    "EVIDENCE_GRADE",
    "LIVE_WORKING",
    "REVIEWED",
    "VIEWS",
    "development_label",
    "in_view",
    "select",
]

LIVE_WORKING, REVIEWED, EVIDENCE_GRADE = "live_working", "reviewed", "evidence_grade"
VIEWS: FrozenSet[str] = frozenset({LIVE_WORKING, REVIEWED, EVIDENCE_GRADE})

_CHECKED = frozenset({ReviewState.REVIEWED.value, ReviewState.VERIFIED.value})
#: Flags that keep a development out of the evidence-grade view while open.
_BLOCKING_FLAGS = frozenset(
    {"page_needs_review", "ambiguous_date", "conflicting_date", "legacy_metadata_only", "possible_duplicate"}
)


def _value(raw: Any) -> str:
    return str(getattr(raw, "value", raw) or "")


def _cited(record: Optional[Mapping[str, Any]]) -> bool:
    citation = (record or {}).get("citation") or {}
    return bool(citation.get("document_id") and citation.get("page_number") and citation.get("end", 0) > citation.get("start", 0))


def development_label(
    development: Mapping[str, Any],
    assertion: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """What a development is, for a reader. Computed, never stored, never chosen."""
    origin = _value(development.get("origin"))
    review = _value(development.get("review_state")) or ReviewState.UNREVIEWED.value
    state = _value(development.get("state")) or RecordState.ACTIVE.value
    reviewer = str(development.get("reviewed_by") or "")
    verifier = str(development.get("verified_by") or "")
    second_person = bool(review == ReviewState.VERIFIED.value and verifier and reviewer and verifier != reviewer)

    if review == ReviewState.REJECTED.value:
        standing, label = Standing.HUMAN_GENERATED_ASSESSMENT, "Rejected on review"
    elif second_person:
        standing, label = Standing.REVIEWER_APPROVED_ASSESSMENT, "Verified against the source by a second person"
    elif review in _CHECKED:
        standing, label = Standing.HUMAN_GENERATED_ASSESSMENT, "Reviewed against the source by one person"
    elif origin == Origin.PERSON.value:
        standing, label = Standing.HUMAN_GENERATED_ASSESSMENT, "Entered by a person, not reviewed"
    else:
        source = "AI model" if origin == Origin.AI_MODEL.value else "rule"
        standing, label = Standing.AI_GENERATED_ASSESSMENT, f"Unreviewed suggestion ({source})"

    source_current = state == RecordState.ACTIVE.value and _value((assertion or {}).get("state") or "active") == "active"
    flags = sorted(set(development.get("review_flags") or []) | set((assertion or {}).get("review_flags") or []))
    return {
        "standing": standing.value,
        "label": label,
        "origin": origin,
        "review_state": review,
        "unreviewed": review == ReviewState.UNREVIEWED.value,
        "second_person_verified": second_person,
        "page_cited": _cited(assertion) or _cited(development),
        "source_current": source_current,
        "open_flags": flags,
        # Whose statement it is. Review never changes this.
        "statement_of": dict(development.get("asserted_by") or {}),
        "is_party_position": _value((assertion or {}).get("kind")) == "position",
    }


def in_view(
    view: str,
    development: Mapping[str, Any],
    assertion: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Whether one development belongs in a view."""
    if view not in VIEWS:
        raise ValueError(f"Unknown view '{view}'")
    state = _value(development.get("state")) or RecordState.ACTIVE.value
    review = _value(development.get("review_state")) or ReviewState.UNREVIEWED.value
    if view == LIVE_WORKING:
        # Stale entries stay visible and labelled; rejected and replaced ones leave.
        return state in {RecordState.ACTIVE.value, RecordState.STALE.value} and review != ReviewState.REJECTED.value
    label = development_label(development, assertion)
    if not (label["source_current"] and label["page_cited"] and review in _CHECKED):
        return False
    if view == REVIEWED:
        return True
    assertion_checked = _value((assertion or {}).get("review_state")) in _CHECKED
    return bool(
        label["second_person_verified"]
        and assertion is not None
        and assertion_checked
        and not (_BLOCKING_FLAGS & set(label["open_flags"]))
    )


def select(
    view: str,
    developments: Iterable[Mapping[str, Any]],
    assertions: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """The developments of a view, each with its label, in date order (undated last)."""
    by_id = assertions or {}
    rows: List[Dict[str, Any]] = []
    for development in developments:
        assertion = by_id.get(str(development.get("assertion_id") or ""))
        if in_view(view, development, assertion):
            rows.append({**dict(development), "label": development_label(development, assertion)})
    rows.sort(key=lambda row: (row.get("development_date") is None, str(row.get("development_date") or ""),
                               str(row.get("recorded_at") or ""), str(row.get("development_id") or "")))
    return rows
