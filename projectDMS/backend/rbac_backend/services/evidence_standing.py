"""The standing of a statement or relationship: what kind of thing it is.

Owner's rule (26 Dec 2026): users can verify evidence and correct its
extraction, but cannot manufacture factual or adjudicated status through
manual selection. So standing is never a field a person sets. It is worked out
from how a record came to exist: which pipeline wrote it, whether an extraction
produced it, who created it and who decided it.

Seven kinds are kept apart. A relationship in the evidence register that a
person made or approved is an *assessment* attributed to that person; approval
by a second person records that the assessment was reviewed, not that anything
is established. Only a verified award, judgment or order produces a finding.

This module is pure: it reads records and returns a classification. It writes
nothing, so existing relationships and their approval history are untouched.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional

__all__ = [
    "ASSESSMENT_FLAG",
    "ASSESSMENT_RELATIONS",
    "ASSESSMENT_STANDINGS",
    "HAND_ENTERED",
    "RETIRED_RELATIONS_FOR_NEW_LINKS",
    "Standing",
    "classify_link",
    "is_assessment",
    "may_support_a_fact",
]


class Standing(str, Enum):
    ORIGINAL_DOCUMENTARY_EVIDENCE = "original_documentary_evidence"
    AI_GENERATED_ASSESSMENT = "ai_generated_assessment"
    HUMAN_GENERATED_ASSESSMENT = "human_generated_assessment"
    REVIEWER_APPROVED_ASSESSMENT = "reviewer_approved_assessment"
    ENGINEERS_DETERMINATION = "engineers_determination"
    PARTY_ADMISSION = "party_admission"
    TRIBUNAL_OR_COURT_FINDING = "tribunal_or_court_finding"


#: Kinds that are somebody's (or the system's) reading, never an established fact.
ASSESSMENT_STANDINGS = frozenset(
    {
        Standing.AI_GENERATED_ASSESSMENT,
        Standing.HUMAN_GENERATED_ASSESSMENT,
        Standing.REVIEWER_APPROVED_ASSESSMENT,
    }
)

#: Quality flag a consumer sets on a source that is an assessment.
ASSESSMENT_FLAG = "assessment_not_established"

#: What a value a person typed into a project register is: that person's reading.
#: A date, amount or status in a register is established by its document only.
HAND_ENTERED: Mapping[str, Any] = {
    "standing": Standing.HUMAN_GENERATED_ASSESSMENT.value,
    "quality_flags": [ASSESSMENT_FLAG],
}

#: Relationship types that state a conclusion about cause, support, default or
#: effect. Whoever verifies one is agreeing with a reading, not checking that a
#: reference appears in a document. Every other type records what a document
#: itself says (it refers to, replies to, cites, was issued through).
ASSESSMENT_RELATIONS = frozenset(
    {
        "supports_claim",
        "rebuts_claim",
        "records_default",
        "causes_delay",
        "causes_variation",
        "clarifies_scope",
        "supports_measurement",
        "affects",
        "supersedes",
        "indicates_potential_cause_of_delay",
        "indicates_potential_cause_of_variation",
        "indicates_potential_breach",
    }
)

#: Owner's decision of 26 Dec 2026: these three are no longer used for a new
#: relationship; the neutral wording on the right replaces each. Relationships
#: already stored keep their original type, history and approvals, and are read
#: as attributed assessments.
RETIRED_RELATIONS_FOR_NEW_LINKS = {
    "causes_delay": "indicates_potential_cause_of_delay",
    "causes_variation": "indicates_potential_cause_of_variation",
    "records_default": "indicates_potential_breach",
}

_DECIDED = frozenset({"user_verified", "approved"})

_LABELS = {
    Standing.ORIGINAL_DOCUMENTARY_EVIDENCE: "Documentary reference",
    Standing.AI_GENERATED_ASSESSMENT: "System-generated assessment, not reviewed",
    Standing.HUMAN_GENERATED_ASSESSMENT: "Assessment by a named person",
    Standing.REVIEWER_APPROVED_ASSESSMENT: "Assessment reviewed by a second person",
    Standing.ENGINEERS_DETERMINATION: "Engineer's determination",
    Standing.PARTY_ADMISSION: "Party admission",
    Standing.TRIBUNAL_OR_COURT_FINDING: "Tribunal or court finding",
}

_RELIANCE = {
    Standing.ORIGINAL_DOCUMENTARY_EVIDENCE: "document",
    Standing.AI_GENERATED_ASSESSMENT: "not_until_reviewed",
    Standing.HUMAN_GENERATED_ASSESSMENT: "assist_only",
    Standing.REVIEWER_APPROVED_ASSESSMENT: "assist_only",
    Standing.ENGINEERS_DETERMINATION: "party_position",
    Standing.PARTY_ADMISSION: "party_position",
    Standing.TRIBUNAL_OR_COURT_FINDING: "adjudicated",
}


def _value(raw: Any) -> str:
    return str(getattr(raw, "value", raw) or "")


def is_assessment(standing: Any) -> bool:
    value = _value(standing.get("standing") if isinstance(standing, Mapping) else standing)
    return value in {item.value for item in ASSESSMENT_STANDINGS}


def _origin(first: Mapping[str, Any]) -> str:
    if first.get("ai_extraction_id"):
        return "ai_extraction"
    if (first.get("metadata") or {}).get("backfilled"):
        # Written by the register backfill with status "user_verified" although
        # no person verified it. The stored status is left as it is; the
        # standing says what actually happened.
        return "system_backfill"
    if _value(first.get("status")) == "ai_suggested" and not first.get("created_by"):
        return "system"
    return "person" if first.get("created_by") else "system"


def may_support_a_fact(allowed_use: Optional[str], metadata: Optional[Mapping[str, Any]]) -> bool:
    """Whether a drafting source may back a statement of fact.

    What a party said earlier, and what somebody typed into a register, can be
    referred to as such. Neither proves that it is so.
    """
    return allowed_use != "history_only" and ASSESSMENT_FLAG not in ((metadata or {}).get("quality_flags") or [])


def classify_link(
    link: Mapping[str, Any],
    history: Optional[Iterable[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Standing of one evidence register relationship.

    `history` is every revision of the link group; without it only the latest
    revision is known and nothing is counted as reviewed.
    """
    revisions: List[Mapping[str, Any]] = sorted(
        list(history or [link]) or [link], key=lambda row: int(row.get("revision") or 0)
    )
    first = revisions[0]
    latest = revisions[-1]
    origin = _origin(first)
    creator = str(first.get("created_by") or "") if origin == "person" else ""
    # People who verified or approved after the relationship existed. The
    # creating revision never counts as a review of itself, whatever status it
    # was created with.
    deciders: List[str] = []
    for row in revisions[1:]:
        actor = str(row.get("created_by") or "")
        if actor and _value(row.get("status")) in _DECIDED and actor not in deciders:
            deciders.append(actor)
    decided_now = _value(latest.get("status")) in _DECIDED
    independent = [actor for actor in deciders if actor != creator]
    reviewed_by = independent[-1] if (decided_now and independent) else None
    assessed_by = creator or (deciders[0] if deciders else None)

    relation = _value(link.get("relation_type"))
    if relation in ASSESSMENT_RELATIONS:
        if origin == "person":
            standing = (
                Standing.REVIEWER_APPROVED_ASSESSMENT if reviewed_by else Standing.HUMAN_GENERATED_ASSESSMENT
            )
        elif reviewed_by:
            # A person adopted a system-generated assessment. One person makes
            # it theirs; a second, different person makes it reviewed.
            if len(independent) >= 2:
                standing = Standing.REVIEWER_APPROVED_ASSESSMENT
                assessed_by = independent[0]
            else:
                standing = Standing.HUMAN_GENERATED_ASSESSMENT
                assessed_by, reviewed_by = independent[0], None
        else:
            standing = Standing.AI_GENERATED_ASSESSMENT
    else:
        # A reference a document makes. A person (creating it or verifying the
        # extraction) confirms it is in the source; until then it is only what
        # the system read.
        confirmed = origin == "person" or bool(decided_now and deciders)
        standing = Standing.ORIGINAL_DOCUMENTARY_EVIDENCE if confirmed else Standing.AI_GENERATED_ASSESSMENT

    return {
        "standing": standing.value,
        "label": _LABELS[standing],
        "origin": origin,
        "assessed_by": assessed_by,
        "reviewed_by": reviewed_by,
        "reviewed": bool(reviewed_by),
        "established": False,
        "ai_reliance": _RELIANCE[standing],
    }
