"""What one register run does with one revision of one document.

In order:

1. refuses to work for a project the register is not switched on for, for a
   contract volume (contract records are never made from the register's side)
   and for a deleted document;
2. lets the installed extractor record the statements of the revision;
3. deals with earlier revisions of the same document: a statement on an
   unchanged page keeps its place and its review; a statement whose page
   changed goes stale with its developments and returns to review;
4. places each statement on its own content (``matching``): attaches it to an
   existing event as an unreviewed development, or opens a new event;
5. brings the dates of developments already placed into line with a corrected
   source, without overwriting anything a person has reviewed or edited;
6. notes occurrences of verified contractual provisions the statement names;
7. where ``EVENT_REGISTER_CLASSIFICATION`` is on, carries the letter's extracted
   metadata to the events its statements sit on, as unreviewed suggestions
   (``classification``).

Every write is idempotent. A dry run decides everything and writes nothing.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Set

from ...models.event_register import DevelopmentKind, RecordState, ReviewState
from . import classification, matching, register_graph, scope
from .extraction import extractor_for
from .statements import GENERAL_RESERVATION
from .store import (
    ASSERTIONS,
    DEVELOPMENTS,
    EVENTS,
    OBLIGATION_INSTANCES,
    PROVISION_ENTRIES,
    RegisterStore,
    authorised_clauses,
)

__all__ = ["RunProcessor"]

logger = logging.getLogger(__name__)

_TRIGGERING = frozenset({DevelopmentKind.OCCURRENCE.value, DevelopmentKind.INSTRUCTION.value})
_ANSWERING = frozenset({DevelopmentKind.NOTICE.value, DevelopmentKind.RESPONSE.value,
                        DevelopmentKind.CLAIM_SUBMISSION.value})
_PLACED = [RecordState.ACTIVE.value, RecordState.STALE.value]


def _same_place(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """The same statement on a page whose text did not change between two revisions."""
    ca, cb = a.get("citation") or {}, b.get("citation") or {}
    return bool(
        ca.get("page_content_sha256") and ca.get("page_content_sha256") == cb.get("page_content_sha256")
        and all(ca.get(k) == cb.get(k) for k in ("page_number", "start", "end"))
        and a.get("kind") == b.get("kind") and a.get("event_type") == b.get("event_type")
    )


class RunProcessor:
    def __init__(self, db: Any, *, settings: Optional[Any] = None,
                 heartbeat: Optional[Callable[[], Awaitable[bool]]] = None) -> None:
        self.db = db
        self.store = RegisterStore(db)
        self.settings = settings
        self.heartbeat = heartbeat

    async def _still_mine(self) -> None:
        if self.heartbeat is not None and not await self.heartbeat():
            raise RuntimeError("The run was taken over by another worker; this one stops writing")

    async def _document(self, document_id: str) -> Optional[Dict[str, Any]]:
        from ..canonical_evidence_service import _find_document

        return await _find_document(self.db, document_id)

    async def _profiles(self, key: Mapping[str, str]) -> Dict[str, matching.EventProfile]:
        events = [e async for e in self.db[EVENTS].find({**key, "state": RecordState.ACTIVE.value})]
        by_event: Dict[str, List[Dict[str, Any]]] = {}
        assertion_ids: Set[str] = set()
        async for development in self.db[DEVELOPMENTS].find({**key, "state": {"$in": _PLACED}}):
            by_event.setdefault(str(development.get("event_uuid")), []).append(development)
            if development.get("assertion_id"):
                assertion_ids.add(development["assertion_id"])
        assertions = {
            a["assertion_id"]: a
            async for a in self.db[ASSERTIONS].find({**key, "assertion_id": {"$in": sorted(assertion_ids)}})
        }
        return {
            e["event_uuid"]: matching.profile_of(e, by_event.get(e["event_uuid"], []), assertions) for e in events
        }

    async def _refresh_profile(self, key: Mapping[str, str], profiles: Dict[str, matching.EventProfile],
                               event_uuid: str) -> None:
        event = await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})
        if not event:
            return
        developments = [d async for d in self.db[DEVELOPMENTS].find(
            {**key, "event_uuid": event_uuid, "state": {"$in": _PLACED}})]
        ids = sorted({d["assertion_id"] for d in developments if d.get("assertion_id")})
        assertions = {a["assertion_id"]: a async for a in self.db[ASSERTIONS].find(
            {**key, "assertion_id": {"$in": ids}})}
        profiles[event_uuid] = matching.profile_of(event, developments, assertions)

    async def _successor(self, key: Mapping[str, str], old: Mapping[str, Any],
                         current: Mapping[str, Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
        """The statement of the run's revision that continues an earlier one, if any."""
        seen: Set[str] = set()
        row: Optional[Mapping[str, Any]] = old
        while row and row.get("superseded_by_assertion_id") and row["assertion_id"] not in seen:
            seen.add(row["assertion_id"])
            follower = str(row["superseded_by_assertion_id"])
            if follower in current:
                # A corrected statement is a different statement: only an unchanged page carries review.
                return current[follower] if _same_place(old, current[follower]) else None
            row = await self.db[ASSERTIONS].find_one({**key, "assertion_id": follower})
        if old.get("state") == RecordState.ACTIVE.value:
            return next((new for new in current.values() if _same_place(old, new)), None)
        return None

    # ------------------------------------------------------------------ #
    async def process(self, run: Mapping[str, Any]) -> Dict[str, int]:
        key = self.store.key(run["organization_id"], run["project_id"])
        counts: Dict[str, int] = {}

        def count(name: str, by: int = 1) -> None:
            counts[name] = counts.get(name, 0) + by

        if not scope.processing_allowed(key["organization_id"], key["project_id"], self.settings):
            count("skipped_register_not_switched_on")
            return counts
        document = await self._document(str(run["document_id"]))
        if not document or document.get("lifecycle_state") == "deleted":
            count("skipped_document_not_available")
            return counts
        if str(document.get("organization_id") or "") != key["organization_id"] or str(
            document.get("project_id") or ""
        ) != key["project_id"]:
            count("skipped_document_of_another_project")
            return counts
        if str(document.get("uploadType") or "").lower() == "contract":
            count("skipped_contract_volume")
            return counts

        # The events this run changes. The graph is brought in step with them
        # once, after the register's own writes, whether the run finishes or
        # loses its lease part of the way.
        touched: List[str] = []
        try:
            await self._place(run, key, document, count, touched)
        finally:
            await register_graph.after_change(self.db, key, touched)
        return counts

    async def _place(self, run: Mapping[str, Any], key: Mapping[str, str], document: Mapping[str, Any],
                     count: Any, touched: List[str]) -> None:
        dry_run = bool(run.get("dry_run"))
        document_id, revision = str(run["document_id"]), int(run["canonical_revision"])
        extractor = extractor_for(str(run.get("extractor") or ""))
        if extractor is None:
            count("extractor_not_installed")
        elif not dry_run:
            count("statements_recorded", int(await extractor(self.db, key, document, run) or 0))

        current = [a async for a in self.db[ASSERTIONS].find(
            {**key, "citation.document_id": document_id, "citation.canonical_revision": revision,
             "state": RecordState.ACTIVE.value, "review_state": {"$ne": ReviewState.REJECTED.value}},
            sort=[("citation.page_number", 1), ("citation.start", 1)],
        )]
        count("statements", len(current))

        # 3. Earlier revisions of the same document. The extractor may already
        # have said which statement replaces which (``superseded_by_assertion_id``);
        # otherwise the same place on an unchanged page is the same statement.
        by_id = {a["assertion_id"]: a for a in current}
        earlier_ids = {
            d["assertion_id"] async for d in self.db[DEVELOPMENTS].find(
                {**key, "citation.document_id": document_id, "citation.canonical_revision": {"$lt": revision},
                 "state": RecordState.ACTIVE.value, "assertion_id": {"$ne": None}})
        }
        earlier_ids |= {
            a["assertion_id"] async for a in self.db[ASSERTIONS].find(
                {**key, "citation.document_id": document_id, "citation.canonical_revision": {"$lt": revision},
                 "state": RecordState.ACTIVE.value})
        }
        # The same revision read again by newer rules: what the old reading placed gives way before the new
        # reading is placed, except where a person has worked on it.
        for old_id in sorted([a["assertion_id"] async for a in self.db[ASSERTIONS].find(
            {**key, "citation.document_id": document_id, "citation.canonical_revision": revision,
             "state": RecordState.SUPERSEDED.value, "replaced_by_extractor": {"$ne": None}})]):
            if dry_run:
                count("would_read_again")
                continue
            outcome = await self.store.replace_reading(key, old_id, run_id=run.get("run_id"))
            touched.extend(outcome["events"])
            count("developments_replaced_by_newer_rules", outcome["replaced"])
            count("developments_marked_stale", outcome["stale"])
        for old_id in sorted(earlier_ids):
            old = await self.db[ASSERTIONS].find_one({**key, "assertion_id": old_id})
            if not old:
                continue
            same = await self._successor(key, old, by_id)
            if not dry_run:
                touched.extend([str(d.get("event_uuid")) async for d in self.db[DEVELOPMENTS].find(
                    {**key, "assertion_id": old_id}, {"event_uuid": 1})])
            if dry_run:
                count("would_carry_forward" if same else "would_mark_stale")
            elif same:
                count("developments_carried_forward",
                      await self.store.carry_forward(key, earlier=old, later=same, run_id=run.get("run_id")))
            else:
                count("developments_marked_stale",
                      await self.store.mark_source_changed(key, old["assertion_id"], run_id=run.get("run_id")))
        await self._still_mine()

        # 4 to 6. Each statement on its own.
        profiles = await self._profiles(key)
        owner = str(run.get("run_id") or "run")
        for assertion in current:
            assertion_id = assertion["assertion_id"]
            if GENERAL_RESERVATION in (assertion.get("review_flags") or []):
                # The standard closing of a letter stays on record as its statement. It is not an event.
                count("closing_reservations_kept_as_statements")
                continue
            dates = matching.development_date(assertion, document.get("date"))
            placed = [d async for d in self.db[DEVELOPMENTS].find(
                {**key, "assertion_id": assertion_id, "state": {"$in": _PLACED}})]
            if placed:
                for development in placed:
                    if dry_run:
                        continue
                    outcome = await self.store.correct_development_dates(
                        key, development, dates, run_id=run.get("run_id"))
                    if outcome != "unchanged":
                        count(f"dates_{outcome}")
                        touched.append(str(development.get("event_uuid")))
                count("statements_already_placed")
                continue

            decision = matching.decide(matching.statement_features(assertion), list(profiles.values()))
            if dry_run:
                count("would_attach" if decision.event_uuid else "would_open_event")
                continue

            placement = await self.store.claim_placement(key, assertion_id, owner)
            event_uuid = placement.get("event_uuid") or decision.event_uuid
            if not event_uuid:
                event = await self.store.create_event(
                    key, title=matching.event_title(assertion), origin=assertion.get("origin"),
                    category=assertion.get("event_type"), seed_assertion_id=assertion_id,
                    review_flags=list(decision.flags),
                )
                event_uuid = event["event_uuid"]
                count("events_opened")
            else:
                count("statements_attached")
            development = await self.store.append_development(
                key, event_uuid=event_uuid, assertion_id=assertion_id,
                kind=matching.development_kind(assertion), summary=str(assertion.get("proposition") or "")[:1000],
                origin=assertion.get("origin"), run_id=run.get("run_id"),
                development_date=dates["development_date"], date_type=dates["date_type"],
                document_date=dates["document_date"], asserted_by=assertion.get("asserted_by") or {},
                stance=assertion.get("stance"), confidence=assertion.get("confidence"),
                match=decision.as_record(), review_flags=sorted(set(decision.flags) | set(dates["flags"])),
            )
            touched.append(str(event_uuid))
            await self.store.settle_placement(key, assertion_id, owner, event_uuid)
            count("developments_appended")
            count("occurrences_noted", await self._provisions(key, assertion, development))
            await self._refresh_profile(key, profiles, event_uuid)
            await self._still_mine()

        # 7. What the letter's upload already extracted (asset, location, issue nature and the rest) is
        # carried to the events its own statements sit on, as suggestions. Behind its own switch.
        if classification.enabled(self.settings):
            outcome = await classification.classify_document(
                self.store, key, document, canonical_revision=revision, run_id=run.get("run_id"), dry_run=dry_run)
            count("would_classify_events" if dry_run else "events_classified", outcome["classified"])
            if not outcome["letter_has_metadata"]:
                count("letter_without_extracted_metadata")
            if not dry_run:
                touched.extend(outcome["events"])

    # ------------------------------------------------------------------ #
    async def _provisions(self, key: Mapping[str, str], assertion: Mapping[str, Any],
                          development: Mapping[str, Any]) -> int:
        """Occurrences of verified provisions of the clauses this statement names. Proposals, unreviewed."""
        clause_numbers = sorted(matching.statement_features(assertion)["clause_numbers"])
        kind = str(development.get("kind") or "")
        if not clause_numbers or kind not in (_TRIGGERING | _ANSWERING):
            return 0
        entries = [e async for e in self.db[PROVISION_ENTRIES].find(
            {**key, "clause_no": {"$in": clause_numbers}, "state": RecordState.ACTIVE.value,
             "review_state": ReviewState.VERIFIED.value, "reassessment_required": {"$ne": True}})]
        if not entries:
            return 0
        wanted: Dict[str, Set[str]] = {}
        for entry in entries:
            wanted.setdefault(str(entry["source_document_id"]), set()).add(str(entry["clause_no"]))
        standing = await authorised_clauses(self.db, key["organization_id"], key["project_id"], wanted)
        # Only an entry whose clause still reads as it did when the entry was verified.
        reliable = [e for e in entries if standing.get(str(e.get("clause_key")))
                    and standing[str(e["clause_key"])] == e.get("verified_clause_fingerprint")]
        noted = 0
        if kind in _TRIGGERING and development.get("development_date"):
            for entry in reliable:
                noted += int(await self.store.record_occurrence(
                    key, entry_id=entry["entry_id"], event_uuid=development["event_uuid"],
                    trigger_development_id=development["development_id"],
                    trigger_date=development["development_date"], trigger_date_type=development.get("date_type"),
                ))
        elif kind in _ANSWERING and development.get("development_date"):
            entry_ids = [e["entry_id"] for e in reliable]
            async for instance in self.db[OBLIGATION_INSTANCES].find(
                {**key, "event_uuid": development["event_uuid"], "entry_id": {"$in": entry_ids},
                 "responding_development_id": None, "state": RecordState.ACTIVE.value}
            ):
                if str(instance.get("trigger_date") or "") <= str(development["development_date"]):
                    noted += int(await self.store.record_response(
                        key, instance_id=instance["instance_id"], development=development))
        return noted
