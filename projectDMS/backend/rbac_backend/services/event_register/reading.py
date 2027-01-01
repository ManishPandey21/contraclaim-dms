"""The one reading of the register that drafting may rely on (Phase 9).

Letter drafting, claim preparation, claim assessment and the three pleadings
(Statement of Claim, Statement of Defence, rejoinder) all take register
entries from here and from nowhere else. Four rules are enforced in this one
place so that no consumer has to remember them:

* **Only the Evidence-grade reading is handed over.** An entry a second person
  has not verified against its page is counted, never returned.
* **Every entry is a statement of somebody.** A party's contention is handed
  over as that party's case, in an attributed sentence, and a contemporaneous
  record as the record of the party that made it. Verification says that the
  entry matches the document; it never turns what the document says into a
  fact. The single exception is a determination carried by a verified decision
  document, which is handed over as what that document records.
* **The same checks as the routes.** The read goes through
  ``EventRegisterService`` with the caller's own user: organisation, project,
  permission and the pilot list. A document whose publication authority has
  been withdrawn takes its entries with it.
* **Potential claims never appear.** They are one party's assessment and are
  not read here at all.

Links between an event and a claim or variation are passed on with the
sentence that they establish nothing.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ...core.permissions import Permissions
from ..publication_policy import resolve_document_authority
from . import scope, views
from .service import EventRegisterService, RegisterNotFound
from .store import ASSERTIONS, RegisterError

__all__ = [
    "LINK_NOTE",
    "PURPOSES",
    "RELIED_ON_READING",
    "RULES",
    "RegisterReadingService",
    "attributed_sentence",
    "drafting_reads_register",
    "legacy_extractor_retired",
]

#: What a caller may be drafting. The reading is the same for each; the purpose
#: is recorded with the result so that a draft can show what it was read for.
PURPOSES = frozenset(
    {"letter", "claim_preparation", "claim_assessment", "statement_of_claim", "statement_of_defence", "rejoinder"}
)
_CLAIM_PURPOSES = frozenset({"claim_preparation", "claim_assessment"})

RELIED_ON_READING = views.EVIDENCE_GRADE

PARTY_CASE, PARTY_RECORD, JOINT_RECORD, DECISION = "party_case", "party_record", "joint_record", "decision_document"

LINK_NOTE = ("A link proposed or checked by a person. It does not establish entitlement, causation or "
             "responsibility.")

RULES = (
    "Only entries verified against their source page by a second person are included.",
    "Each entry is the statement of the party named. A party's position is that party's case, not an established fact.",
    "A link between an event and a claim or variation does not establish entitlement, causation or responsibility.",
    "Potential claims are not part of this reading.",
)

_PARTY = {
    "employer": "The Employer",
    "engineer": "The Engineer",
    "engineers_representative": "The Engineer's Representative",
    "general_consultant": "The General Consultant",
    "project_management_consultant": "The Project Management Consultant",
    "designer": "The Designer",
    "contractor": "The Contractor",
    "subcontractor": "The Subcontractor",
    "authority": "The Authority",
}
_STANCE_VERB = {
    "alleges": "alleges",
    "admits": "accepts",
    "denies": "denies",
    "disputes": "disputes",
    "reserves": "reserves its position",
    "requests": "requests",
    "instructs": "instructs",
    "undertakes": "undertakes",
    "notifies": "gives notice",
}


def _settings(settings: Optional[Any]) -> Any:
    if settings is not None:
        return settings
    from ...core.config import settings as live

    return live


def drafting_reads_register(organization_id: Any, project_id: Any, settings: Optional[Any] = None) -> bool:
    """Whether drafting for this project takes register entries.

    Three things together: the register is on, the drafting switch is on, and
    the project is one the register processes. A project outside the pilot
    list keeps drafting exactly as it did.
    """
    config = _settings(settings)
    return bool(getattr(config, "EVENT_REGISTER_DRAFTING", False)) and scope.processing_allowed(
        organization_id, project_id, config
    )


def legacy_extractor_retired(organization_id: Any, project_id: Any, settings: Optional[Any] = None) -> bool:
    """Whether the Chronology Builder's one-entry-per-document extractor is retired for this project.

    Retired only where the register processes the project's documents, so that
    a project is never left with neither.
    """
    config = _settings(settings)
    return bool(getattr(config, "CHRONOLOGY_LEGACY_EXTRACTOR_RETIRED", False)) and scope.processing_allowed(
        organization_id, project_id, config
    )


def _day(raw: Any) -> Optional[str]:
    if isinstance(raw, datetime):
        raw = raw.date()
    if isinstance(raw, date):
        return f"{raw.day} {raw.strftime('%B %Y')}"
    text = str(raw or "")[:10]
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    return f"{parsed.day} {parsed.strftime('%B %Y')}"


def _who(development: Mapping[str, Any]) -> str:
    party = (development.get("label") or {}).get("statement_of") or development.get("asserted_by") or {}
    role = str(party.get("party_role") or "")
    if role in _PARTY:
        return _PARTY[role]
    name = str(party.get("party_label") or "").strip()
    return name or "The author of the document (party not identified)"


def _attribution(development: Mapping[str, Any]) -> str:
    if development.get("decision_reliable"):
        return DECISION
    label = development.get("label") or {}
    if label.get("is_party_position"):
        return PARTY_CASE
    return JOINT_RECORD if str(development.get("assertion_kind") or "") == "joint_record" else PARTY_RECORD


def attributed_sentence(development: Mapping[str, Any], attribution: Optional[str] = None) -> str:
    """The entry as a sentence that says whose statement it is. Never the bare summary."""
    attribution = attribution or _attribution(development)
    summary = " ".join(str(development.get("summary") or "").split()).rstrip(".")
    citation = development.get("citation") or {}
    dated = _day(development.get("document_date"))
    where = "its document" if attribution != JOINT_RECORD else "a document"
    if dated:
        where += f" dated {dated}"
    if citation.get("page_number"):
        where += f" (page {citation['page_number']})"
    if attribution == DECISION:
        return f"A verified decision document records: {summary}."
    if attribution == JOINT_RECORD:
        return f"A record issued by more than one party, in {where}, states: {summary}."
    who = _who(development)
    if attribution == PARTY_CASE:
        verb = _STANCE_VERB.get(str(development.get("stance") or ""), "states")
        return f"{who}, in {where}, {verb}: {summary}. This is that party's position."
    return f"{who}, in {where}, records: {summary}."


def _wanted(values: Optional[Iterable[Any]]) -> set:
    return {str(value).strip().upper() for value in values or [] if str(value or "").strip()}


class RegisterReadingService:
    """Hands evidence-grade register entries, attributed, to whatever is being drafted."""

    def __init__(self, db: Any, policy_service: Any = None, settings: Optional[Any] = None) -> None:
        self.db = db
        self.policy_service = policy_service
        self.settings = settings
        self.register = EventRegisterService(db=db, policy_service=policy_service)

    def available(self, org_id: Any, project_id: Any) -> bool:
        return drafting_reads_register(org_id, project_id, self.settings)

    async def read(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        purpose: str,
        event_references: Optional[Sequence[str]] = None,
        claim_id: Optional[str] = None,
        variation_id: Optional[str] = None,
        document_ids: Optional[Sequence[str]] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        """Entries a draft of this purpose may rely on.

        ``event_references`` (Event IDs), ``claim_id`` and ``variation_id``
        narrow the reading to those events; a claim or variation selects the
        events linked to it by a verified link. ``document_ids`` narrows
        nothing: entries that cite those documents come first.
        """
        if purpose not in PURPOSES:
            raise RegisterError("The purpose is one of: " + ", ".join(sorted(PURPOSES)))
        if not self.available(org_id, project_id):
            raise RegisterNotFound("Drafting does not read the event register for this project")
        if self.policy_service is not None and (purpose in _CLAIM_PURPOSES or claim_id or variation_id):
            await self.policy_service.authorize(
                current_user,
                Permissions.CLAIM_VIEW,
                resource_type="event_register",
                organization_id=org_id,
                project_id=project_id,
            )
        # Organisation, project, permission and pilot list: checked by the register's own read.
        relied = await self.register.read_view(
            current_user, org_id=org_id, project_id=project_id, view_key="master", reading=RELIED_ON_READING
        )
        working = await self.register.read_view(
            current_user, org_id=org_id, project_id=project_id, view_key="master", reading=views.LIVE_WORKING
        )
        events = [event for group in relied["groups"] for event in group.get("events") or []]
        events = self._narrow(events, event_references, claim_id, variation_id)
        statements = await self._statements(org_id, project_id, events)

        usable: Dict[str, bool] = {}
        entries: List[Dict[str, Any]] = []
        shown_events: List[Dict[str, Any]] = []
        source_withheld = 0
        for event in events:
            kept: List[str] = []
            for development in event.get("developments") or []:
                statement = statements.get(str(development.get("assertion_id") or "")) or {}
                # The page citation may be held on the statement the development rests on.
                development = {**development, "assertion_kind": str(statement.get("kind") or ""),
                               "citation": development.get("citation") or statement.get("citation") or {}}
                document_id = str(development["citation"].get("document_id") or "")
                if document_id not in usable:
                    usable[document_id] = bool((await resolve_document_authority(self.db, document_id)).consumable)
                if not usable[document_id]:
                    source_withheld += 1
                    continue
                entries.append(self._entry(event, development))
                kept.append(str(development.get("development_id")))
            if kept:
                shown_events.append({
                    "event_code": event.get("event_code"),
                    "event_uuid": event.get("event_uuid"),
                    "title": event.get("title"),
                    "entry_ids": kept,
                    "record_links": [{**link, "what_this_is": LINK_NOTE} for link in event.get("record_links") or []],
                })

        preferred = {str(value) for value in document_ids or [] if value}
        entries.sort(key=lambda row: (
            row["citation"].get("document_id") not in preferred if preferred else False,
            row["date"] is None, row["date"] or "", row["event_code"] or "", row["entry_id"],
        ))
        total = len(entries)
        entries = entries[: max(1, int(limit))]
        everything = sum(len(event.get("developments") or [])
                         for group in working["groups"] for event in group.get("events") or [])
        verified = sum(len(event.get("developments") or [])
                       for group in relied["groups"] for event in group.get("events") or [])
        return {
            "purpose": purpose,
            "reading": RELIED_ON_READING,
            "entries": entries,
            "events": shown_events,
            "total": total,
            "truncated": total > len(entries),
            "not_included": {
                # Counts only. What is not evidence-grade is not described here.
                "not_evidence_grade": max(0, everything - verified),
                "source_not_usable": source_withheld,
            },
            "rules": list(RULES),
            "read_at": datetime.now(timezone.utc).isoformat(),
        }

    # ------------------------------------------------------------------ #
    @staticmethod
    def _narrow(events: List[Dict[str, Any]], references: Optional[Sequence[str]], claim_id: Optional[str],
                variation_id: Optional[str]) -> List[Dict[str, Any]]:
        wanted = _wanted(references)
        targets = {("claim", str(claim_id))} if claim_id else set()
        if variation_id:
            targets.add(("variation", str(variation_id)))
        if not wanted and not targets:
            return events
        out = []
        for event in events:
            named = bool(wanted & {str(event.get("event_code") or "").upper(), str(event.get("event_uuid") or "").upper()})
            linked = any((str(link.get("target_type")), str(link.get("target_id"))) in targets
                         for link in event.get("record_links") or [])
            if named or linked:
                out.append(event)
        return out

    async def _statements(self, org_id: str, project_id: str,
                          events: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        wanted = sorted({str(d["assertion_id"]) for e in events for d in e.get("developments") or [] if d.get("assertion_id")})
        if not wanted:
            return {}
        cursor = self.db[ASSERTIONS].find(
            {"organization_id": org_id, "project_id": project_id, "assertion_id": {"$in": wanted}},
            {"assertion_id": 1, "kind": 1, "citation": 1},
        )
        return {str(row["assertion_id"]): row async for row in cursor}

    @staticmethod
    def _entry(event: Mapping[str, Any], development: Mapping[str, Any]) -> Dict[str, Any]:
        attribution = _attribution(development)
        label = development.get("label") or {}
        citation = development.get("citation") or {}
        return {
            "entry_id": str(development.get("development_id")),
            "event_code": event.get("event_code"),
            "event_uuid": event.get("event_uuid"),
            "event_title": event.get("title"),
            "date": str(development["development_date"])[:10] if development.get("development_date") else None,
            "date_type": development.get("date_type"),
            "document_date": str(development["document_date"])[:10] if development.get("document_date") else None,
            "kind": development.get("kind"),
            "stance": development.get("stance"),
            "statement_of": dict(label.get("statement_of") or development.get("asserted_by") or {}),
            "attribution": attribution,
            # What a draft may say. The bare summary is kept beside it for display only.
            "text": attributed_sentence(development, attribution),
            "summary_as_recorded": development.get("summary"),
            "may_be_stated_as_fact": False,
            "citation": {name: citation.get(name) for name in
                         ("document_id", "canonical_revision", "page_number", "start", "end") if citation.get(name) is not None},
            "standing": {"standing": label.get("standing"), "label": label.get("label"),
                         "second_person_verified": bool(label.get("second_person_verified"))},
            "decision_id": development.get("decision_id") if attribution == DECISION else None,
            "issue_codes": list(development.get("issue_codes") or []),
        }
