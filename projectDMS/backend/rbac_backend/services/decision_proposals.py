"""Potential Engineer's determinations noticed while a document is processed.

Owner's decision of 26 December 2026 ("Final Governance Decisions", section 4):
the system may identify a potential Engineer's determination during document
processing, and an authorised administrator confirms it.

A proposal is the system's remark that a letter reads like a determination.
It is not a classification and has no standing of any kind: nothing reads it
as evidence, as a finding or for AI reliance. It is confirmed only by a person
whose role may classify an Engineer's determination, who supplies the
particulars; confirming records the ordinary unverified classification
(``services/decision_documents.py``), whose source a different person must
still verify. A proposal can be dismissed with a reason and is kept either way.

The detector is deterministic and explains itself: every proposal carries the
phrases it matched, with the surrounding text. A letter that merely asks for,
awaits or disputes a determination is not proposed.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional
from uuid import uuid4

from .decision_documents import (
    DECISIONS,
    ENGINEERS_DETERMINATION,
    WITHDRAWN,
    DecisionConflict,
    DecisionDocumentService,
    DecisionNotFound,
    _plain,
    _text,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DETECTOR_VERSION",
    "PROPOSALS",
    "DecisionProposalService",
    "detect_potential_determination",
    "propose_from_processing",
]

PROPOSALS = "decision_document_proposals"
DETECTOR_VERSION = "determination_phrases.v1"

PROPOSED, CONFIRMED, DISMISSED = "proposed", "confirmed", "dismissed"

_CLAUSE = r"(?:sub-?\s*)?clause\s+\d+(?:\.\d+)*"

#: Wording by which a determination is issued. Each rule names itself.
_ISSUING = (
    ("issues_determination", re.compile(
        r"\b(?:i|we|the\s+engineer)\s+(?:hereby\s+)?(?:determine[sd]?|ha(?:s|ve)\s+determined)\s+(?:that|the|as)\b", re.I)),
    ("hereby_determined", re.compile(r"\b(?:is|are)\s+hereby\s+determined\b", re.I)),
    ("determination_under_clause", re.compile(
        rf"\bdetermination\s+(?:is\s+)?(?:made\s+|issued\s+|given\s+)?"
        rf"(?:under|pursuant\s+to|in\s+accordance\s+with|in\s+terms\s+of)\s+{_CLAUSE}", re.I)),
    ("notice_of_determination", re.compile(
        r"\bnotice\s+of\s+(?:the\s+)?(?:engineer['’]?s\s+)?determination\b", re.I)),
    ("engineers_determination_follows", re.compile(
        r"\b(?:the\s+)?engineer['’]?s\s+determination\s+(?:is|of|on|in\s+respect\s+of|regarding)\b", re.I)),
    ("my_determination", re.compile(r"\b(?:my|our)\s+(?:fair\s+)?determination\s+(?:is|of|on)\b", re.I)),
)

#: Rules that only name a determination. Beside wording that asks for, awaits
#: or disputes one, they say nothing about who issued it.
_MENTIONS = frozenset({"notice_of_determination", "engineers_determination_follows"})

#: A subject line that titles the letter as a determination.
_SUBJECT = re.compile(r"^\s*(?:(?:sub(?:ject)?|re)\s*[:\-]\s*)?(?:the\s+)?(?:engineer['’]?s\s+)?(?:fair\s+)?determination\b", re.I)

#: Wording of a letter that asks for, waits for or disputes a determination.
_NOT_ISSUING = re.compile(
    r"\b(?:request(?:s|ed|ing)?|requir(?:e|es|ed)|ask(?:s|ed)?|urge[sd]?|call(?:s|ed)?\s+upon)\b[^.]{0,80}\bdetermin"
    r"|\b(?:await(?:s|ed|ing)?|pending|in\s+the\s+absence\s+of|fail(?:ed|ure)\s+to\s+(?:make|issue|give))\b[^.]{0,60}\bdetermination\b"
    r"|\b(?:dissatisf(?:ied|action)|disagree(?:s|d)?|dispute[sd]?|object(?:s|ed)?\s+to|reject(?:s|ed)?)\b[^.]{0,60}\bdetermination\b"
    r"|\bnotice\s+of\s+dissatisfaction\b",
    re.I,
)

_CLAUSE_REF = re.compile(_CLAUSE, re.I)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _excerpt(text: str, start: int, end: int, margin: int = 90) -> str:
    return " ".join(text[max(0, start - margin): end + margin].split())


def detect_potential_determination(*, subject: Any, body: Any) -> Optional[Dict[str, Any]]:
    """Whether a letter reads like an Engineer's determination, with the reasons.

    Returns ``None`` unless the wording issues a determination. A subject line
    or a bare mention proposes only when nothing in the letter asks for, awaits
    or disputes one; issuing wording in the body proposes even beside such
    wording, because a determination commonly recites the request it answers.
    """
    title = str(subject or "")
    text = str(body or "")
    signals: List[Dict[str, str]] = []
    contested = bool(_NOT_ISSUING.search(f"{title}. {text}"))
    for rule, pattern in _ISSUING:
        if rule in _MENTIONS and contested:
            continue
        match = pattern.search(text)
        if match:
            signals.append({"rule": rule, "excerpt": _excerpt(text, match.start(), match.end())})
    if _SUBJECT.search(title) and not contested:
        signals.append({"rule": "subject_titles_determination", "excerpt": " ".join(title.split())[:200]})
    if not signals:
        return None
    clauses: List[str] = []
    for match in _CLAUSE_REF.finditer(f"{title} {text}"):
        reference = " ".join(match.group(0).split())
        if reference.lower() not in {item.lower() for item in clauses}:
            clauses.append(reference)
    return {"signals": signals[:6], "clause_references": clauses[:10], "detector": DETECTOR_VERSION}


async def propose_from_processing(
    db: Any, *, document_id: str, document_data: Mapping[str, Any], metadata: Any = None
) -> Optional[Dict[str, Any]]:
    """Record a proposal for a processed document that reads like a determination.

    One proposal per document, whatever became of it: a dismissed proposal is
    not raised again by reprocessing. Nothing is proposed for a contract
    upload, for content that may not be consumed, or for a document that
    already carries a classification.
    """
    from .contract_source import is_contract_upload
    from .evidence_graph_service import _document_body
    from .publication_policy import is_consumable

    org_id = str(document_data.get("organization_id") or "")
    project_id = str(document_data.get("project_id") or "")
    if not org_id or not project_id or is_contract_upload(document_data) or not is_consumable(document_data):
        return None
    found = detect_potential_determination(
        subject=getattr(metadata, "subject", None) or document_data.get("subject"),
        body=_document_body(dict(document_data), metadata),
    )
    if found is None:
        return None
    key = {"organization_id": org_id, "project_id": project_id}
    if await db[PROPOSALS].find_one({**key, "document_id": str(document_id)}):
        return None
    async for row in db[DECISIONS].find({**key, "document_id": str(document_id)}):
        if row.get("status") != WITHDRAWN:
            return None
    proposal = {
        "_id": uuid4().hex,
        "proposal_id": uuid4().hex,
        **key,
        "document_id": str(document_id),
        "kind": ENGINEERS_DETERMINATION,
        "status": PROPOSED,
        "origin": "system",
        **found,
        "proposed_at": _now(),
        "decided_by": None,
        "decided_at": None,
        "decision_id": None,
        "reason": None,
    }
    await db[PROPOSALS].insert_one(proposal)
    from .audit_event_service import AuditEventService

    await AuditEventService(db).emit(
        action="decision_document.proposed",
        actor_id=None,
        resource_type="decision_document_proposal",
        resource_id=proposal["proposal_id"],
        organization_id=org_id,
        project_id=project_id,
        metadata={"document_id": str(document_id), "detector": DETECTOR_VERSION,
                  "rules": [item["rule"] for item in found["signals"]]},
    )
    return _plain(proposal)


class DecisionProposalService:
    """Listing, confirming and dismissing proposals. Roles come from the decision service."""

    def __init__(self, decisions: DecisionDocumentService) -> None:
        self.decisions = decisions
        self.db = decisions.db

    async def _find(self, key: Dict[str, str], proposal_id: str) -> Dict[str, Any]:
        proposal = await self.db[PROPOSALS].find_one({**key, "proposal_id": str(proposal_id)})
        if not proposal:
            raise DecisionNotFound("No such proposal in this project")
        return proposal

    async def _close(self, proposal: Dict[str, Any], current_user: Any, status: str, reason: str,
                     decision_id: Optional[str]) -> Dict[str, Any]:
        update = {
            "status": status,
            "decided_by": str(getattr(current_user, "id", "") or ""),
            "decided_at": _now(),
            "decision_id": decision_id,
            "reason": reason,
        }
        await self.db[PROPOSALS].update_one({"_id": proposal["_id"]}, {"$set": update})
        proposal.update(update)
        from .audit_event_service import AuditEventService

        await AuditEventService(self.db).emit(
            action=f"decision_document.proposal_{status}",
            actor_id=getattr(current_user, "id", None),
            resource_type="decision_document_proposal",
            resource_id=proposal["proposal_id"],
            organization_id=proposal["organization_id"],
            project_id=proposal["project_id"],
            reason=reason,
            metadata={"document_id": proposal["document_id"], "decision_id": decision_id},
        )
        return _plain(proposal)

    async def list(self, current_user: Any, *, org_id: str, project_id: str,
                   include_decided: bool = False) -> List[Dict[str, Any]]:
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        rows: List[Dict[str, Any]] = []
        async for row in self.db[PROPOSALS].find({**key}):
            if include_decided or row.get("status") == PROPOSED:
                rows.append(_plain(row))
        return sorted(rows, key=lambda item: str(item.get("proposed_at")), reverse=True)

    async def confirm(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        proposal_id: str,
        issuing_authority: str,
        case_reference: str,
        parties: Any,
        decision_date: Any,
        reason: str,
        finality: Any = None,
        binding: Any = None,
    ) -> Dict[str, Any]:
        """An authorised administrator confirms; the document is classified, unverified."""
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        proposal = await self._find(key, proposal_id)
        if proposal.get("status") != PROPOSED:
            raise DecisionConflict(f"This proposal was already {proposal.get('status')}")
        record = await self.decisions.classify(
            current_user,
            org_id=org_id,
            project_id=project_id,
            document_id=str(proposal["document_id"]),
            kind=ENGINEERS_DETERMINATION,
            issuing_authority=issuing_authority,
            case_reference=case_reference,
            parties=parties,
            decision_date=decision_date,
            reason=reason,
            finality=finality,
            binding=binding,
        )
        closed = await self._close(proposal, current_user, CONFIRMED, str(reason).strip(), record["decision_id"])
        return {"proposal": closed, "decision": record}

    async def dismiss(self, current_user: Any, *, org_id: str, project_id: str, proposal_id: str,
                      reason: str) -> Dict[str, Any]:
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        proposal = await self._find(key, proposal_id)
        await self.decisions._require_role(current_user, key, ENGINEERS_DETERMINATION, "dismiss a proposal for")
        if proposal.get("status") != PROPOSED:
            raise DecisionConflict(f"This proposal was already {proposal.get('status')}")
        why = _text(reason, "Say why this is not an Engineer's determination (at least 10 characters)", 10)
        return await self._close(proposal, current_user, DISMISSED, why, None)
