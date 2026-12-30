"""Passages read from a decision document, and the findings among them.

Owner's decisions of 26 December 2026. A definitive finding comes only from a
verified source document (an Engineer's determination, a binding settlement,
an arbitral award, a court judgment or order). It is attributed to the
authority that issued it and carries its contractual basis, its legal status
and the place in the source it was read from. Nobody marks a party's assertion
as established: a finding exists only as a passage of such a document.

What a decision document says is not all of one kind. Each passage is recorded
as exactly one of:

* ``party_submission``   what a party argued, as the decision recites it;
* ``observation``        a remark of the authority that decides nothing;
* ``reasoning``          why the authority decided as it did;
* ``finding``            what the authority found;
* ``operative_decision`` what the authority ordered, awarded or determined.

Only the last two are findings. A recited submission stays that party's
position, whoever recites it.

A passage is recorded by a person, or proposed by the system and then confirmed
by a person; either way it is ``recorded_unverified`` until a **different**
person, with the role that may classify that kind of decision, verifies it
against the source. Correcting a passage makes a new revision and puts it back
to unverified. Nothing is deleted.

Standing is computed when a passage is read, never stored and never set by a
person: see ``standing``. A passage may be relied on only while the decision's
source is verified and the decision is not stayed, set aside or superseded,
and the passage itself is verified.

A passage can be linked to what it concerns: an authorised contract clause, a
document, a claim, a chronology event, a project event, or a Key Reply Point
of a letter. A link is a reference. It changes nothing in the record it points
to: linking a finding to a claim does not change the claim's status.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence
from uuid import uuid4

from ..core.permissions import Permissions
from .decision_documents import (
    BINDING_SETTLEMENT,
    DECISIONS,
    ENGINEERS_DETERMINATION,
    IN_FORCE,
    KIND_LABELS,
    NOT_STATED,
    WITHDRAWN,
    DecisionConflict,
    DecisionDocumentService,
    DecisionError,
    DecisionForbidden,
    DecisionNotFound,
    _plain,
    _text,
    publish_adjudication,
    reliance_eligible,
)

__all__ = [
    "FINDINGS",
    "FINDING_HISTORY",
    "FINDING_PASSAGES",
    "LINK_TARGETS",
    "OUTCOMES",
    "PASSAGE_KINDS",
    "DecisionFindingService",
    "standing",
]

FINDINGS = "decision_findings"
FINDING_HISTORY = "decision_finding_history"

PARTY_SUBMISSION = "party_submission"
OBSERVATION = "observation"
REASONING = "reasoning"
FINDING = "finding"
OPERATIVE_DECISION = "operative_decision"

PASSAGE_KINDS: Dict[str, str] = {
    PARTY_SUBMISSION: "Party submission",
    OBSERVATION: "Observation",
    REASONING: "Reasoning",
    FINDING: "Finding",
    OPERATIVE_DECISION: "Operative decision",
}
#: The passages that are findings of the issuing authority.
FINDING_PASSAGES: FrozenSet[str] = frozenset({FINDING, OPERATIVE_DECISION})

#: What the authority did with the point, in its own terms. Never a word about
#: who is right beyond what the decision says.
OUTCOMES: FrozenSet[str] = frozenset(
    {"allowed", "partly_allowed", "rejected", "declared", "directed", "recorded_as_agreed", "left_undecided", NOT_STATED}
)

RECORDED = "recorded_unverified"
VERIFIED = "verified"
REJECTED = "rejected"

ORIGIN_PERSON, ORIGIN_SYSTEM = "person", "system_proposal"

CLAUSE, DOCUMENT, CLAIM = "contract_clause", "document", "claim"
CHRONOLOGY_EVENT, PROJECT_EVENT, KEY_REPLY_POINT = "chronology_event", "project_event", "key_reply_point"
# Records of the Master Contractual Event Register. A link says the decision refers to
# the record; it gives the event, the development or the party's statement no standing.
REGISTER_EVENT, EVENT_DEVELOPMENT, LETTER_STATEMENT = "register_event", "event_development", "letter_statement"
_REGISTER_TARGETS = (REGISTER_EVENT, EVENT_DEVELOPMENT, LETTER_STATEMENT)
LINK_TARGETS: Dict[str, str] = {
    CLAUSE: "Contractual provision",
    DOCUMENT: "Correspondence or document",
    CLAIM: "Claim",
    CHRONOLOGY_EVENT: "Chronology event",
    PROJECT_EVENT: "Project event",
    KEY_REPLY_POINT: "Key Reply Point",
    REGISTER_EVENT: "Event of the register",
    EVENT_DEVELOPMENT: "Development of an event",
    LETTER_STATEMENT: "Statement of a letter",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(text: str) -> str:
    return hashlib.sha256(" ".join(str(text).split()).encode("utf-8", errors="ignore")).hexdigest()


def standing(passage: Mapping[str, Any], decision: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """What a passage is, for a reader. Computed, never stored, never chosen.

    ``kind`` uses the standing vocabulary of ``evidence_standing``. A recited
    submission is the party's position. An observation or reasoning is the
    authority's own text but decides nothing. A finding or operative decision
    is the authority's finding once the passage is verified; before that it is
    an unverified reading of the document.
    """
    decision = decision or {}
    decision_kind = str(decision.get("kind") or "")
    passage_kind = str(passage.get("passage_kind") or "")
    verified = passage.get("status") == VERIFIED
    is_finding = passage_kind in FINDING_PASSAGES
    if passage_kind == PARTY_SUBMISSION:
        kind, label = "party_position", "Party's submission, as recited in the decision"
    elif not is_finding:
        kind, label = "authority_remark", f"{PASSAGE_KINDS.get(passage_kind, 'Passage')} of the issuing authority; decides nothing"
    elif not verified:
        kind, label = "unverified_reading", "Reading of the decision, not yet verified against the source"
    elif decision_kind == ENGINEERS_DETERMINATION:
        kind, label = "engineers_determination", "Engineer's determination"
    elif decision_kind == BINDING_SETTLEMENT:
        kind, label = "binding_settlement", "Term of a binding settlement between the parties"
    else:
        kind, label = "tribunal_or_court_finding", "Tribunal or court finding"
    decision_ok = reliance_eligible(decision)
    legal_status = str(decision.get("legal_status") or IN_FORCE)
    cautions: List[str] = []
    if decision.get("finality") == "interim":
        cautions.append("interim_decision")
    if decision.get("binding") == "non_binding":
        cautions.append("non_binding_decision")
    if legal_status in {"under_challenge", "modified"}:
        cautions.append(legal_status)
    return {
        "kind": kind,
        "label": label,
        "is_finding": bool(is_finding and verified),
        "attributed_to": passage.get("attributed_to") or decision.get("issuing_authority"),
        "decision_kind": decision_kind,
        "decision_kind_label": KIND_LABELS.get(decision_kind, decision_kind),
        "legal_status": legal_status,
        "finality": decision.get("finality", NOT_STATED),
        "binding": decision.get("binding", NOT_STATED),
        "source_verified": decision.get("status") == "source_verified",
        "passage_verified": bool(verified),
        # A finding may be relied on only while every condition holds at once.
        "ai_reliance": bool(is_finding and verified and decision_ok),
        "cautions": cautions,
    }


class DecisionFindingService:
    """Recording, verifying, correcting and linking passages of a decision."""

    def __init__(self, decisions: DecisionDocumentService) -> None:
        self.decisions = decisions
        self.db = decisions.db

    # ------------------------------------------------------------------ #
    async def _decision(self, key: Dict[str, str], decision_id: str) -> Dict[str, Any]:
        return await self.decisions._find(key, decision_id)

    async def _find(self, key: Dict[str, str], finding_id: str) -> Dict[str, Any]:
        record = await self.db[FINDINGS].find_one({**key, "finding_id": str(finding_id)})
        if not record:
            raise DecisionNotFound("No such passage in this project")
        return record

    async def _history(self, record: Mapping[str, Any], action: str, current_user: Any,
                       reason: Optional[str], detail: Optional[Dict[str, Any]] = None) -> None:
        actor = str(getattr(current_user, "id", "") or "") or None
        await self.db[FINDING_HISTORY].insert_one({
            "_id": uuid4().hex,
            "finding_id": record["finding_id"],
            "decision_id": record["decision_id"],
            "organization_id": record["organization_id"],
            "project_id": record["project_id"],
            "action": action,
            "actor_id": actor,
            "reason": reason,
            "detail": detail or {},
            "revision": record.get("revision"),
            "status": record.get("status"),
            "at": _now(),
        })
        from .audit_event_service import AuditEventService

        await AuditEventService(self.db).emit(
            action=f"decision_finding.{action}",
            actor_id=actor,
            resource_type="decision_finding",
            resource_id=record["finding_id"],
            organization_id=record["organization_id"],
            project_id=record["project_id"],
            reason=reason,
            metadata={"decision_id": record["decision_id"], "revision": record.get("revision"), **(detail or {})},
        )

    def _view(self, record: Mapping[str, Any], decision: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        out = _plain(dict(record))
        out["passage_kind_label"] = PASSAGE_KINDS.get(str(record.get("passage_kind")), str(record.get("passage_kind")))
        out["standing"] = standing(record, decision)
        return out

    @staticmethod
    def _content(
        *, passage_kind: Any, text: Any, page_start: Any, page_end: Any, paragraph: Any, summary: Any,
        outcome: Any, outcome_detail: Any, attributed_to: Any, decision: Mapping[str, Any],
    ) -> Dict[str, Any]:
        kind = str(passage_kind or "").strip().lower()
        if kind not in PASSAGE_KINDS:
            raise DecisionError("Say what kind of passage this is: " + ", ".join(sorted(PASSAGE_KINDS)))
        wording = _text(text, "Give the passage in the decision's own words (at least 10 characters)", 10)
        try:
            first = int(page_start)
            last = int(page_end if page_end not in (None, "") else page_start)
        except (TypeError, ValueError) as exc:
            raise DecisionError("Give the page of the decision the passage is on") from exc
        if first < 1 or last < first:
            raise DecisionError("Give the page of the decision the passage is on")
        chosen = str(outcome or NOT_STATED).strip().lower()
        if chosen not in OUTCOMES:
            raise DecisionError("Say what the authority did with the point: " + ", ".join(sorted(OUTCOMES)))
        if kind not in FINDING_PASSAGES and chosen != NOT_STATED:
            raise DecisionError("Only a finding or an operative decision has an outcome")
        who = str(attributed_to or "").strip()
        if kind == PARTY_SUBMISSION:
            parties = [str(item) for item in decision.get("parties") or []]
            if who not in parties:
                raise DecisionError("Name the party whose submission this is: " + "; ".join(parties))
        else:
            # Anything else in the document is the issuing authority's own text.
            who = str(decision.get("issuing_authority") or "")
        return {
            "passage_kind": kind,
            "text": wording,
            "text_sha256": _digest(wording),
            "page_start": first,
            "page_end": last,
            "paragraph": str(paragraph or "").strip() or None,
            "summary": str(summary or "").strip() or None,
            "outcome": chosen,
            "outcome_detail": str(outcome_detail or "").strip() or None,
            "attributed_to": who,
        }

    # ------------------------------------------------------------------ #
    async def record(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        decision_id: str,
        passage_kind: str,
        text: str,
        page_start: Any,
        page_end: Any = None,
        paragraph: Any = None,
        summary: Any = None,
        outcome: Any = NOT_STATED,
        outcome_detail: Any = None,
        attributed_to: Any = None,
        origin: str = ORIGIN_PERSON,
        proposal: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record one passage of a decision whose source is verified. It starts unverified."""
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        decision = await self._decision(key, decision_id)
        await self.decisions._require_role(current_user, key, str(decision["kind"]), "record a passage of")
        if decision.get("status") == WITHDRAWN:
            raise DecisionConflict("This classification was withdrawn")
        if decision.get("status") != "source_verified":
            raise DecisionConflict("The source of this decision must be verified before its passages are recorded")
        content = self._content(
            passage_kind=passage_kind, text=text, page_start=page_start, page_end=page_end, paragraph=paragraph,
            summary=summary, outcome=outcome, outcome_detail=outcome_detail, attributed_to=attributed_to,
            decision=decision,
        )
        async for other in self.db[FINDINGS].find({**key, "decision_id": decision["decision_id"]}):
            if other.get("status") != WITHDRAWN and other.get("text_sha256") == content["text_sha256"]:
                raise DecisionConflict("This passage is already recorded for this decision")
        now = _now()
        record: Dict[str, Any] = {
            "_id": uuid4().hex,
            "finding_id": uuid4().hex,
            **key,
            "decision_id": decision["decision_id"],
            "document_id": decision["document_id"],
            "document_sha256": decision.get("document_sha256"),
            **content,
            "revision": 1,
            "status": RECORDED,
            "origin": origin if origin in (ORIGIN_PERSON, ORIGIN_SYSTEM) else ORIGIN_PERSON,
            "proposal": dict(proposal) if proposal else None,
            "recorded_by": str(getattr(current_user, "id", "") or ""),
            "recorded_at": now,
            "verification": None,
            "links": [],
            "updated_at": now,
        }
        await self.db[FINDINGS].insert_one(record)
        await self._history(record, "recorded", current_user, None, {"passage_kind": content["passage_kind"]})
        return self._view(record, decision)

    async def candidates(self, current_user: Any, *, org_id: str, project_id: str, decision_id: str,
                         selection: Any) -> Dict[str, Any]:
        """Passages the system noticed in a verified decision, for a person to read and record.

        Nothing is stored and a candidate has no standing. The text comes from
        the document's canonical page evidence, read with the caller's own
        access to the document. Passages already recorded are left out.
        """
        from .canonical_evidence_service import EVIDENCE_PUBLISHED, get_document_canonical_evidence
        from .decision_passage_proposals import DETECTOR_VERSION, extract_candidates

        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        decision = await self._decision(key, decision_id)
        await self.decisions._require_role(current_user, key, str(decision["kind"]), "read proposals for")
        if decision.get("status") != "source_verified":
            raise DecisionConflict("The source of this decision must be verified before its passages are proposed")
        evidence = await get_document_canonical_evidence(
            self.db, str(decision["document_id"]), current_user=current_user, selection=selection,
            policy=self.decisions.policy_service,
        )
        out: Dict[str, Any] = {"decision_id": decision["decision_id"], "document_id": decision["document_id"],
                               "detector": DETECTOR_VERSION, "candidates": [], "unavailable": None}
        if evidence.status != EVIDENCE_PUBLISHED or not evidence.pages:
            out["unavailable"] = ("The page text of this document is not available to read "
                                  f"(evidence {evidence.status}). Record passages from the document itself.")
            return out
        held = {
            str(row.get("text_sha256"))
            async for row in self.db[FINDINGS].find({**key, "decision_id": decision["decision_id"]})
            if row.get("status") != WITHDRAWN
        }
        pages = [(page.page_number, evidence.page_text(page.page_number)) for page in evidence.pages
                 if not page.text_withheld]
        out["candidates"] = [item for item in extract_candidates(pages) if _digest(item["text"]) not in held]
        out["canonical_revision"] = evidence.canonical_revision
        return out

    async def verify(self, current_user: Any, *, org_id: str, project_id: str, finding_id: str,
                     note: str) -> Dict[str, Any]:
        """A different person confirms the passage says this, on that page, and is of this kind."""
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        record = await self._find(key, finding_id)
        decision = await self._decision(key, record["decision_id"])
        role = await self.decisions._require_role(current_user, key, str(decision["kind"]), "verify a passage of")
        if record.get("status") == WITHDRAWN:
            raise DecisionConflict("This passage was withdrawn")
        if record.get("status") == VERIFIED:
            raise DecisionConflict("This passage is already verified")
        if decision.get("status") != "source_verified":
            raise DecisionConflict("The source of this decision is not verified")
        actor = str(getattr(current_user, "id", "") or "")
        if not actor or actor in {str(record.get("recorded_by") or ""), str(record.get("corrected_by") or "")}:
            raise DecisionForbidden(
                "A passage must be verified by a different person from the one who recorded or last corrected it"
            )
        why = _text(note, "Say what was compared with the source (at least 10 characters)", 10)
        now = _now()
        update = {
            "status": VERIFIED,
            "verification": {"verified_by": actor, "verified_by_role": role, "verified_at": now, "note": why,
                             "revision": record.get("revision")},
            "updated_at": now,
        }
        await self.db[FINDINGS].update_one({"_id": record["_id"]}, {"$set": update})
        record.update(update)
        await self._history(record, "verified", current_user, why)
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record, decision)

    async def reject(self, current_user: Any, *, org_id: str, project_id: str, finding_id: str,
                     reason: str) -> Dict[str, Any]:
        """The passage does not say this, or is not of this kind. Kept, never relied on."""
        return await self._close(current_user, org_id, project_id, finding_id, REJECTED, reason,
                                 "reject a passage of", "Say what is wrong with the passage (at least 10 characters)")

    async def withdraw(self, current_user: Any, *, org_id: str, project_id: str, finding_id: str,
                       reason: str) -> Dict[str, Any]:
        """Take a passage back. The record and its history are kept."""
        return await self._close(current_user, org_id, project_id, finding_id, WITHDRAWN, reason,
                                 "withdraw a passage of", "Say why the passage is withdrawn (at least 10 characters)")

    async def _close(self, current_user: Any, org_id: str, project_id: str, finding_id: str, status: str,
                     reason: str, what: str, ask: str) -> Dict[str, Any]:
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        record = await self._find(key, finding_id)
        decision = await self._decision(key, record["decision_id"])
        await self.decisions._require_role(current_user, key, str(decision["kind"]), what)
        if record.get("status") in {WITHDRAWN, status}:
            raise DecisionConflict(f"This passage is already {record.get('status')}")
        why = _text(reason, ask, 10)
        update = {"status": status, "verification": None, "closed_by": str(getattr(current_user, "id", "") or ""),
                  "closed_at": _now(), "updated_at": _now()}
        await self.db[FINDINGS].update_one({"_id": record["_id"]}, {"$set": update})
        record.update(update)
        await self._history(record, status, current_user, why)
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record, decision)

    async def correct(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        finding_id: str,
        reason: str,
        **changes: Any,
    ) -> Dict[str, Any]:
        """Correct what was read. A new revision, unverified again; the old one stays in the history."""
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        record = await self._find(key, finding_id)
        decision = await self._decision(key, record["decision_id"])
        await self.decisions._require_role(current_user, key, str(decision["kind"]), "correct a passage of")
        if record.get("status") == WITHDRAWN:
            raise DecisionConflict("This passage was withdrawn")
        why = _text(reason, "Say what was wrong and how the source shows it (at least 10 characters)", 10)
        fields = ("passage_kind", "text", "page_start", "page_end", "paragraph", "summary", "outcome",
                  "outcome_detail", "attributed_to")
        merged = {name: (changes[name] if changes.get(name) is not None else record.get(name)) for name in fields}
        if changes.get("passage_kind") and changes["passage_kind"] not in FINDING_PASSAGES and changes.get("outcome") is None:
            merged["outcome"] = NOT_STATED
        if changes.get("page_start") is not None and changes.get("page_end") is None:
            # A passage moved to another page ends there unless the correction says otherwise.
            if int(merged["page_end"] or 0) < int(changes["page_start"]) or record.get("page_end") == record.get("page_start"):
                merged["page_end"] = changes["page_start"]
        content = self._content(**merged, decision=decision)
        before = {name: record.get(name) for name in content}
        if content == before:
            raise DecisionConflict("Nothing in the passage would change")
        now = _now()
        update = {**content, "revision": int(record.get("revision") or 1) + 1, "status": RECORDED,
                  "verification": None, "corrected_by": str(getattr(current_user, "id", "") or ""),
                  "corrected_at": now, "updated_at": now}
        await self.db[FINDINGS].update_one({"_id": record["_id"]}, {"$set": update})
        record.update(update)
        await self._history(record, "corrected", current_user, why, {"before": _plain(before), "after": _plain(content)})
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record, decision)

    # ------------------------------------------------------------------ #
    async def _target(self, key: Dict[str, str], target_type: str, target_id: str,
                      index: Optional[int]) -> Dict[str, Any]:
        """The record a link points to, read in this project only. One answer for absent and elsewhere."""
        from bson import ObjectId

        wanted = str(target_id or "").strip()
        ids: List[Any] = [wanted]
        try:
            ids.append(ObjectId(wanted))
        except Exception:
            pass

        def here(row: Optional[Mapping[str, Any]], org: str = "organization_id") -> bool:
            return row is not None and str(row.get(org) or "") == key["organization_id"] and \
                str(row.get("project_id") or "") == key["project_id"]

        async def by_id(collection: str) -> Optional[Dict[str, Any]]:
            for candidate in ids:
                row = await self.db[collection].find_one({"_id": candidate})
                if row:
                    return row
            return None

        missing = DecisionNotFound(f"{LINK_TARGETS[target_type]} {wanted} is not held for this project")
        if target_type in _REGISTER_TARGETS:
            return await self._register_target(key, target_type, wanted, missing)
        if target_type == CLAUSE:
            row = await self.db.contract_clauses.find_one({"clause_uid": wanted})
            if not here(row, "org_id"):
                raise missing
            if not row.get("is_current") or not row.get("is_authorised_for_ai") or row.get("excluded_from_ai"):
                raise DecisionConflict("Only a current, authorised contract clause can be linked as a contractual provision")
            return {"label": f"Clause {row.get('clause_no')}", "clause_no": row.get("clause_no"),
                    "contract_document_id": row.get("document_id")}
        if target_type == DOCUMENT:
            row = await by_id("documents")
            if not here(row):
                raise missing
            return {"label": str(row.get("letterNo") or row.get("subject") or row.get("filename") or wanted)}
        if target_type == CLAIM:
            row = await by_id("claims")
            if not here(row):
                raise missing
            return {"label": str(row.get("claim_ref") or row.get("title") or wanted)}
        if target_type == PROJECT_EVENT:
            row = await by_id("project_events")
            if not here(row):
                raise missing
            return {"label": str(row.get("title") or row.get("description") or wanted)[:200]}
        if target_type == CHRONOLOGY_EVENT:
            row = await by_id("matter_chronology_events")
            parent = await self.db.matter_chronologies.find_one({"_id": (row or {}).get("chronology_id")}) if row else None
            if not (here(row) or here(parent)):
                raise missing
            return {"label": str(row.get("title") or row.get("description") or wanted)[:200],
                    "chronology_id": row.get("chronology_id")}
        # A Key Reply Point is a line of a letter's analysis: named by the letter and its position,
        # and pinned by its wording so a re-analysis that changes it shows as stale.
        row = await by_id("documents")
        if not here(row):
            raise missing
        points = list(row.get("key_reply_points") or (row.get("extracted_metadata") or {}).get("key_reply_points") or [])
        if index is None or index < 0 or index >= len(points):
            raise DecisionError("Name the Key Reply Point by its position in the letter's list, from 0")
        return {"label": str(points[index])[:300], "index": int(index), "point_sha256": _digest(str(points[index]))}

    @staticmethod
    def _register_readable(key: Mapping[str, str]) -> bool:
        from ..core.config import settings
        from .event_register import scope

        return bool(settings.EVENT_REGISTER_ENABLED) and scope.reading_allowed(key["organization_id"], key["project_id"])

    async def _register_target(self, key: Mapping[str, str], target_type: str, wanted: str,
                               missing: Exception) -> Dict[str, Any]:
        """An event, a development or a statement of the register, current and of this project."""
        from .event_register.store import ASSERTIONS, DEVELOPMENTS, EVENTS

        # Switched off or not listed: the same answer as a record that is not there.
        if not self._register_readable(key):
            raise missing
        if target_type == REGISTER_EVENT:
            # By its identifier, or by its code as people write it.
            row = await self.db[EVENTS].find_one({**key, "event_uuid": wanted}) or \
                await self.db[EVENTS].find_one({**key, "event_code": wanted})
            if not row:
                raise missing
            if row.get("state") != "active":
                raise DecisionConflict(
                    "This event was merged into another or withdrawn; link the event it now belongs to")
            return {"target_id": str(row["event_uuid"]), "event_code": row.get("event_code"),
                    "label": f"{row.get('event_code')} {row.get('title') or ''}".strip()[:300]}
        if target_type == EVENT_DEVELOPMENT:
            row = await self.db[DEVELOPMENTS].find_one({**key, "development_id": wanted})
            if not row:
                raise missing
            if row.get("state") != "active":
                raise DecisionConflict("This development was replaced or withdrawn; link the current one")
            return {"label": str(row.get("summary") or wanted)[:300], "event_uuid": row.get("event_uuid")}
        row = await self.db[ASSERTIONS].find_one({**key, "assertion_id": wanted})
        if not row:
            raise missing
        if row.get("state") != "active":
            raise DecisionConflict("This statement was replaced or its letter changed; link the current one")
        party = row.get("asserted_by") or {}
        # Named as the party's statement, so the link never reads as the decision's own words.
        return {"label": str(row.get("proposition") or wanted)[:300],
                "statement_of": party.get("party_label") or party.get("party_role") or "unidentified",
                "document_id": (row.get("citation") or {}).get("document_id")}

    _TARGET_PERMISSIONS = {
        REGISTER_EVENT: (Permissions.CHRONOLOGY_VIEW, "event_register"),
        EVENT_DEVELOPMENT: (Permissions.CHRONOLOGY_VIEW, "event_register"),
        LETTER_STATEMENT: (Permissions.CHRONOLOGY_VIEW, "event_register"),
        CLAUSE: (Permissions.CONTRACT_CLAUSE_READ, "contract_clause"),
        CLAIM: (Permissions.CLAIM_VIEW, "claim"),
        CHRONOLOGY_EVENT: (Permissions.CHRONOLOGY_VIEW, "matter_chronology"),
        PROJECT_EVENT: (Permissions.EVIDENCE_GRAPH_VIEW, "project_events"),
    }

    async def link_targets(self, current_user: Any, *, org_id: str, project_id: str, finding_id: str,
                           target_type: str, q: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        """Records of this project a passage could be linked to, for choosing one instead of typing its identifier.

        Only for someone who may link this passage, only records of the same
        project, and only a kind of record the person may themselves view: the
        kind's own view permission is checked as well as the role. A clause is
        offered only while current and authorised, which is what a link needs.
        """
        import re

        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        record = await self._find(key, finding_id)
        decision = await self._decision(key, record["decision_id"])
        await self.decisions._require_role(current_user, key, str(decision["kind"]), "link a passage of")
        if target_type not in LINK_TARGETS:
            raise DecisionError("A passage can be linked to: " + ", ".join(sorted(LINK_TARGETS.values())))
        permission = self._TARGET_PERMISSIONS.get(target_type)
        if permission and self.decisions.policy_service is not None:
            await self.decisions.policy_service.authorize(
                current_user, permission[0], resource_type=permission[1],
                organization_id=key["organization_id"], project_id=key["project_id"],
            )
        size = max(1, min(int(limit or 20), 50))
        words = str(q or "").strip()[:100]
        like = {"$regex": re.escape(words), "$options": "i"} if words else None

        def matching(scope: Dict[str, Any], fields: Sequence[str]) -> Dict[str, Any]:
            return {**scope, "$or": [{field: like} for field in fields]} if like else scope

        out: List[Dict[str, Any]] = []
        if target_type in _REGISTER_TARGETS:
            from .event_register.store import ASSERTIONS, DEVELOPMENTS, EVENTS

            if not self._register_readable(key):
                return out
            current = {**key, "state": "active"}
            if target_type == REGISTER_EVENT:
                async for row in self.db[EVENTS].find(matching(current, ("event_code", "title"))).sort("event_code", -1).limit(size):
                    out.append({"target_id": str(row["event_uuid"]), "label": str(row.get("event_code")),
                                "detail": row.get("title")})
            elif target_type == EVENT_DEVELOPMENT:
                async for row in self.db[DEVELOPMENTS].find(matching(current, ("summary",))).sort("_id", -1).limit(size):
                    out.append({"target_id": str(row["development_id"]), "label": str(row.get("summary") or "")[:300],
                                "detail": _plain({"d": row.get("development_date")})["d"]})
            else:
                async for row in self.db[ASSERTIONS].find(matching(current, ("proposition",))).sort("_id", -1).limit(size):
                    party = row.get("asserted_by") or {}
                    out.append({"target_id": str(row["assertion_id"]), "label": str(row.get("proposition") or "")[:300],
                                "detail": f"Statement of {party.get('party_label') or party.get('party_role') or 'an unidentified party'}"})
            return out
        if target_type == CLAUSE:
            scope = {"org_id": key["organization_id"], "project_id": key["project_id"], "is_current": True,
                     "is_authorised_for_ai": True, "excluded_from_ai": {"$ne": True}}
            cursor = self.db.contract_clauses.find(matching(scope, ("clause_no", "clause_title"))).sort("clause_no", 1)
            async for row in cursor.limit(size):
                out.append({"target_id": str(row.get("clause_uid")), "label": f"Clause {row.get('clause_no')}",
                            "detail": row.get("clause_title")})
            return out
        if target_type in (DOCUMENT, KEY_REPLY_POINT):
            scope = {**key, "lifecycle_state": {"$ne": "deleted"}}
            if target_type == DOCUMENT:
                query = matching(scope, ("letterNo", "subject", "filename"))
            else:
                query = matching({**scope, "key_reply_points.0": {"$exists": True}},
                                 ("letterNo", "subject", "key_reply_points"))
            async for row in self.db.documents.find(query).sort("_id", -1).limit(size):
                name = str(row.get("letterNo") or row.get("filename") or row.get("_id"))
                if target_type == DOCUMENT:
                    out.append({"target_id": str(row["_id"]), "label": name, "detail": row.get("subject")})
                    continue
                for position, point in enumerate(row.get("key_reply_points") or []):
                    if like and not re.search(re.escape(words), f"{point} {name} {row.get('subject') or ''}", re.I):
                        continue
                    out.append({"target_id": str(row["_id"]), "index": position, "label": str(point)[:300],
                                "detail": f"Key Reply Point {position + 1} of {name}"})
            return out[:size]
        if target_type == CLAIM:
            async for row in self.db.claims.find(matching(dict(key), ("claim_ref", "title"))).sort("_id", -1).limit(size):
                out.append({"target_id": str(row["_id"]), "label": str(row.get("claim_ref") or row.get("title") or row["_id"]),
                            "detail": row.get("title") if row.get("claim_ref") else row.get("status")})
            return out
        if target_type == PROJECT_EVENT:
            query = matching(dict(key), ("title", "description"))
            async for row in self.db.project_events.find(query).sort("_id", -1).limit(size):
                out.append({"target_id": str(row["_id"]),
                            "label": str(row.get("title") or row.get("description") or row["_id"])[:200],
                            "detail": _plain({"d": row.get("event_date")})["d"]})
            return out
        parents: List[Any] = []
        async for parent in self.db.matter_chronologies.find(dict(key)):
            parents.extend([parent["_id"], str(parent["_id"])])
        conditions: List[Dict[str, Any]] = [{"$or": [dict(key), {"chronology_id": {"$in": parents}}]}]
        if like:
            conditions.append({"$or": [{"title": like}, {"description": like}]})
        async for row in self.db.matter_chronology_events.find({"$and": conditions}).sort("_id", -1).limit(size):
            out.append({"target_id": str(row["_id"]),
                        "label": str(row.get("title") or row.get("description") or row["_id"])[:200],
                        "detail": _plain({"d": row.get("event_date")})["d"]})
        return out

    async def add_link(self, current_user: Any, *, org_id: str, project_id: str, finding_id: str,
                       target_type: str, target_id: str, note: str, index: Optional[int] = None) -> Dict[str, Any]:
        """Say what a passage concerns. Changes nothing in the record linked to."""
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        record = await self._find(key, finding_id)
        decision = await self._decision(key, record["decision_id"])
        await self.decisions._require_role(current_user, key, str(decision["kind"]), "link a passage of")
        if record.get("status") in {WITHDRAWN, REJECTED}:
            raise DecisionConflict(f"This passage is {record.get('status')}")
        if target_type not in LINK_TARGETS:
            raise DecisionError("Choose what the passage is linked to: " + ", ".join(sorted(LINK_TARGETS)))
        why = _text(note, "Say where the decision refers to it (at least 10 characters)", 10)
        target = await self._target(key, target_type, target_id, index)
        links = [dict(item) for item in record.get("links") or []]
        for item in links:
            # An event may be named by its code; the link is stored under its identifier.
            if (item["target_type"], item["target_id"], item.get("index")) == \
                    (target_type, str(target.get("target_id") or target_id), target.get("index")):
                raise DecisionConflict("This link is already recorded")
        link = {
            "link_id": uuid4().hex,
            "target_type": target_type,
            "target_id": str(target_id),
            **target,
            "note": why,
            # The decision says so; a person recorded where. Not an assessment of the linked record.
            "basis": "decision_text",
            "linked_by": str(getattr(current_user, "id", "") or ""),
            "linked_at": _now(),
        }
        links.append(link)
        await self.db[FINDINGS].update_one({"_id": record["_id"]}, {"$set": {"links": links, "updated_at": _now()}})
        record["links"] = links
        await self._history(record, "link_added", current_user, why,
                            {"link_id": link["link_id"], "target_type": target_type, "target_id": str(target_id)})
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record, decision)

    async def remove_link(self, current_user: Any, *, org_id: str, project_id: str, finding_id: str,
                          link_id: str, reason: str) -> Dict[str, Any]:
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        record = await self._find(key, finding_id)
        decision = await self._decision(key, record["decision_id"])
        await self.decisions._require_role(current_user, key, str(decision["kind"]), "unlink a passage of")
        links = [dict(item) for item in record.get("links") or []]
        kept = [item for item in links if item.get("link_id") != str(link_id)]
        if len(kept) == len(links):
            raise DecisionNotFound("No such link on this passage")
        why = _text(reason, "Say why the link is removed (at least 10 characters)", 10)
        removed = [item for item in links if item.get("link_id") == str(link_id)][0]
        await self.db[FINDINGS].update_one({"_id": record["_id"]}, {"$set": {"links": kept, "updated_at": _now()}})
        record["links"] = kept
        await self._history(record, "link_removed", current_user, why, {"link": _plain(removed)})
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record, decision)

    # ------------------------------------------------------------------ #
    async def get(self, current_user: Any, *, org_id: str, project_id: str, finding_id: str) -> Dict[str, Any]:
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        record = await self._find(key, finding_id)
        decision = await self._decision(key, record["decision_id"])
        view = self._view(record, decision)
        history: List[Dict[str, Any]] = []
        async for row in self.db[FINDING_HISTORY].find({**key, "finding_id": record["finding_id"]}):
            history.append(_plain(row))
        view["history"] = sorted(history, key=lambda item: str(item.get("at")))
        return view

    async def list(self, current_user: Any, *, org_id: str, project_id: str, decision_id: Optional[str] = None,
                   include_closed: bool = False) -> List[Dict[str, Any]]:
        """Passages of one decision, or of the project, in the order of the source."""
        key = self.decisions._key(org_id, project_id)
        await self.decisions._authorize(current_user, key)
        query: Dict[str, Any] = {**key}
        if decision_id:
            query["decision_id"] = (await self._decision(key, decision_id))["decision_id"]
        decisions: Dict[str, Dict[str, Any]] = {}
        async for row in self.db[DECISIONS].find({**key}):
            decisions[str(row.get("decision_id"))] = row
        rows: List[Dict[str, Any]] = []
        async for row in self.db[FINDINGS].find(query):
            if include_closed or row.get("status") not in {WITHDRAWN, REJECTED}:
                rows.append(self._view(row, decisions.get(str(row.get("decision_id")))))
        return sorted(rows, key=lambda item: (str(item.get("decision_id")), int(item.get("page_start") or 0),
                                              str(item.get("recorded_at"))))

    async def linked_to(self, current_user: Any, *, org_id: str, project_id: str, target_type: str,
                        target_id: str) -> List[Dict[str, Any]]:
        """Passages linked to one record, for the screen of that record. Each carries its standing."""
        rows = await self.list(current_user, org_id=org_id, project_id=project_id)
        out = []
        for row in rows:
            if any(item["target_type"] == target_type and item["target_id"] == str(target_id) for item in row.get("links") or []):
                out.append(row)
        return out
