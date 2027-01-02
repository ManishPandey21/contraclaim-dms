"""Collections, indexes and the writes later phases build on.

No route reaches the writes in Phase 1; they exist so that identifiers,
idempotency, review by a different person and history are settled once, in one
place, before extraction and matching are built on them.

Rules every write here keeps:

* a document that would store a conclusion is refused (``assert_storable``);
* a record made from a source is written with ``$setOnInsert`` under its
  deterministic identifier, so the same run applied twice, or by two workers
  at once, writes one row;
* an event's identifier comes from a counter incremented atomically and is
  never handed out twice, even when the event is later merged or withdrawn;
* nothing is deleted: a merge, a rejection or a correction changes a state and
  writes a revision;
* an automatic write never changes a record or a field a person has set.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ...models.event_register import Origin, RecordState, ReviewState, assert_storable
from . import identifiers

__all__ = [
    "ASSERTIONS",
    "COLLECTIONS",
    "COUNTERS",
    "DEVELOPMENTS",
    "EVENTS",
    "INDEXES",
    "ISSUES",
    "OBLIGATION_INSTANCES",
    "PARTY_ROLES",
    "POTENTIAL_CLAIMS",
    "RECORD_LINKS",
    "PROVISION_ENTRIES",
    "REVISIONS",
    "RUNS",
    "SNAPSHOTS",
    "RegisterConflict",
    "RegisterError",
    "RegisterStore",
    "authorised_clause_keys",
    "authorised_clauses",
    "snapshot_digest",
]

ASSERTIONS = "chronology_assertions"
PARTY_ROLES = "project_party_roles"
DEVELOPMENTS = "event_developments"
EVENTS = "contractual_events"
ISSUES = "contractual_issues"
PROVISION_ENTRIES = "contract_provision_entries"
OBLIGATION_INSTANCES = "obligation_instances"
POTENTIAL_CLAIMS = "potential_claims"
REVISIONS = "register_revisions"
RUNS = "register_runs"
SNAPSHOTS = "register_snapshots"
COUNTERS = "register_counters"
RECORD_LINKS = "event_record_links"

COLLECTIONS = (
    ASSERTIONS, PARTY_ROLES, DEVELOPMENTS, EVENTS, ISSUES, PROVISION_ENTRIES,
    OBLIGATION_INSTANCES, POTENTIAL_CLAIMS, REVISIONS, RUNS, SNAPSHOTS, COUNTERS, RECORD_LINKS,
)

_SCOPE = [("organization_id", 1), ("project_id", 1)]


def _index(collection: str, name: str, keys: List[Any], unique: bool = False) -> Dict[str, Any]:
    return {"collection": collection, "keys": keys, "name": name, "unique": unique}


#: Every index of the register. The unique ones are the concurrency guards.
INDEXES: List[Dict[str, Any]] = [
    _index(ASSERTIONS, "reg_assertion_id_unique", [("assertion_id", 1)], True),
    _index(ASSERTIONS, "reg_assertion_document", [*_SCOPE, ("citation.document_id", 1), ("citation.canonical_revision", 1)]),
    _index(ASSERTIONS, "reg_assertion_review", [*_SCOPE, ("state", 1), ("review_state", 1)]),
    _index(PARTY_ROLES, "reg_party_role_unique", [*_SCOPE, ("party_key", 1)], True),
    _index(DEVELOPMENTS, "reg_development_id_unique", [("development_id", 1)], True),
    _index(DEVELOPMENTS, "reg_development_event", [*_SCOPE, ("event_uuid", 1), ("development_date", 1)]),
    _index(DEVELOPMENTS, "reg_development_assertion", [*_SCOPE, ("assertion_id", 1)]),
    _index(DEVELOPMENTS, "reg_development_document", [*_SCOPE, ("citation.document_id", 1)]),
    _index(EVENTS, "reg_event_uuid_unique", [("event_uuid", 1)], True),
    _index(EVENTS, "reg_event_code_unique", [*_SCOPE, ("event_code", 1)], True),
    _index(EVENTS, "reg_event_scope_state", [*_SCOPE, ("state", 1), ("updated_at", -1)]),
    _index(ISSUES, "reg_issue_uuid_unique", [("issue_uuid", 1)], True),
    _index(ISSUES, "reg_issue_scope", [*_SCOPE, ("state", 1)]),
    _index(PROVISION_ENTRIES, "reg_provision_entry_unique", [("entry_id", 1)], True),
    _index(PROVISION_ENTRIES, "reg_provision_clause", [*_SCOPE, ("clause_key", 1)]),
    _index(PROVISION_ENTRIES, "reg_provision_document", [*_SCOPE, ("source_document_id", 1)]),
    _index(OBLIGATION_INSTANCES, "reg_obligation_instance_unique", [("instance_id", 1)], True),
    _index(OBLIGATION_INSTANCES, "reg_obligation_entry", [*_SCOPE, ("entry_id", 1)]),
    _index(OBLIGATION_INSTANCES, "reg_obligation_event", [*_SCOPE, ("event_uuid", 1)]),
    _index(POTENTIAL_CLAIMS, "reg_potential_claim_unique", [("potential_claim_uuid", 1)], True),
    _index(POTENTIAL_CLAIMS, "reg_potential_claim_scope", [*_SCOPE, ("state", 1), ("perspective", 1)]),
    _index(RECORD_LINKS, "reg_record_link_unique", [("link_id", 1)], True),
    _index(RECORD_LINKS, "reg_record_link_event", [*_SCOPE, ("event_uuid", 1), ("state", 1)]),
    _index(RECORD_LINKS, "reg_record_link_target", [*_SCOPE, ("target_type", 1), ("target_id", 1), ("state", 1)]),
    _index(REVISIONS, "reg_revision_unique", [*_SCOPE, ("record_kind", 1), ("record_id", 1), ("revision", 1)], True),
    _index(RUNS, "reg_run_id_unique", [("run_id", 1)], True),
    _index(RUNS, "reg_run_status", [*_SCOPE, ("status", 1), ("lease_expires_at", 1)]),
    _index(SNAPSHOTS, "reg_snapshot_unique", [("snapshot_id", 1)], True),
    _index(SNAPSHOTS, "reg_snapshot_scope", [*_SCOPE, ("purpose", 1), ("as_of", -1)]),
]


class RegisterError(ValueError):
    """The request cannot be carried out as asked."""


class RegisterConflict(RegisterError):
    """The record is not in a state that allows it."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stored(value: Any) -> Any:
    """Dates as ISO text (MongoDB has no plain date), enums as their value."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "value") and not isinstance(value, (str, int, float)):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _stored(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stored(item) for item in value]
    return value


def snapshot_digest(members: Iterable[Mapping[str, Any]]) -> str:
    """Digest of a frozen list of records and revisions; the same list always gives the same digest."""
    rows = sorted(
        ({"kind": str(m.get("kind")), "id": str(m.get("id")), "revision": int(m.get("revision") or 1)} for m in members),
        key=lambda row: (row["kind"], row["id"]),
    )
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _item_clause_numbers(item: Mapping[str, Any]) -> Set[str]:
    numbers = {str(item.get("base_clause_no") or "")}
    for group in ("targets", "further_effects"):
        numbers.update(str(target.get("base_clause_no") or "") for target in item.get(group) or [])
    return {number for number in numbers if number}


async def authorised_clauses(db: Any, organization_id: str, project_id: str,
                             wanted: Mapping[str, Iterable[str]]) -> Dict[str, str]:
    """The clauses that are current and authorised, each with a fingerprint of what it says now.

    ``wanted`` maps a contract document to the clause numbers asked about, so a
    read loads those clauses and not the whole volume. Whether a clause stands
    is the authority graph's own rule (``build_authority_graph``). The
    fingerprint covers the wording and revision of every authorised part of
    the clause and every verified Special Conditions item that names its
    number: a clause that is corrected or amended and then authorised again
    keeps its key but not its fingerprint, so an entry verified against the
    earlier wording is withheld until a person looks at it again.
    """
    from ..contract_clause import authority_graph
    from ..publication_policy import blocked_document_ids

    found: Dict[str, str] = {}
    documents = {str(doc): sorted({str(n) for n in numbers if n}) for doc, numbers in wanted.items() if doc}
    documents = {doc: numbers for doc, numbers in documents.items() if numbers}
    if not documents:
        return found
    blocked = {str(item) for item in await blocked_document_ids(db, sorted(documents))}
    items = [
        item async for item in db[authority_graph.MODIFICATIONS].find(
            {"org_id": organization_id, "project_id": project_id, "verified": True}
        )
    ]
    for document_id, numbers in documents.items():
        if document_id in blocked:
            continue
        rows = [
            row async for row in db[authority_graph.CLAUSES].find(
                {"document_id": document_id, "org_id": organization_id, "project_id": project_id,
                 "clause_no": {"$in": numbers}}
            )
        ]
        if not rows:
            continue
        graph = authority_graph.build_authority_graph(
            {"org_id": organization_id, "project_id": project_id, "document_id": document_id,
             "contract_id": rows[0].get("contract_id"), "document_title": rows[0].get("document_title")},
            rows,
        )
        for (label, key), props in graph.nodes.items():
            if label != "Clause":
                continue
            uids = {str(uid) for uid in props.get("clause_uids") or []}
            parts = sorted(
                (str(row.get("clause_uid")), str(row.get("checksum") or ""), str(row.get("record_revision") or 0),
                 str(row.get("authorised_at") or row.get("verified_at") or ""))
                for row in rows if str(row.get("clause_uid")) in uids
            )
            amending = sorted(
                (str(item.get("modification_id")), str(item.get("record_revision") or 0))
                for item in items if str(props.get("clause_no")) in _item_clause_numbers(item)
            )
            found[key] = hashlib.sha256(
                json.dumps([parts, amending], separators=(",", ":")).encode("utf-8")
            ).hexdigest()
    return found


async def authorised_clause_keys(db: Any, organization_id: str, project_id: str,
                                 wanted: Mapping[str, Iterable[str]]) -> Set[str]:
    return set(await authorised_clauses(db, organization_id, project_id, wanted))


class RegisterStore:
    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------------ #
    async def ensure_indexes(self) -> None:
        for index in INDEXES:
            await self.db[index["collection"]].create_index(
                index["keys"], name=index["name"], unique=index["unique"], background=True
            )

    @staticmethod
    def key(organization_id: Any, project_id: Any) -> Dict[str, str]:
        if not organization_id or not project_id:
            raise RegisterError("Select the organisation and the project first")
        return {"organization_id": str(organization_id), "project_id": str(project_id)}

    async def _revise(self, key: Mapping[str, str], kind: str, record_id: str, revision: int, action: str, *,
                      actor_id: Optional[str], origin: str, reason: Optional[str] = None,
                      before: Optional[Mapping[str, Any]] = None, after: Optional[Mapping[str, Any]] = None) -> None:
        def clean(row: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
            return None if row is None else {k: v for k, v in _stored(dict(row)).items() if k != "_id"}

        await self.db[REVISIONS].insert_one({
            "revision_id": identifiers.new_uuid(), **key, "record_kind": kind, "record_id": record_id,
            "revision": revision, "action": action, "actor_id": actor_id, "origin": origin, "reason": reason,
            "before": clean(before), "after": clean(after), "at": _now(),
        })

    async def _following(self, key: Mapping[str, str], kind: str, record_id: str, row: Mapping[str, Any]) -> int:
        """The revision a change to this record takes: after the record's own and after its history's.

        A review is written to the history without changing the record's own
        number, so the two can differ; a change must follow both, or its
        history row would collide with the review's and be lost.
        """
        return max(int(row.get("revision") or 1) + 1, await self._next_revision(key, kind, record_id))

    async def _next_revision(self, key: Mapping[str, str], kind: str, record_id: str) -> int:
        latest = await self.db[REVISIONS].find_one(
            {**key, "record_kind": kind, "record_id": record_id}, sort=[("revision", -1)]
        )
        return int((latest or {}).get("revision") or 0) + 1

    # ------------------------------------------------------------------ #
    # Events
    # ------------------------------------------------------------------ #
    async def _issue_event_code(self, key: Mapping[str, str]) -> str:
        from pymongo import ReturnDocument

        project = await self.db.projects.find_one({"_id": key["project_id"]}) or {}
        code = identifiers.project_code(project.get("code") or project.get("project_code"), key["project_id"])
        counter = await self.db[COUNTERS].find_one_and_update(
            {"_id": f"{key['organization_id']}:{key['project_id']}:event"},
            {"$inc": {"sequence": 1}, "$setOnInsert": {**key, "name": "event", "code": code}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        # The code is fixed with the first event, so a later rename of the
        # project never changes the form of the identifiers already issued.
        return identifiers.event_code(str(counter.get("code") or code), int(counter["sequence"]))

    async def create_event(self, key: Mapping[str, str], *, title: str, origin: str,
                           actor_id: Optional[str] = None, **fields: Any) -> Dict[str, Any]:
        now = _now()
        record = {
            **key, "event_uuid": identifiers.new_uuid(), "event_code": await self._issue_event_code(key),
            "title": str(title).strip(), "origin": _stored(origin), "review_state": ReviewState.UNREVIEWED.value,
            "state": RecordState.ACTIVE.value, "issue_uuids": [], "time_impact": [], "cost_impact": [],
            "human_edited_fields": [], "revision": 1, "created_by": actor_id, "created_at": now, "updated_at": now,
            **_stored(fields),
        }
        if not record["title"]:
            raise RegisterError("An event needs a title")
        assert_storable(record)
        await self.db[EVENTS].insert_one(dict(record))
        await self._revise(key, "event", record["event_uuid"], 1, "created", actor_id=actor_id,
                           origin=record["origin"], after=record)
        return record

    async def resolve_event(self, key: Mapping[str, str], reference: str) -> Optional[Dict[str, Any]]:
        """The event a code or identifier refers to today, following merges. ``None`` if unknown here."""
        wanted = str(reference or "").strip()
        row = await self.db[EVENTS].find_one({**key, "$or": [{"event_uuid": wanted}, {"event_code": wanted.upper()}]})
        seen: Set[str] = set()
        while row and row.get("merged_into_event_uuid") and row["event_uuid"] not in seen:
            seen.add(row["event_uuid"])
            row = await self.db[EVENTS].find_one({**key, "event_uuid": row["merged_into_event_uuid"]})
        return row

    async def merge_events(self, key: Mapping[str, str], *, absorbed_uuid: str, into_uuid: str,
                           actor_id: str, reason: str) -> Dict[str, Any]:
        """Merge one event into another. Only a person merges; both identifiers keep resolving."""
        if absorbed_uuid == into_uuid:
            raise RegisterError("An event cannot be merged into itself")
        if not actor_id or len(str(reason or "").strip()) < 10:
            raise RegisterError("A merge is made by a named person, with a reason of at least 10 characters")
        absorbed = await self.db[EVENTS].find_one({**key, "event_uuid": absorbed_uuid})
        target = await self.db[EVENTS].find_one({**key, "event_uuid": into_uuid})
        if not absorbed or not target:
            raise RegisterError("Both events must belong to this project")
        if absorbed.get("state") == RecordState.MERGED.value or target.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("One of the events is already merged or no longer active")
        now = _now()
        revision = await self._following(key, "event", absorbed_uuid, absorbed)
        updated = await self.db[EVENTS].update_one(
            {**key, "event_uuid": absorbed_uuid, "state": absorbed.get("state")},
            {"$set": {"state": RecordState.MERGED.value, "merged_into_event_uuid": into_uuid,
                      "revision": revision, "updated_at": now}},
        )
        if not updated.modified_count:
            raise RegisterConflict("The event changed while it was being merged; read it again")
        # Developments are re-pointed, not copied; each keeps its own identifier and review.
        # Where both events held the same statement, the target keeps its own
        # development and the absorbed one is kept as superseded, not moved.
        held = {
            row["assertion_id"]
            async for row in self.db[DEVELOPMENTS].find({**key, "event_uuid": into_uuid, "assertion_id": {"$ne": None}})
        }
        if held:
            await self.db[DEVELOPMENTS].update_many(
                {**key, "event_uuid": absorbed_uuid, "assertion_id": {"$in": sorted(held)}},
                {"$set": {"state": RecordState.SUPERSEDED.value, "superseded_at": now, "updated_at": now,
                          "set_aside_by_merge_into": into_uuid}},
            )
        await self.db[DEVELOPMENTS].update_many(
            {**key, "event_uuid": absorbed_uuid, "state": {"$ne": RecordState.SUPERSEDED.value}},
            {"$set": {"event_uuid": into_uuid, "merged_from_event_uuid": absorbed_uuid, "updated_at": now}},
        )
        # Links to claims and variations follow the event; a link the joined event already has is set aside.
        async for link in self.db[RECORD_LINKS].find({**key, "event_uuid": absorbed_uuid, "state": RecordState.ACTIVE.value}):
            same = await self.db[RECORD_LINKS].find_one({
                **key, "event_uuid": into_uuid, "state": RecordState.ACTIVE.value, "target_type": link["target_type"],
                "target_id": link["target_id"], "relation": link["relation"]})
            change = ({"state": RecordState.SUPERSEDED.value, "set_aside_by_merge_into": into_uuid} if same
                      else {"event_uuid": into_uuid, "merged_from_event_uuid": absorbed_uuid})
            await self.db[RECORD_LINKS].update_one({"link_id": link["link_id"]}, {"$set": {**change, "updated_at": now}})
        await self._revise(key, "event", absorbed_uuid, revision, "merged", actor_id=actor_id,
                           origin=Origin.PERSON.value, reason=reason, before=absorbed,
                           after={"merged_into_event_uuid": into_uuid, "merged_into_event_code": target["event_code"]})
        return await self.db[EVENTS].find_one({**key, "event_uuid": into_uuid})

    # ------------------------------------------------------------------ #
    # Assertions and developments
    # ------------------------------------------------------------------ #
    async def record_assertion(self, key: Mapping[str, str], assertion: Mapping[str, Any]) -> bool:
        """Write one source assertion once. ``False`` when it was already there (left untouched)."""
        row = {**_stored(dict(assertion)), **key}
        if not row.get("assertion_id"):
            raise RegisterError("An assertion needs its identifier")
        citation = row.get("citation") or {}
        if not (citation.get("document_id") and citation.get("page_number")):
            raise RegisterError("An assertion is recorded with its document, revision and page")
        assert_storable(row)
        now = _now()
        row.setdefault("review_state", ReviewState.UNREVIEWED.value)
        row.setdefault("state", RecordState.ACTIVE.value)
        row.setdefault("created_at", now)
        row["updated_at"] = now
        result = await self.db[ASSERTIONS].update_one(
            {"assertion_id": row["assertion_id"]}, {"$setOnInsert": row}, upsert=True
        )
        return result.upserted_id is not None

    async def append_development(self, key: Mapping[str, str], *, event_uuid: str, assertion_id: Optional[str],
                                 kind: str, summary: str, origin: str, actor_id: Optional[str] = None,
                                 **fields: Any) -> Dict[str, Any]:
        """Attach one statement to one event as a development, unreviewed. Idempotent per statement and event.

        A statement is attached on its own merits. The other statements of the
        same letter, and the events of a letter it refers to, are not attached
        with it.
        """
        origin = str(_stored(origin))
        event = await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})
        if not event or event.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("The event is not an active event of this project")
        citation = None
        if assertion_id:
            assertion = await self.db[ASSERTIONS].find_one({**key, "assertion_id": assertion_id})
            if not assertion:
                raise RegisterError("The statement is not on record for this project")
            citation = assertion.get("citation")
            identifier = identifiers.development_id(event_uuid, assertion_id)
        elif origin == Origin.PERSON.value and actor_id:
            identifier = identifiers.new_uuid()
        else:
            raise RegisterError("An automatic development always rests on a recorded statement")
        now = _now()
        row = {
            **key, "development_id": identifier, "event_uuid": event_uuid, "assertion_id": assertion_id,
            "citation": citation, "kind": _stored(kind), "summary": str(summary).strip(), "origin": origin,
            "review_state": ReviewState.UNREVIEWED.value, "state": RecordState.ACTIVE.value,
            "review_flags": [], "recorded_at": now, "updated_at": now, "created_by": actor_id, **_stored(fields),
        }
        assert_storable(row)
        result = await self.db[DEVELOPMENTS].update_one(
            {"development_id": identifier}, {"$setOnInsert": row}, upsert=True
        )
        if result.upserted_id is not None:
            await self._revise(key, "development", identifier, 1, "appended", actor_id=actor_id, origin=origin, after=row)
        return await self.db[DEVELOPMENTS].find_one({"development_id": identifier})

    async def record_review(self, key: Mapping[str, str], *, collection: str, id_field: str, record_id: str,
                            kind: str, actor_id: str, verify: bool = False, note: Optional[str] = None) -> Dict[str, Any]:
        """Record that a person compared a record with its source; ``verify`` is the second, different person."""
        if not actor_id:
            raise RegisterError("A review is made by a named person")
        if collection == PROVISION_ENTRIES:
            raise RegisterError("A provision entry is verified against its clause: use verify_provision_entry")
        row = await self.db[collection].find_one({**key, id_field: record_id})
        if not row:
            raise RegisterError("No such record in this project")
        now = _now()
        if verify:
            if row.get("review_state") != ReviewState.REVIEWED.value:
                raise RegisterConflict("A record is verified after it has been reviewed")
            if str(row.get("reviewed_by") or "") == str(actor_id) or str(row.get("proposed_by") or "") == str(actor_id):
                raise RegisterConflict("Verification is by a different person from the one who reviewed or proposed it")
            change = {"review_state": ReviewState.VERIFIED.value, "verified_by": str(actor_id), "verified_at": now}
        else:
            if row.get("review_state") not in (None, ReviewState.UNREVIEWED.value):
                raise RegisterConflict("The record has already been reviewed")
            change = {"review_state": ReviewState.REVIEWED.value, "reviewed_by": str(actor_id), "reviewed_at": now}
        updated = await self.db[collection].update_one(
            {**key, id_field: record_id, "review_state": row.get("review_state")}, {"$set": {**change, "updated_at": now}}
        )
        if not updated.modified_count:
            raise RegisterConflict("The record changed while it was being reviewed; read it again")
        revision = await self._next_revision(key, kind, record_id)
        await self._revise(key, kind, record_id, revision, "verified" if verify else "reviewed", actor_id=str(actor_id),
                           origin=Origin.PERSON.value, reason=note, before={"review_state": row.get("review_state")},
                           after=change)
        return await self.db[collection].find_one({**key, id_field: record_id})

    # ------------------------------------------------------------------ #
    # Contractual provisions
    # ------------------------------------------------------------------ #
    async def propose_provision_entry(self, key: Mapping[str, str], *, clause_key: str, source_document_id: str,
                                      clause_no: str, kind: str, origin: str, proposed_by: Optional[str] = None,
                                      **fields: Any) -> Dict[str, Any]:
        """Record what one clause provides, unverified. The clause must be current and authorised."""
        expected_prefix = f"{key['organization_id']}:{key['project_id']}:clause:{source_document_id}:"
        if not str(clause_key).startswith(expected_prefix):
            raise RegisterError("A provision entry names exactly one clause of a contract document of this project")
        if clause_key not in await authorised_clause_keys(
            self.db, key["organization_id"], key["project_id"], {source_document_id: [str(clause_no)]}
        ):
            raise RegisterConflict("The clause is not current and authorised; nothing is derived from it")
        now = _now()
        row = {
            **key, "entry_id": identifiers.new_uuid(), "clause_key": clause_key,
            "source_document_id": source_document_id, "clause_no": str(clause_no), "kind": _stored(kind),
            "origin": _stored(origin), "proposed_by": proposed_by, "review_state": ReviewState.UNREVIEWED.value,
            "reassessment_required": False, "state": RecordState.ACTIVE.value, "revision": 1,
            "created_at": now, "updated_at": now, **_stored(fields),
        }
        assert_storable(row)
        await self.db[PROVISION_ENTRIES].insert_one(dict(row))
        await self._revise(key, "provision_entry", row["entry_id"], 1, "proposed", actor_id=proposed_by,
                           origin=row["origin"], after=row)
        return row

    async def verify_provision_entry(self, key: Mapping[str, str], *, entry_id: str, actor_id: str,
                                     note: Optional[str] = None) -> Dict[str, Any]:
        """A person other than the proposer confirms the entry against its clause."""
        row = await self.db[PROVISION_ENTRIES].find_one({**key, "entry_id": entry_id})
        if not row:
            raise RegisterError("No such provision entry in this project")
        if not actor_id or str(row.get("proposed_by") or "") == str(actor_id):
            raise RegisterConflict("A provision entry is verified by a different person from its proposer")
        standing_now = await authorised_clauses(
            self.db, key["organization_id"], key["project_id"], {row["source_document_id"]: [row["clause_no"]]}
        )
        if row["clause_key"] not in standing_now:
            raise RegisterConflict("The clause is not current and authorised; the entry cannot be verified against it")
        if (
            row.get("review_state") == ReviewState.VERIFIED.value
            and not row.get("reassessment_required")
            and row.get("verified_clause_fingerprint") == standing_now[row["clause_key"]]
        ):
            raise RegisterConflict("The entry is already verified against the clause as it reads now")
        now = _now()
        revision = int(row.get("revision") or 1) + 1
        change: Dict[str, Any] = {
            "review_state": ReviewState.VERIFIED.value, "verified_by": str(actor_id), "verified_at": now,
            # What the clause said when the entry was verified against it.
            "verified_clause_fingerprint": standing_now[row["clause_key"]],
            "reassessment_required": False, "reassessment_reason": None, "revision": revision, "updated_at": now,
        }
        updated = await self.db[PROVISION_ENTRIES].update_one(
            {**key, "entry_id": entry_id, "revision": row.get("revision")}, {"$set": change}
        )
        if not updated.modified_count:
            raise RegisterConflict("The entry changed while it was being verified; read it again")
        await self._revise(key, "provision_entry", entry_id, revision, "verified", actor_id=str(actor_id),
                           origin=Origin.PERSON.value, reason=note, before=row, after=change)
        return await self.db[PROVISION_ENTRIES].find_one({**key, "entry_id": entry_id})

    async def flag_entries_of_clauses(self, key: Mapping[str, str], clause_keys: Iterable[str], reason: str) -> int:
        """Mark every entry of the given clauses for reassessment. Entries are kept, and withheld until reviewed."""
        wanted = sorted({str(item) for item in clause_keys if item})
        if not wanted:
            return 0
        result = await self.db[PROVISION_ENTRIES].update_many(
            {**key, "clause_key": {"$in": wanted}, "reassessment_required": {"$ne": True}},
            {"$set": {"reassessment_required": True, "reassessment_reason": str(reason)[:1000], "updated_at": _now()}},
        )
        return int(result.modified_count)

    # ------------------------------------------------------------------ #
    # Placement of a statement (Phase 3)
    # ------------------------------------------------------------------ #
    async def claim_placement(self, key: Mapping[str, str], assertion_id: str, owner: str,
                              *, abandoned_after_seconds: int = 600) -> Dict[str, Any]:
        """Take the right to decide where one statement goes. One worker decides; the others read its answer.

        Returns the placement row. ``event_uuid`` set: already decided, use it.
        ``owner`` equal to the caller and no ``event_uuid``: the caller decides
        and calls ``settle_placement``. Otherwise another worker is deciding
        right now, which is a conflict the run retries.
        """
        from datetime import timedelta

        from pymongo import ReturnDocument
        from pymongo.errors import DuplicateKeyError

        identifier = f"placement:{assertion_id}"
        now = _now()
        try:
            row = {"_id": identifier, **key, "name": "placement", "assertion_id": assertion_id, "owner": owner,
                   "event_uuid": None, "claimed_at": now}
            await self.db[COUNTERS].insert_one(dict(row))
            return row
        except DuplicateKeyError:
            pass
        row = await self.db[COUNTERS].find_one({"_id": identifier, **key})
        if row is None:
            raise RegisterError("The statement is placed in another project")
        if row.get("event_uuid") or row.get("owner") == owner:
            return row
        # The worker that took it never finished: take it over once it is clearly abandoned.
        taken = await self.db[COUNTERS].find_one_and_update(
            {"_id": identifier, "event_uuid": None,
             "claimed_at": {"$lt": now - timedelta(seconds=abandoned_after_seconds)}},
            {"$set": {"owner": owner, "claimed_at": now}}, return_document=ReturnDocument.AFTER,
        )
        if taken:
            return taken
        raise RegisterConflict("Another worker is placing this statement; the run will be tried again")

    async def settle_placement(self, key: Mapping[str, str], assertion_id: str, owner: str, event_uuid: str) -> None:
        await self.db[COUNTERS].update_one(
            {"_id": f"placement:{assertion_id}", **key, "owner": owner, "event_uuid": None},
            {"$set": {"event_uuid": event_uuid, "settled_at": _now()}},
        )

    # ------------------------------------------------------------------ #
    # Changes a later run may make to an automatic development (Phase 3)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _untouched_by_people(row: Mapping[str, Any]) -> bool:
        return (
            row.get("origin") != Origin.PERSON.value
            and row.get("review_state") in (None, ReviewState.UNREVIEWED.value)
            and not row.get("human_edited_fields")
        )

    async def correct_development_dates(self, key: Mapping[str, str], development: Mapping[str, Any],
                                        dates: Mapping[str, Any], *, run_id: Optional[str]) -> str:
        """Bring a development's dates into line with its corrected source.

        ``"unchanged"``, ``"corrected"`` (an automatic, unreviewed development
        is moved, with a revision) or ``"flagged"`` (a person has reviewed or
        edited it: it is not overwritten, it is marked stale for another look).
        """
        wanted = _stored({k: dates.get(k) for k in ("development_date", "date_type", "document_date")})
        current = {k: _stored(development.get(k)) for k in wanted}
        if wanted == current:
            return "unchanged"
        identifier = development["development_id"]
        now = _now()
        revision = await self._next_revision(key, "development", identifier)
        if self._untouched_by_people(development):
            await self.db[DEVELOPMENTS].update_one(
                {**key, "development_id": identifier, "review_state": development.get("review_state")},
                {"$set": {**wanted, "updated_at": now, "run_id": run_id}},
            )
            await self._revise(key, "development", identifier, revision, "date_corrected", actor_id=None,
                               origin=Origin.RULE.value, reason="The source's date was corrected",
                               before=current, after=wanted)
            return "corrected"
        await self.db[DEVELOPMENTS].update_one(
            {**key, "development_id": identifier},
            {"$set": {"state": RecordState.STALE.value, "updated_at": now},
             "$addToSet": {"review_flags": "source_metadata_changed"}},
        )
        await self._revise(key, "development", identifier, revision, "flagged_stale", actor_id=None,
                           origin=Origin.RULE.value,
                           reason="The source's date was corrected after a person reviewed this entry",
                           before=current, after={"proposed": wanted})
        return "flagged"

    async def mark_source_changed(self, key: Mapping[str, str], assertion_id: str, *, run_id: Optional[str]) -> int:
        """The page under a statement changed: the statement and its developments go stale. Nothing is deleted."""
        now = _now()
        await self.db[ASSERTIONS].update_one(
            {**key, "assertion_id": assertion_id, "state": RecordState.ACTIVE.value},
            {"$set": {"state": RecordState.STALE.value, "updated_at": now}},
        )
        changed = 0
        async for development in self.db[DEVELOPMENTS].find(
            {**key, "assertion_id": assertion_id, "state": RecordState.ACTIVE.value}
        ):
            identifier = development["development_id"]
            await self.db[DEVELOPMENTS].update_one(
                {**key, "development_id": identifier},
                {"$set": {"state": RecordState.STALE.value, "updated_at": now, "run_id": run_id},
                 "$addToSet": {"review_flags": "source_changed"}},
            )
            await self._revise(key, "development", identifier, await self._next_revision(key, "development", identifier),
                               "flagged_stale", actor_id=None, origin=Origin.RULE.value,
                               reason="The source page changed in a new revision",
                               before={"state": development.get("state")}, after={"state": RecordState.STALE.value})
            changed += 1
        return changed

    async def _worked_on(self, key: Mapping[str, str], event: Mapping[str, Any]) -> bool:
        """Whether a person reviewed, corrected, merged into or linked this event."""
        if event.get("review_state") not in (None, ReviewState.UNREVIEWED.value) or event.get("human_edited_fields"):
            return True
        uuid = event["event_uuid"]
        if await self.db[EVENTS].find_one({**key, "merged_into_event_uuid": uuid}, {"_id": 1}):
            return True
        return bool(
            await self.db[RECORD_LINKS].find_one({**key, "event_uuid": uuid, "state": RecordState.ACTIVE.value}, {"_id": 1})
            or await self.db[POTENTIAL_CLAIMS].find_one({**key, "event_uuids": uuid}, {"_id": 1}))

    async def replace_reading(self, key: Mapping[str, str], assertion_id: str, *,
                              run_id: Optional[str]) -> Dict[str, Any]:
        """Newer rules read the same words again: the place of the earlier statement is given up.

        A development nobody worked on is superseded, and its event is
        withdrawn when nothing is left in it. Where a person reviewed or
        edited the development or its event, it stays in the reading, stale
        and flagged, for that person to decide. Nothing is deleted.
        """
        out: Dict[str, Any] = {"replaced": 0, "stale": 0, "events": []}
        reason = "The letter was read again by newer rules"
        rows = [d async for d in self.db[DEVELOPMENTS].find(
            {**key, "assertion_id": assertion_id, "state": RecordState.ACTIVE.value})]
        for row in rows:
            now, identifier = _now(), row["development_id"]
            event = await self.db[EVENTS].find_one({**key, "event_uuid": row["event_uuid"]})
            kept = bool(row.get("review_state") not in (None, ReviewState.UNREVIEWED.value)
                        or row.get("human_edited_fields") or not event or await self._worked_on(key, event))
            state = RecordState.STALE.value if kept else RecordState.SUPERSEDED.value
            change: Dict[str, Any] = {"$set": {"state": state, "updated_at": now, "run_id": run_id}}
            if kept:
                change["$addToSet"] = {"review_flags": "read_again"}
            else:
                change["$set"]["superseded_at"] = now
            updated = await self.db[DEVELOPMENTS].update_one(
                {**key, "development_id": identifier, "state": RecordState.ACTIVE.value,
                 "review_state": row.get("review_state")}, change)
            if not updated.modified_count:
                raise RegisterConflict("The development changed while the letter was being read again")
            await self._revise(key, "development", identifier, await self._next_revision(key, "development", identifier),
                               "flagged_stale" if kept else "superseded_by_newer_rules", actor_id=None,
                               origin=Origin.RULE.value, reason=reason,
                               before={"state": row.get("state")}, after={"state": state})
            out["stale" if kept else "replaced"] += 1
            out["events"].append(str(row["event_uuid"]))
            if kept or await self.db[DEVELOPMENTS].find_one(
                    {**key, "event_uuid": row["event_uuid"],
                     "state": {"$in": [RecordState.ACTIVE.value, RecordState.STALE.value]}}, {"_id": 1}):
                continue
            revision = await self._following(key, "event", row["event_uuid"], event)
            gone = {"state": RecordState.WITHDRAWN.value, "withdrawn_at": now, "withdrawal_reason": reason}
            closed = await self.db[EVENTS].update_one(
                {**key, "event_uuid": row["event_uuid"], "state": RecordState.ACTIVE.value, "revision": event.get("revision")},
                {"$set": {**gone, "revision": revision, "updated_at": now}})
            if closed.modified_count:
                await self._revise(key, "event", row["event_uuid"], revision, "withdrawn", actor_id=None,
                                   origin=Origin.RULE.value, reason=reason,
                                   before={"state": event.get("state")}, after=gone)
        return out

    async def carry_forward(self, key: Mapping[str, str], *, earlier: Mapping[str, Any], later: Mapping[str, Any],
                            run_id: Optional[str]) -> int:
        """The same statement on an unchanged page of a new revision: its place and its review carry over."""
        now = _now()
        review = {k: earlier.get(k) for k in ("review_state", "reviewed_by", "reviewed_at", "verified_by", "verified_at")
                  if earlier.get(k) is not None}
        if later.get("review_state") in (None, ReviewState.UNREVIEWED.value) and review:
            await self.db[ASSERTIONS].update_one(
                {**key, "assertion_id": later["assertion_id"], "review_state": ReviewState.UNREVIEWED.value},
                {"$set": {**review, "review_carried_from": earlier["assertion_id"], "updated_at": now}},
            )
        await self.db[ASSERTIONS].update_one(
            {**key, "assertion_id": earlier["assertion_id"]},
            {"$set": {"state": RecordState.SUPERSEDED.value, "superseded_by_assertion_id": later["assertion_id"],
                      "updated_at": now}},
        )
        carried = 0
        async for development in self.db[DEVELOPMENTS].find(
            {**key, "assertion_id": earlier["assertion_id"], "state": RecordState.ACTIVE.value}
        ):
            event = await self.resolve_event(key, development["event_uuid"])
            if not event or event.get("state") != RecordState.ACTIVE.value:
                continue
            keep = {k: development.get(k) for k in (
                "development_date", "date_type", "document_date", "asserted_by", "stance", "match", "confidence",
                "human_edited_fields", "review_flags") if development.get(k) is not None}
            new = await self.append_development(
                key, event_uuid=event["event_uuid"], assertion_id=later["assertion_id"], kind=development["kind"],
                summary=development["summary"], origin=development["origin"], run_id=run_id,
                carried_from_development_id=development["development_id"], **keep,
            )
            carried_review = {k: development.get(k) for k in (
                "review_state", "reviewed_by", "reviewed_at", "verified_by", "verified_at") if development.get(k) is not None}
            if new.get("review_state") == ReviewState.UNREVIEWED.value and carried_review.get("review_state") not in (
                None, ReviewState.UNREVIEWED.value
            ):
                await self.db[DEVELOPMENTS].update_one(
                    {**key, "development_id": new["development_id"], "review_state": ReviewState.UNREVIEWED.value},
                    {"$set": {**carried_review, "updated_at": now}},
                )
                await self._revise(key, "development", new["development_id"],
                                   await self._next_revision(key, "development", new["development_id"]),
                                   "review_carried", actor_id=None, origin=Origin.RULE.value,
                                   reason="Same statement on an unchanged page of a new revision",
                                   after={**carried_review, "carried_from": development["development_id"]})
            await self.db[DEVELOPMENTS].update_one(
                {**key, "development_id": development["development_id"]},
                {"$set": {"state": RecordState.SUPERSEDED.value, "superseded_at": now, "updated_at": now}},
            )
            await self.db[COUNTERS].update_one(
                {"_id": f"placement:{later['assertion_id']}"},
                {"$setOnInsert": {**key, "name": "placement", "assertion_id": later["assertion_id"],
                                  "owner": "carry_forward", "claimed_at": now},
                 "$set": {"event_uuid": event["event_uuid"], "settled_at": now}},
                upsert=True,
            )
            carried += 1
        return carried

    # ------------------------------------------------------------------ #
    # Occurrences of a contractual provision (Phase 3)
    # ------------------------------------------------------------------ #
    async def record_occurrence(self, key: Mapping[str, str], *, entry_id: str, event_uuid: str,
                                trigger_development_id: str, trigger_date: Any, trigger_date_type: Optional[str],
                                origin: str = Origin.RULE.value) -> bool:
        """One occurrence of a provision entry per triggering development. ``False`` when already on record."""
        identifier = identifiers.obligation_instance_id(entry_id, trigger_development_id)
        now = _now()
        row = {
            **key, "instance_id": identifier, "entry_id": entry_id, "event_uuid": event_uuid,
            "trigger_development_id": trigger_development_id, "trigger_date": _stored(trigger_date),
            "trigger_date_type": trigger_date_type, "responding_development_id": None,
            "responding_document_id": None, "response_date": None, "origin": _stored(origin),
            "review_state": ReviewState.UNREVIEWED.value, "state": RecordState.ACTIVE.value,
            "created_at": now, "updated_at": now,
        }
        assert_storable(row)
        result = await self.db[OBLIGATION_INSTANCES].update_one(
            {"instance_id": identifier}, {"$setOnInsert": row}, upsert=True
        )
        if result.upserted_id is None:
            return False
        await self._revise(key, "obligation_instance", identifier, 1, "recorded", actor_id=None,
                           origin=row["origin"], after=row)
        return True

    async def record_response(self, key: Mapping[str, str], *, instance_id: str,
                              development: Mapping[str, Any]) -> bool:
        """Note the document that answers an occurrence. Only where none is noted and no person has reviewed it."""
        change = {
            "responding_development_id": development["development_id"],
            "responding_document_id": (development.get("citation") or {}).get("document_id"),
            "response_date": _stored(development.get("development_date")), "updated_at": _now(),
        }
        result = await self.db[OBLIGATION_INSTANCES].update_one(
            {**key, "instance_id": instance_id, "responding_development_id": None,
             "review_state": ReviewState.UNREVIEWED.value, "state": RecordState.ACTIVE.value},
            {"$set": change},
        )
        if not result.modified_count:
            return False
        await self._revise(key, "obligation_instance", instance_id,
                           await self._next_revision(key, "obligation_instance", instance_id), "response_noted",
                           actor_id=None, origin=Origin.RULE.value, after=change)
        return True

    # ------------------------------------------------------------------ #
    # What a reviewer may change (Phase 6)
    # ------------------------------------------------------------------ #
    #: The descriptive fields of an event a person may correct. None of them says who is
    #: right: responsibility, entitlement and outcome are never typed into an event.
    EDITABLE_EVENT_FIELDS = ("title", "description", "category", "asset_type", "location", "work_type", "issue_nature")

    @staticmethod
    def _person(actor_id: Any, reason: Any, what: str) -> Tuple[str, str]:
        text = str(reason or "").strip()
        if not actor_id or len(text) < 10:
            raise RegisterError(f"{what} is made by a named person, with a reason of at least 10 characters")
        return str(actor_id), text

    async def _active_event(self, key: Mapping[str, str], event_uuid: str) -> Dict[str, Any]:
        row = await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})
        if not row:
            raise RegisterError("No such event in this project")
        if row.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("The event is merged or no longer active")
        return row

    async def _repoint_placements(self, key: Mapping[str, str], assertion_ids: Iterable[Any], event_uuid: str) -> None:
        """A later run reads where a statement was placed; a person's move is what it must find."""
        wanted = [f"placement:{value}" for value in assertion_ids if value]
        if wanted:
            await self.db[COUNTERS].update_many({"_id": {"$in": wanted}, **key}, {"$set": {"event_uuid": event_uuid}})

    async def edit_event(self, key: Mapping[str, str], *, event_uuid: str, changes: Mapping[str, Any],
                         actor_id: str, reason: str, expected_revision: Optional[int] = None) -> Dict[str, Any]:
        """Correct an event's description. The fields are marked as a person's, so no run overwrites them."""
        actor, why = self._person(actor_id, reason, "A correction")
        unknown = sorted(set(changes) - set(self.EDITABLE_EVENT_FIELDS))
        if unknown:
            raise RegisterError("These fields of an event cannot be typed in: " + ", ".join(unknown))
        row = await self._active_event(key, event_uuid)
        if expected_revision is not None and int(expected_revision) != int(row.get("revision") or 1):
            raise RegisterConflict("The event changed since it was read; read it again")
        change = {name: (str(value).strip() if value is not None else None) for name, value in changes.items()}
        change = {name: value for name, value in change.items() if value != row.get(name)}
        if "title" in change and not change["title"]:
            raise RegisterError("An event needs a title")
        if not change:
            return row
        assert_storable({**row, **change})
        revision = await self._following(key, "event", event_uuid, row)
        updated = await self.db[EVENTS].update_one(
            {**key, "event_uuid": event_uuid, "revision": row.get("revision")},
            {"$set": {**change, "revision": revision, "updated_at": _now()},
             "$addToSet": {"human_edited_fields": {"$each": sorted(change)}}},
        )
        if not updated.modified_count:
            raise RegisterConflict("The event changed while it was being corrected; read it again")
        await self._revise(key, "event", event_uuid, revision, "corrected", actor_id=actor, origin=Origin.PERSON.value,
                           reason=why, before={name: row.get(name) for name in change}, after=change)
        return await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})

    async def classify_event(self, key: Mapping[str, str], *, event_uuid: str, document_id: str,
                             reading: Optional[Mapping[str, Any]], similar: Iterable[Mapping[str, Any]] = (),
                             run_id: Optional[str] = None) -> bool:
        """Record what one letter's extracted metadata suggests about an event. True when the event changed.

        A run's suggestion, never a person's finding: it fills a descriptive
        field only while no person has set it and the event is unreviewed.
        Doing it twice changes nothing the second time.
        """
        from . import classification

        for _ in range(3):
            row = await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})
            if not row or row.get("state") != RecordState.ACTIVE.value:
                return False
            decided = classification.decide(row, document_id, reading, similar)
            if decided is None:
                return False
            change = dict(decided["set"])
            if change.get("classification") is not None:
                change["classification"] = {**change["classification"], "updated_at": _now(), "run_id": run_id}
            assert_storable({**row, **change})
            revision = await self._following(key, "event", event_uuid, row)
            updated = await self.db[EVENTS].update_one(
                {**key, "event_uuid": event_uuid, "revision": row.get("revision"), "state": RecordState.ACTIVE.value},
                {"$set": {**_stored(change), "review_flags": decided["review_flags"], "revision": revision,
                          "updated_at": _now()}},
            )
            if not updated.modified_count:
                continue  # the event changed meanwhile: decide again on what it is now
            names = sorted(name for name in change if name != "classification")
            await self._revise(
                key, "event", event_uuid, revision, "classified_from_letter_metadata", actor_id=None,
                origin=Origin.RULE.value, reason=f"letter {document_id}",
                before={**{name: row.get(name) for name in names}, "review_flags": list(row.get("review_flags") or [])},
                after={**{name: change[name] for name in names}, "review_flags": decided["review_flags"],
                       "classification_fields": (change.get("classification") or {}).get("fields")},
            )
            return True
        raise RegisterConflict("The event kept changing while it was being classified; the run will be tried again")

    async def withdraw_development(self, key: Mapping[str, str], *, development_id: str, actor_id: str,
                                   reason: str) -> Dict[str, Any]:
        """Reject a development: it leaves every reading, and stays on record with who rejected it and why.

        The statement it rested on is untouched: rejecting where a statement
        was put says nothing about the statement.
        """
        actor, why = self._person(actor_id, reason, "A rejection")
        row = await self.db[DEVELOPMENTS].find_one({**key, "development_id": development_id})
        if not row:
            raise RegisterError("No such development in this project")
        if row.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("The development is no longer active")
        now = _now()
        change = {"state": RecordState.WITHDRAWN.value, "withdrawn_by": actor, "withdrawn_at": now, "withdrawal_reason": why}
        updated = await self.db[DEVELOPMENTS].update_one(
            {**key, "development_id": development_id, "state": RecordState.ACTIVE.value},
            {"$set": {**change, "updated_at": now}},
        )
        if not updated.modified_count:
            raise RegisterConflict("The development changed while it was being rejected; read it again")
        revision = await self._next_revision(key, "development", development_id)
        await self._revise(key, "development", development_id, revision, "rejected", actor_id=actor,
                           origin=Origin.PERSON.value, reason=why, before={"state": row.get("state")}, after=change)
        return await self.db[DEVELOPMENTS].find_one({**key, "development_id": development_id})

    async def restore_development(self, key: Mapping[str, str], *, development_id: str, actor_id: str,
                                  reason: str) -> Dict[str, Any]:
        """Undo a rejection. The development returns unreviewed: the earlier review was of another state."""
        actor, why = self._person(actor_id, reason, "A restoration")
        row = await self.db[DEVELOPMENTS].find_one({**key, "development_id": development_id})
        if not row:
            raise RegisterError("No such development in this project")
        if row.get("state") != RecordState.WITHDRAWN.value:
            raise RegisterConflict("Only a rejected development is restored")
        await self._active_event(key, str(row.get("event_uuid")))
        now = _now()
        change = {"state": RecordState.ACTIVE.value, "review_state": ReviewState.UNREVIEWED.value}
        await self.db[DEVELOPMENTS].update_one(
            {**key, "development_id": development_id, "state": RecordState.WITHDRAWN.value},
            {"$set": {**change, "updated_at": now},
             "$unset": {"reviewed_by": "", "reviewed_at": "", "verified_by": "", "verified_at": ""}},
        )
        revision = await self._next_revision(key, "development", development_id)
        await self._revise(key, "development", development_id, revision, "restored", actor_id=actor,
                           origin=Origin.PERSON.value, reason=why, before={"state": row.get("state")}, after=change)
        return await self.db[DEVELOPMENTS].find_one({**key, "development_id": development_id})

    async def withdraw_empty_event(self, key: Mapping[str, str], *, event_uuid: str, actor_id: str,
                                   reason: str) -> Dict[str, Any]:
        """Take an event that holds no development out of every reading. It stays on record, with its number.

        Only an event left empty: one that still holds a development, active or
        stale, is not withdrawn here, because that would hide what it holds.
        """
        actor, why = self._person(actor_id, reason, "A withdrawal")
        row = await self._active_event(key, event_uuid)
        if await self.db[DEVELOPMENTS].count_documents(
                {**key, "event_uuid": event_uuid, "state": {"$in": [RecordState.ACTIVE.value, RecordState.STALE.value]}}):
            raise RegisterConflict("The event still holds developments; it is not withdrawn")
        now = _now()
        revision = await self._following(key, "event", event_uuid, row)
        change = {"state": RecordState.WITHDRAWN.value, "withdrawn_by": actor, "withdrawn_at": now, "withdrawal_reason": why}
        updated = await self.db[EVENTS].update_one(
            {**key, "event_uuid": event_uuid, "state": RecordState.ACTIVE.value},
            {"$set": {**change, "revision": revision, "updated_at": now}},
        )
        if not updated.modified_count:
            raise RegisterConflict("The event changed while it was being withdrawn; read it again")
        await self._revise(key, "event", event_uuid, revision, "withdrawn", actor_id=actor, origin=Origin.PERSON.value,
                           reason=why, before={"state": row.get("state")}, after=change)
        return await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})

    async def restore_event(self, key: Mapping[str, str], *, event_uuid: str, actor_id: str,
                            reason: str) -> Dict[str, Any]:
        """Undo the withdrawal of an event. It returns unreviewed."""
        actor, why = self._person(actor_id, reason, "A restoration")
        row = await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})
        if not row:
            raise RegisterError("No such event in this project")
        if row.get("state") != RecordState.WITHDRAWN.value:
            raise RegisterConflict("Only a withdrawn event is restored")
        now = _now()
        revision = await self._following(key, "event", event_uuid, row)
        change = {"state": RecordState.ACTIVE.value, "review_state": ReviewState.UNREVIEWED.value}
        await self.db[EVENTS].update_one(
            {**key, "event_uuid": event_uuid, "state": RecordState.WITHDRAWN.value},
            {"$set": {**change, "revision": revision, "updated_at": now},
             "$unset": {"reviewed_by": "", "reviewed_at": "", "verified_by": "", "verified_at": ""}},
        )
        await self._revise(key, "event", event_uuid, revision, "restored", actor_id=actor, origin=Origin.PERSON.value,
                           reason=why, before={"state": row.get("state")}, after=change)
        return await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})

    async def _move(self, key: Mapping[str, str], rows: Sequence[Mapping[str, Any]], into_uuid: str, action: str,
                    actor: str, why: str) -> None:
        now = _now()
        for row in rows:
            change = {"event_uuid": into_uuid, "moved_from_event_uuid": row["event_uuid"]}
            updated = await self.db[DEVELOPMENTS].update_one(
                {**key, "development_id": row["development_id"], "event_uuid": row["event_uuid"],
                 "state": RecordState.ACTIVE.value},
                {"$set": {**change, "updated_at": now}, "$addToSet": {"human_edited_fields": "event_uuid"}},
            )
            if not updated.modified_count:
                raise RegisterConflict("A development changed while it was being moved; read the event again")
            revision = await self._next_revision(key, "development", row["development_id"])
            await self._revise(key, "development", row["development_id"], revision, action, actor_id=actor,
                               origin=Origin.PERSON.value, reason=why, before={"event_uuid": row["event_uuid"]},
                               after=change)
        await self._repoint_placements(key, [row.get("assertion_id") for row in rows], into_uuid)

    async def _developments_of(self, key: Mapping[str, str], event_uuid: str,
                               development_ids: Sequence[str]) -> List[Dict[str, Any]]:
        wanted = [str(value) for value in dict.fromkeys(development_ids or [])]
        if not wanted:
            raise RegisterError("Name the developments")
        rows = [row async for row in self.db[DEVELOPMENTS].find(
            {**key, "event_uuid": event_uuid, "development_id": {"$in": wanted}, "state": RecordState.ACTIVE.value})]
        if len(rows) != len(wanted):
            raise RegisterError("Every development must be an active development of the event")
        return rows

    async def move_developments(self, key: Mapping[str, str], *, from_uuid: str, into_uuid: str,
                                development_ids: Sequence[str], actor_id: str, reason: str) -> Dict[str, Any]:
        """Move developments to another existing event. The statement goes with its development, nothing else does."""
        actor, why = self._person(actor_id, reason, "A move")
        if from_uuid == into_uuid:
            raise RegisterError("The developments are already in that event")
        await self._active_event(key, from_uuid)
        await self._active_event(key, into_uuid)
        rows = await self._developments_of(key, from_uuid, development_ids)
        held = {row["assertion_id"] async for row in self.db[DEVELOPMENTS].find(
            {**key, "event_uuid": into_uuid, "state": RecordState.ACTIVE.value, "assertion_id": {"$ne": None}})}
        if any(row.get("assertion_id") in held for row in rows):
            raise RegisterConflict("The other event already holds a development of the same statement")
        await self._move(key, rows, into_uuid, "moved", actor, why)
        return await self.db[EVENTS].find_one({**key, "event_uuid": into_uuid})

    async def split_event(self, key: Mapping[str, str], *, event_uuid: str, development_ids: Sequence[str],
                          title: str, actor_id: str, reason: str) -> Dict[str, Any]:
        """Open a new event from some of an event's developments. The original keeps its Event ID and the rest."""
        actor, why = self._person(actor_id, reason, "A split")
        source = await self._active_event(key, event_uuid)
        rows = await self._developments_of(key, event_uuid, development_ids)
        remaining = await self.db[DEVELOPMENTS].count_documents(
            {**key, "event_uuid": event_uuid, "state": RecordState.ACTIVE.value})
        if remaining <= len(rows):
            raise RegisterError("A split leaves at least one development in the original event")
        created = await self.create_event(
            key, title=title, origin=Origin.PERSON.value, actor_id=actor, category=source.get("category"),
            split_from_event_uuid=event_uuid, human_edited_fields=["title"],
        )
        await self._move(key, rows, created["event_uuid"], "split", actor, why)
        revision = await self._following(key, "event", event_uuid, source)
        await self.db[EVENTS].update_one({**key, "event_uuid": event_uuid},
                                         {"$set": {"revision": revision, "updated_at": _now()}})
        await self._revise(key, "event", event_uuid, revision, "split", actor_id=actor, origin=Origin.PERSON.value,
                           reason=why, after={"split_into_event_uuid": created["event_uuid"],
                                              "split_into_event_code": created["event_code"],
                                              "development_ids": [row["development_id"] for row in rows]})
        return created

    async def unmerge_event(self, key: Mapping[str, str], *, absorbed_uuid: str, actor_id: str,
                            reason: str) -> Dict[str, Any]:
        """Undo a merge. The absorbed event is active again under its own Event ID.

        The developments it brought return to it, unless a person has since
        moved them elsewhere; the ones set aside at the merge because the
        other event held the same statement are active again. Statements
        attached to the joined event after the merge stay where they are.
        """
        actor, why = self._person(actor_id, reason, "An unmerge")
        absorbed = await self.db[EVENTS].find_one({**key, "event_uuid": absorbed_uuid})
        if not absorbed:
            raise RegisterError("No such event in this project")
        into_uuid = absorbed.get("merged_into_event_uuid")
        if absorbed.get("state") != RecordState.MERGED.value or not into_uuid:
            raise RegisterConflict("The event is not merged")
        now = _now()
        revision = await self._following(key, "event", absorbed_uuid, absorbed)
        updated = await self.db[EVENTS].update_one(
            {**key, "event_uuid": absorbed_uuid, "state": RecordState.MERGED.value},
            {"$set": {"state": RecordState.ACTIVE.value, "merged_into_event_uuid": None,
                      "revision": revision, "updated_at": now}},
        )
        if not updated.modified_count:
            raise RegisterConflict("The event changed while it was being unmerged; read it again")
        returning = [row async for row in self.db[DEVELOPMENTS].find(
            {**key, "event_uuid": into_uuid, "merged_from_event_uuid": absorbed_uuid})]
        await self.db[DEVELOPMENTS].update_many(
            {**key, "event_uuid": into_uuid, "merged_from_event_uuid": absorbed_uuid},
            {"$set": {"event_uuid": absorbed_uuid, "updated_at": now}, "$unset": {"merged_from_event_uuid": ""}},
        )
        restored = await self.db[DEVELOPMENTS].update_many(
            {**key, "event_uuid": absorbed_uuid, "state": RecordState.SUPERSEDED.value,
             "superseded_at": {"$ne": None}, "merged_from_event_uuid": {"$exists": False},
             "set_aside_by_merge_into": into_uuid},
            {"$set": {"state": RecordState.ACTIVE.value, "updated_at": now},
             "$unset": {"superseded_at": "", "set_aside_by_merge_into": ""}},
        )
        await self.db[RECORD_LINKS].update_many(
            {**key, "event_uuid": into_uuid, "merged_from_event_uuid": absorbed_uuid},
            {"$set": {"event_uuid": absorbed_uuid, "updated_at": now}, "$unset": {"merged_from_event_uuid": ""}},
        )
        await self.db[RECORD_LINKS].update_many(
            {**key, "event_uuid": absorbed_uuid, "state": RecordState.SUPERSEDED.value, "set_aside_by_merge_into": into_uuid},
            {"$set": {"state": RecordState.ACTIVE.value, "updated_at": now}, "$unset": {"set_aside_by_merge_into": ""}},
        )
        await self._repoint_placements(key, [row.get("assertion_id") for row in returning], absorbed_uuid)
        await self._revise(key, "event", absorbed_uuid, revision, "unmerged", actor_id=actor, origin=Origin.PERSON.value,
                           reason=why, before={"merged_into_event_uuid": into_uuid},
                           after={"state": RecordState.ACTIVE.value, "developments_returned": len(returning),
                                  "developments_restored": restored.modified_count})
        return await self.db[EVENTS].find_one({**key, "event_uuid": absorbed_uuid})
