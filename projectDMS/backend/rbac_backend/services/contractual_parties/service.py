"""The Contractual Parties of a project, and who wrote and received each letter.

This is the project's party list that the event register already kept
(``project_party_roles``, written by ``StatementService.set_party_role``), not
a second one. The same records, the same ``party_key``, the same revision
history. What is added:

* the rest of a party's record: short name, abbreviation, email domains,
  dated role appointments with the authority delegated, named representatives,
  supporting documents and whether the party is active;
* merging one record into another, so two spellings entered as two parties
  become one party with both names;
* the sender and the recipient of every letter resolved against that list,
  stored beside the text on the document and never in place of it;
* a preview of that resolution for a whole project, which writes nothing, and
  a separate step that applies exactly what was previewed.

What the records are not:

* not a user account. A representative is a person named on letters; whether
  that person has a login, and what its role allows, is another matter and is
  not stored or read here.
* not the represented party. Which party an organisation works for on a
  project is ``project_engagements``; nothing here reads or changes it.
* not global. A party belongs to one project of one organisation. The same
  company is a separate record, with its own role, in every project.

A role is set by a person who may administer the project's chronology. No role
is ever taken from a name, an upload type, an account's role or a model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

from bson import ObjectId
from bson.errors import InvalidId

from ...core.permissions import Permissions
from ...models.event_register import Origin, PartyRole, ReviewState
from ..contract_source import general_library_only
from ..event_register.service import RegisterNotFound
from ..event_register.statement_service import StatementService
from ..event_register.statements import normalise_party
from ..event_register.store import ASSERTIONS, PARTY_ROLES, REVISIONS, RegisterConflict, RegisterError, RegisterStore
from . import matching

logger = logging.getLogger(__name__)

__all__ = ["ContractualPartyService", "CONFIRMED", "IDENTIFICATION_FIELD"]

#: The field on a document that holds who its sender and recipient are. ``from`` and ``to`` are not changed.
IDENTIFICATION_FIELD = "party_identification"
#: A person chose the party (or said the name is no registered party).
CONFIRMED = "confirmed"
_LETTERS_SHOWN = 50
_SIDES = {"sender": "from", "recipient": "to"}
_SLUG = re.compile(r"[^a-z0-9]+")
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_RESOLVED = {matching.MATCHED, CONFIRMED}
_PREVIEW_LIMIT = 50000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _actor(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


def _text(value: Any, limit: int) -> Optional[str]:
    text = " ".join(str(value or "").split())[:limit]
    return text or None


def _iso_day(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError as exc:
        raise RegisterError(f"'{value}' is not a date") from exc


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items() if key != "_id"}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _document_filter(document_id: Any) -> Dict[str, Any]:
    try:
        return {"_id": ObjectId(str(document_id))}
    except (InvalidId, TypeError):
        return {"_id": str(document_id)}


class ContractualPartyService:
    def __init__(self, db: Any, policy_service: Any = None, graph: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service
        self.store = RegisterStore(db)
        self._statements = StatementService(db)
        self._graph = graph

    # ------------------------------------------------------------------ #
    # Access
    # ------------------------------------------------------------------ #
    async def _authorize(self, current_user: Any, key: Mapping[str, str], permission: str) -> None:
        if self.policy_service is not None:
            await self.policy_service.authorize(
                current_user, permission, resource_type="contractual_party",
                organization_id=key["organization_id"], project_id=key["project_id"],
            )

    async def _rows(self, key: Mapping[str, str], include_merged: bool = False) -> List[Dict[str, Any]]:
        rows = [row async for row in self.db[PARTY_ROLES].find(dict(key)).sort([("party_label", 1)])]
        return rows if include_merged else [row for row in rows if not row.get("merged_into_party_key")]

    async def _party(self, key: Mapping[str, str], party_key: str) -> Dict[str, Any]:
        row = await self.db[PARTY_ROLES].find_one({**key, "party_key": str(party_key)})
        if row is None:
            raise RegisterNotFound("No such party in this project")
        return row

    def _documents_of(self, key: Mapping[str, str]) -> Dict[str, Any]:
        return general_library_only({
            "$or": [{"organization_id": key["organization_id"]}, {"organizationId": key["organization_id"]}],
            "$and": [{"$or": [{"project_id": key["project_id"]}, {"projectId": key["project_id"]}]}],
            "lifecycle_state": {"$ne": "deleted"},
        })

    @staticmethod
    def _shown(row: Mapping[str, Any]) -> Dict[str, Any]:
        out = _plain(row)
        out["active"] = matching.is_active(row)
        out["names"] = matching.names_of(row)
        out["roles_in_force_today"] = matching.roles_on(row, date.today())
        out.setdefault("appointments", [])
        out.setdefault("representatives", [])
        out.setdefault("email_domains", [])
        out.setdefault("letter_number_prefixes", [])
        return out

    # ------------------------------------------------------------------ #
    # The party list
    # ------------------------------------------------------------------ #
    async def list_parties(self, current_user: Any, *, org_id: str, project_id: str,
                           include_merged: bool = False) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.DOCUMENT_VIEW)
        rows = await self._rows(key, include_merged)
        return {
            "items": [self._shown(row) for row in rows], "total": len(rows),
            "roles": [item.value for item in PartyRole],
            "note": ("The role under the Contract of this project. It is not an account's role in ContraClaim and it is "
                     "not the party this organisation represents."),
        }

    async def get_party(self, current_user: Any, *, org_id: str, project_id: str, party_key: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.DOCUMENT_VIEW)
        row = await self._party(key, party_key)
        history = [
            _plain(item) async for item in self.db[REVISIONS].find(
                {**key, "record_kind": "party_role", "record_id": str(party_key)}).sort([("revision", -1)]).limit(200)
        ]
        return {**self._shown(row), "history": history}

    async def _check_documents(self, key: Mapping[str, str], ids: Iterable[str]) -> List[str]:
        """Supporting documents must be documents of this project. Contract volumes are allowed: an appointment is often there."""
        out: List[str] = []
        for raw in ids:
            wanted = str(raw).strip()
            if not wanted or wanted in out:
                continue
            row = await self.db.documents.find_one({
                **_document_filter(wanted),
                "$or": [{"organization_id": key["organization_id"]}, {"organizationId": key["organization_id"]}],
                "$and": [{"$or": [{"project_id": key["project_id"]}, {"projectId": key["project_id"]}]}],
            }, {"_id": 1})
            if row is None:
                raise RegisterError(f"Document {wanted} is not a document of this project")
            out.append(wanted)
        return out

    async def _clean(self, key: Mapping[str, str], payload: Mapping[str, Any],
                     before: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        label = _text(payload.get("party_label"), 300)
        role = str(payload.get("party_role") or "")
        if not label:
            raise RegisterError("A party needs its official name")
        if role not in {item.value for item in PartyRole}:
            raise RegisterError("Unknown role")
        aliases = sorted({text for text in (_text(alias, 300) for alias in [label, *(payload.get("aliases") or [])]) if text})
        domains: List[str] = []
        for raw in payload.get("email_domains") or []:
            domain = str(raw).strip().lower().lstrip("@")
            if not domain:
                continue
            if not _DOMAIN.match(domain):
                raise RegisterError(f"'{raw}' is not an email domain")
            if domain not in domains:
                domains.append(domain)
        known = {str(item.get("appointment_id")): item for item in (before or {}).get("appointments") or []}
        appointments: List[Dict[str, Any]] = []
        for item in payload.get("appointments") or []:
            item_role = str(item.get("role") or "")
            if item_role not in {entry.value for entry in PartyRole} or item_role == PartyRole.UNIDENTIFIED.value:
                raise RegisterError("An appointment needs a role")
            start, end = _iso_day(item.get("effective_from")), _iso_day(item.get("effective_to"))
            if start and end and end < start:
                raise RegisterError("An appointment cannot end before it starts")
            identifier = str(item.get("appointment_id") or "")
            appointments.append({
                "appointment_id": identifier if identifier in known else uuid.uuid4().hex,
                "role": item_role, "effective_from": start, "effective_to": end,
                "authority": _text(item.get("authority"), 2000),
                "document_ids": await self._check_documents(key, item.get("document_ids") or []),
                "active": item.get("active") is not False,
            })
        known_people = {str(item.get("representative_id")): item for item in (before or {}).get("representatives") or []}
        people: List[Dict[str, Any]] = []
        for item in payload.get("representatives") or []:
            name = _text(item.get("name"), 200)
            if not name:
                raise RegisterError("A representative needs a name")
            start, end = _iso_day(item.get("effective_from")), _iso_day(item.get("effective_to"))
            if start and end and end < start:
                raise RegisterError("A representative's authority cannot end before it starts")
            identifier = str(item.get("representative_id") or "")
            people.append({
                "representative_id": identifier if identifier in known_people else uuid.uuid4().hex,
                "name": name, "designation": _text(item.get("designation"), 200),
                "email": (_text(item.get("email"), 255) or "").lower() or None,
                "authority": _text(item.get("authority"), 2000),
                "effective_from": start, "effective_to": end,
                "document_ids": await self._check_documents(key, item.get("document_ids") or []),
                "active": item.get("active") is not False,
            })
        return {
            "party_label": label, "party_role": role, "aliases": aliases,
            "short_name": _text(payload.get("short_name"), 120), "abbreviation": _text(payload.get("abbreviation"), 40),
            "email_domains": domains, "appointments": appointments, "representatives": people,
            "active": payload.get("active") is not False,
            "letter_number_prefixes": sorted({text for text in (_text(item, 60) for item in
                                                                payload.get("letter_number_prefixes") or []) if text}),
            "address_book_party_id": _text(payload.get("address_book_party_id"), 120),
        }

    async def _refuse_shared_names(self, key: Mapping[str, str], slug: str, record: Mapping[str, Any]) -> Set[str]:
        mine = {normalise_party(name) for name in [slug, *matching.names_of(record)]} - {""}
        for other in await self._rows(key):
            if other.get("party_key") == slug:
                continue
            theirs = {normalise_party(name) for name in [other.get("party_key"), *matching.names_of(other)]} - {""}
            shared = mine & theirs
            if shared:
                raise RegisterConflict(
                    f"'{other.get('party_label')}' already answers to '{sorted(shared)[0]}'. "
                    "Merge the two records if they are the same party."
                )
        return mine

    async def save_party(self, current_user: Any, *, org_id: str, project_id: str, party_key: Optional[str],
                         payload: Mapping[str, Any], reason: str) -> Dict[str, Any]:
        """Register a party of the project, or change its record. Audited; every earlier value stays in the history."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_ADMIN)
        creating = party_key is None
        slug = _SLUG.sub("-", str(party_key if party_key is not None else payload.get("party_label") or "").lower()).strip("-")[:200]
        if not slug:
            raise RegisterError("A party needs a name")
        before = await self.db[PARTY_ROLES].find_one({**key, "party_key": slug})
        if creating and before is not None:
            raise RegisterConflict(f"'{before.get('party_label')}' is already registered under this name")
        if not creating and before is None:
            raise RegisterNotFound("No such party in this project")
        if before is not None and before.get("merged_into_party_key"):
            raise RegisterConflict("This record was merged into another party; change that party instead")
        record = await self._clean(key, payload, before)
        mine = await self._refuse_shared_names(key, slug, record)
        actor, now = _actor(current_user), _now()
        change = {**record, "review_state": ReviewState.REVIEWED.value, "reviewed_by": actor, "reviewed_at": now,
                  "updated_at": now}
        await self.db[PARTY_ROLES].update_one(
            {**key, "party_key": slug},
            {"$set": change, "$setOnInsert": {**key, "party_key": slug, "origin": Origin.PERSON.value, "created_at": now}},
            upsert=True,
        )
        followed, flagged = await self._statements.statements_follow(key, slug, mine, record["party_role"],
                                                                     record["party_label"], now)
        await self.store._revise(
            key, "party_role", slug, await self.store._next_revision(key, "party_role", slug),
            "registered" if before is None else "record_changed", actor_id=actor, origin=Origin.PERSON.value,
            reason=reason, before=before,
            after={**change, "unreviewed_statements_updated": followed, "checked_statements_flagged": flagged},
        )
        letters = await self._reidentify(key, actor=actor)
        await self._publish(key)
        row = await self._party(key, slug)
        return {**self._shown(row), "unreviewed_statements_updated": followed, "checked_statements_flagged": flagged,
                "letters_identified_again": letters}

    async def merge_parties(self, current_user: Any, *, org_id: str, project_id: str, party_key: str,
                            into_party_key: str, reason: str) -> Dict[str, Any]:
        """Two records turn out to be one party: the first becomes names of the second.

        The merged record is kept as history and answers to no name afterwards.
        Its representatives and appointments are not copied: what the surviving
        party holds is what a person recorded for it.
        """
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_ADMIN)
        if str(party_key) == str(into_party_key):
            raise RegisterError("A party cannot be merged into itself")
        source, target = await self._party(key, party_key), await self._party(key, into_party_key)
        if source.get("merged_into_party_key") or target.get("merged_into_party_key"):
            raise RegisterConflict("One of these records was already merged")
        actor, now = _actor(current_user), _now()
        names = sorted({*(target.get("aliases") or []), *matching.names_of(source)})
        await self.db[PARTY_ROLES].update_one(
            {**key, "party_key": source["party_key"]},
            {"$set": {"merged_into_party_key": target["party_key"], "merged_at": now, "merged_by": actor,
                      "active": False, "updated_at": now}},
        )
        await self.db[PARTY_ROLES].update_one(
            {**key, "party_key": target["party_key"]}, {"$set": {"aliases": names, "updated_at": now}},
        )
        for record_id, action, before, after in (
            (source["party_key"], "merged", source, {"merged_into_party_key": target["party_key"]}),
            (target["party_key"], "absorbed", target, {"aliases": names, "absorbed_party_key": source["party_key"]}),
        ):
            await self.store._revise(key, "party_role", record_id, await self.store._next_revision(key, "party_role", record_id),
                                     action, actor_id=actor, origin=Origin.PERSON.value, reason=reason, before=before, after=after)
        merged = await self._party(key, target["party_key"])
        mine = {normalise_party(name) for name in [merged["party_key"], source["party_key"], *matching.names_of(merged)]} - {""}
        # Statements that named the merged record now name the surviving party, under the same rule as any change.
        await self.db[ASSERTIONS].update_many(
            {**key, "asserted_by.party_key": source["party_key"], "review_state": ReviewState.UNREVIEWED.value},
            {"$set": {"asserted_by.party_key": None}},
        )
        followed, flagged = await self._statements.statements_follow(
            key, merged["party_key"], mine, str(merged.get("party_role")), str(merged.get("party_label")), now)
        letters = await self._reidentify(key, actor=actor, moved={source["party_key"]: merged["party_key"]})
        await self._publish(key)
        return {**self._shown(merged), "merged_party_key": source["party_key"],
                "unreviewed_statements_updated": followed, "checked_statements_flagged": flagged,
                "letters_identified_again": letters}

    # ------------------------------------------------------------------ #
    # Sender and recipient of a letter
    # ------------------------------------------------------------------ #
    @staticmethod
    def _side(document: Mapping[str, Any], side: str, parties: Sequence[Mapping[str, Any]], now: datetime) -> Dict[str, Any]:
        found = matching.identify(document.get(_SIDES[side]), parties, on=document.get("date"))
        if side == "sender" and found.get("state") == matching.MATCHED:
            owners = matching.letter_number_owners(document.get("letterNo"), parties)
            if owners and found.get("party_key") not in owners:
                # The name says one party and the letter's own number another: a person decides.
                found = {**found, "state": matching.UNRESOLVED, "party_key": None, "party_label": None,
                         "party_role": PartyRole.UNIDENTIFIED.value,
                         "flags": sorted({*found.get("flags", []), "letter_number_disagrees"})}
        # A proposal is a question for a person. It names no party until a person answers it.
        return {**found, "decided_by": "rule", "identified_at": now}

    @staticmethod
    def _stale(held: Optional[Mapping[str, Any]], document: Mapping[str, Any], side: str) -> bool:
        """A person's answer stands only for the text it was given on."""
        return bool(held) and (held or {}).get("original") != (None if document.get(_SIDES[side]) is None
                                                               else str(document.get(_SIDES[side])))

    def _identification(self, document: Mapping[str, Any], parties: Sequence[Mapping[str, Any]], now: datetime,
                        moved: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
        held = document.get(IDENTIFICATION_FIELD) or {}
        live = {str(row.get("party_key")): row for row in parties}
        out: Dict[str, Any] = {}
        for side in _SIDES:
            mine = dict(held.get(side) or {})
            if mine.get("state") == CONFIRMED and not self._stale(mine, document, side):
                wanted = (moved or {}).get(str(mine.get("party_key")), mine.get("party_key"))
                if wanted is None:
                    out[side] = mine  # a person said: no registered party
                    continue
                row = live.get(str(wanted))
                if row is not None:
                    role, flags = matching.role_on(row, document.get("date"))
                    if mine.get("capacity"):
                        # The capacity a person gave this letter stands while the party still holds that role.
                        if mine["capacity"] in matching.roles_held(row):
                            role, flags = mine["capacity"], [flag for flag in flags if flag != "several_roles_held"]
                        else:
                            flags = [*flags, "capacity_no_longer_held"]
                    out[side] = {**mine, "party_key": str(wanted), "party_label": row.get("party_label"),
                                 "party_role": role,
                                 "flags": sorted(set(flags) | ({"party_inactive"} if not matching.is_active(row) else set()))}
                    continue
            out[side] = self._side(document, side, parties, now)
        return out

    @staticmethod
    def _same(a: Optional[Mapping[str, Any]], b: Mapping[str, Any]) -> bool:
        def core(value: Optional[Mapping[str, Any]]) -> Any:
            return {side: {k: v for k, v in ((value or {}).get(side) or {}).items() if k != "identified_at"} for side in _SIDES}
        return json.dumps(_plain(core(a)), sort_keys=True) == json.dumps(_plain(core(b)), sort_keys=True)

    async def _reidentify(self, key: Mapping[str, str], *, actor: Optional[str] = None,
                          moved: Optional[Mapping[str, str]] = None) -> int:
        """Bring the stored identification of the project's letters in line with the party list.

        Only for letters that already carry one: a project whose letters were
        never identified is changed by ``apply`` alone, after its preview.
        """
        parties = await self._rows(key)
        now, changed = _now(), 0
        query = {**self._documents_of(key), IDENTIFICATION_FIELD: {"$exists": True}}
        async for document in self.db.documents.find(query, {"from": 1, "to": 1, "date": 1, "letterNo": 1, IDENTIFICATION_FIELD: 1}):
            new = self._identification(document, parties, now, moved)
            if self._same(document.get(IDENTIFICATION_FIELD), new):
                continue
            await self.db.documents.update_one({"_id": document["_id"]}, {"$set": {IDENTIFICATION_FIELD: new}})
            changed += 1
        return changed

    async def identify_document(self, document_id: Any) -> Optional[Dict[str, Any]]:
        """After a letter's sender and recipient were read: resolve them against the project's parties.

        Called by document processing. No account is involved and nothing is
        raised: a failure here must not fail an upload. A project with no
        registered party is left alone, and so is a contract upload.
        """
        try:
            document = await self.db.documents.find_one(_document_filter(document_id))
            if not document or document.get("uploadType") == "contract":
                return None
            org = document.get("organization_id") or document.get("organizationId")
            project = document.get("project_id") or document.get("projectId")
            if not org or not project:
                return None
            key = self.store.key(org, project)
            parties = await self._rows(key)
            if not parties:
                return None
            new = self._identification(document, parties, _now())
            if not self._same(document.get(IDENTIFICATION_FIELD), new):
                await self.db.documents.update_one({"_id": document["_id"]}, {"$set": {IDENTIFICATION_FIELD: new}})
                await self._publish(key, [document["_id"]])
            return new
        except Exception as exc:  # noqa: BLE001 - identification never fails document processing
            logger.warning("[contractual_parties] sender and recipient of %s were not identified: %s", document_id, exc)
            return None

    async def _project_document(self, key: Mapping[str, str], document_id: str) -> Dict[str, Any]:
        document = await self.db.documents.find_one({**_document_filter(document_id), **self._documents_of(key)})
        if document is None:
            raise RegisterNotFound("No such letter in this project")
        return document

    async def document_parties(self, current_user: Any, *, org_id: str, project_id: str, document_id: str) -> Dict[str, Any]:
        """Who the sender and recipient of one letter are. Computed for reading when nothing is stored yet."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.DOCUMENT_VIEW)
        document = await self._project_document(key, document_id)
        stored = document.get(IDENTIFICATION_FIELD)
        shown = stored or self._identification(document, await self._rows(key), _now())
        return {"document_id": str(document["_id"]), "letter_no": document.get("letterNo"),
                "as_written": {"sender": document.get("from"), "recipient": document.get("to")},
                "stored": bool(stored), **_plain(shown)}

    async def confirm_document_party(self, current_user: Any, *, org_id: str, project_id: str, document_id: str,
                                     side: str, party_key: Optional[str], save_as_alias: bool, reason: str,
                                     capacity: Optional[str] = None) -> Dict[str, Any]:
        """A person says who the sender or the recipient of a letter is.

        ``party_key`` ``None`` records that the name is no registered party.
        With ``save_as_alias`` the text on the letter becomes a name of the
        party, so later letters with that spelling resolve without asking;
        that changes the party list and needs the right to administer it.
        """
        if side not in _SIDES:
            raise RegisterError("Say whether it is the sender or the recipient")
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        if save_as_alias:
            await self._authorize(current_user, key, Permissions.CHRONOLOGY_ADMIN)
        document = await self._project_document(key, document_id)
        original = document.get(_SIDES[side])
        actor, now = _actor(current_user), _now()
        party = None
        if party_key is not None:
            party = await self._party(key, party_key)
            if party.get("merged_into_party_key"):
                raise RegisterConflict("This record was merged into another party; choose that party")
        elif save_as_alias:
            raise RegisterError("A name can be saved only for a party")
        original_text = _text(original, 300)
        if save_as_alias and (not original_text or not normalise_party(original_text)):
            raise RegisterError("The letter has no name to save")
        if capacity is not None:
            if party is None:
                raise RegisterError("A capacity can be given only with a party")
            if capacity not in matching.roles_held(party):
                raise RegisterConflict("This party is not registered in that role; record the appointment first")
        parties = await self._rows(key)
        held = document.get(IDENTIFICATION_FIELD) or self._identification(document, parties, now)
        before = dict(held.get(side) or {})
        role, flags = matching.role_on(party, document.get("date")) if party else (PartyRole.UNIDENTIFIED.value, [])
        if capacity is not None:
            role, flags = capacity, [flag for flag in flags if flag != "several_roles_held"]
        answer = {
            "capacity": capacity,
            "original": None if original is None else str(original), "normalised": normalise_party(original),
            "state": CONFIRMED, "party_key": party["party_key"] if party else None,
            "party_label": party.get("party_label") if party else None, "party_role": role,
            "method": "person", "score": None, "candidates": before.get("candidates") or [],
            "flags": sorted(set(flags) | ({"party_inactive"} if party and not matching.is_active(party) else set())
                            | (set() if party else {"not_a_registered_party"})),
            "matcher": matching.MATCHER_VERSION, "decided_by": "person", "confirmed_by": actor, "confirmed_at": now,
            "reason": reason, "identified_at": now,
        }
        alias_saved = False
        if party is not None and save_as_alias:
            text = _text(original, 300)
            if not text or not normalise_party(text):
                raise RegisterError("The letter has no name to save")
            if normalise_party(text) not in {normalise_party(name) for name in matching.names_of(party)}:
                candidate = {**party, "aliases": sorted({*(party.get("aliases") or []), text})}
                await self._refuse_shared_names(key, party["party_key"], candidate)
                await self.db[PARTY_ROLES].update_one(
                    {**key, "party_key": party["party_key"]},
                    {"$set": {"aliases": candidate["aliases"], "updated_at": now}},
                )
                await self.store._revise(
                    key, "party_role", party["party_key"],
                    await self.store._next_revision(key, "party_role", party["party_key"]), "alias_saved",
                    actor_id=actor, origin=Origin.PERSON.value, reason=reason,
                    before={"aliases": party.get("aliases") or []},
                    after={"aliases": candidate["aliases"], "alias": text, "from_document_id": str(document["_id"])},
                )
                alias_saved = True
        await self.db.documents.update_one(
            {"_id": document["_id"]}, {"$set": {IDENTIFICATION_FIELD: {**held, side: answer}}},
        )
        await self.store._revise(
            key, "party_role", f"document:{document['_id']}:{side}",
            await self.store._next_revision(key, "party_role", f"document:{document['_id']}:{side}"),
            "letter_party_confirmed", actor_id=actor, origin=Origin.PERSON.value, reason=reason,
            before=before or None, after={k: v for k, v in answer.items() if k != "candidates"},
        )
        letters = await self._reidentify(key, actor=actor) if alias_saved else 0
        if side == "sender" and party is not None:
            # The unchecked statements of this letter follow the person's answer; checked ones are flagged.
            await self._statements_of_letter_follow(key, str(document["_id"]), party, role, now)
        await self._publish(key, None if alias_saved else [document["_id"]])
        return {"document_id": str(document["_id"]), "side": side, "alias_saved": alias_saved,
                "letters_identified_again": letters, **_plain({side: answer})}

    async def _statements_of_letter_follow(self, key: Mapping[str, str], document_id: str, party: Mapping[str, Any],
                                           role: str, now: datetime) -> None:
        holder = {"party_role": role, "party_label": party.get("party_label"), "party_key": party.get("party_key")}
        async for row in self.db[ASSERTIONS].find({**key, "citation.document_id": document_id, "state": "active"}):
            if (row.get("asserted_by") or {}).get("party_key") == holder["party_key"] and \
                    (row.get("asserted_by") or {}).get("party_role") == role:
                continue
            if row.get("review_state") not in (None, ReviewState.UNREVIEWED.value) or row.get("origin") == Origin.PERSON.value:
                await self.db[ASSERTIONS].update_one(
                    {**key, "assertion_id": row["assertion_id"]},
                    {"$addToSet": {"review_flags": "party_role_changed"}, "$set": {"updated_at": now}})
                continue
            flags = sorted(set(row.get("review_flags") or []) - {"unidentified_party", "ambiguous_party", "party_role_unreviewed"})
            await self.db[ASSERTIONS].update_one(
                {**key, "assertion_id": row["assertion_id"], "review_state": ReviewState.UNREVIEWED.value},
                {"$set": {"asserted_by": holder, "review_flags": flags, "updated_at": now}})

    # ------------------------------------------------------------------ #
    # Reconciliation of a whole project: preview, then apply
    # ------------------------------------------------------------------ #
    async def _survey(self, key: Mapping[str, str]) -> Dict[str, Any]:
        parties = await self._rows(key)
        now = _now()
        groups: Dict[Any, Dict[str, Any]] = {}
        changes: List[Any] = []
        totals = {"letters": 0, "would_change": 0, "kept_as_confirmed": 0}
        projection = {"from": 1, "to": 1, "date": 1, "letterNo": 1, IDENTIFICATION_FIELD: 1}
        async for document in self.db.documents.find(self._documents_of(key), projection).limit(_PREVIEW_LIMIT):
            totals["letters"] += 1
            new = self._identification(document, parties, now)
            held = document.get(IDENTIFICATION_FIELD) or {}
            if not self._same(held, new):
                totals["would_change"] += 1
                changes.append((document["_id"], new))
            for side in _SIDES:
                found = new[side]
                label = document.get(_SIDES[side])
                if found.get("decided_by") == "person":
                    totals["kept_as_confirmed"] += 1
                group_key = (side, found.get("normalised") or "", found.get("state"), found.get("party_key"))
                group = groups.setdefault(group_key, {
                    "side": side, "normalised": found.get("normalised") or "", "state": found.get("state"),
                    "party_key": found.get("party_key"), "party_label": found.get("party_label"),
                    "party_role": found.get("party_role"), "method": found.get("method"), "score": found.get("score"),
                    "candidates": found.get("candidates") or [], "flags": set(), "as_written": {}, "letters": 0,
                    "example_document_ids": [], "letters_sample": [],
                })
                group["flags"].update(found.get("flags") or [])
                text = "" if label is None else " ".join(str(label).split())[:300]
                group["as_written"][text] = group["as_written"].get(text, 0) + 1
                group["letters"] += 1
                if len(group["example_document_ids"]) < 3:
                    group["example_document_ids"].append(str(document["_id"]))
                if len(group["letters_sample"]) < _LETTERS_SHOWN:
                    # For a person who answers for one letter: which letters these are.
                    group["letters_sample"].append({"document_id": str(document["_id"]),
                                                    "letter_no": document.get("letterNo"),
                                                    "date": _iso_day(document.get("date"))})
        rows = []
        for group in groups.values():
            rows.append({**group, "flags": sorted(group["flags"]),
                         "as_written": [{"text": text, "letters": count}
                                        for text, count in sorted(group["as_written"].items(), key=lambda item: (-item[1], item[0]))]})
        rows.sort(key=lambda row: (row["side"], {matching.UNRESOLVED: 0, matching.PROPOSED: 1}.get(row["state"], 2),
                                   -row["letters"], row["normalised"]))
        basis = json.dumps(_plain({
            "parties": [{k: v for k, v in row.items() if k not in {"_id", "updated_at", "reviewed_at", "created_at"}}
                        for row in parties],
            "changes": [[str(doc_id), {side: {k: v for k, v in value[side].items() if k != "identified_at"} for side in _SIDES}]
                        for doc_id, value in sorted(changes, key=lambda item: str(item[0]))],
        }), sort_keys=True, default=str)
        return {"groups": rows, "changes": changes, "totals": totals,
                "fingerprint": hashlib.sha256(basis.encode("utf-8")).hexdigest(), "parties": len(parties)}

    async def preview(self, current_user: Any, *, org_id: str, project_id: str) -> Dict[str, Any]:
        """What reconciling the project's letters against its party list would do. Writes nothing."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VIEW)
        survey = await self._survey(key)
        groups = survey["groups"]
        by_state = {state: sum(row["letters"] for row in groups if row["state"] == state)
                    for state in (matching.MATCHED, CONFIRMED, matching.PROPOSED, matching.UNRESOLVED)}
        return {
            "registered_parties": survey["parties"],
            "letters": survey["totals"]["letters"],
            "letters_that_would_change": survey["totals"]["would_change"],
            "sides_by_state": by_state,
            "mappings": [row for row in groups if row["state"] in _RESOLVED],
            "proposed_for_confirmation": [row for row in groups if row["state"] == matching.PROPOSED],
            "unresolved": [row for row in groups if row["state"] == matching.UNRESOLVED],
            "fingerprint": survey["fingerprint"],
            "note": ("Nothing was changed. Applying writes the resolved party beside each letter's sender and recipient; "
                     "the text on the letter is kept as it is. A proposed match names no party until a person confirms it."),
        }

    async def apply(self, current_user: Any, *, org_id: str, project_id: str, fingerprint: str, reason: str) -> Dict[str, Any]:
        """Apply the reconciliation that was previewed, and only that one."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_ADMIN)
        survey = await self._survey(key)
        if survey["fingerprint"] != str(fingerprint):
            raise RegisterConflict("The party list or the letters changed since the preview. Preview again before applying.")
        actor, written = _actor(current_user), 0
        for document_id, value in survey["changes"]:
            result = await self.db.documents.update_one({"_id": document_id}, {"$set": {IDENTIFICATION_FIELD: value}})
            written += result.modified_count
        await self.store._revise(
            key, "party_role", "reconciliation", await self.store._next_revision(key, "party_role", "reconciliation"),
            "reconciliation_applied", actor_id=actor, origin=Origin.PERSON.value, reason=reason,
            after={"fingerprint": survey["fingerprint"], "letters": survey["totals"]["letters"], "letters_written": written},
        )
        await self._publish(key)
        return {"letters": survey["totals"]["letters"], "letters_written": written, "fingerprint": survey["fingerprint"]}

    # ------------------------------------------------------------------ #
    # Graph
    # ------------------------------------------------------------------ #
    async def _publish(self, key: Mapping[str, str], document_ids: Optional[Sequence[Any]] = None) -> None:
        from .party_graph import PartyGraphService

        await PartyGraphService(self.db, self._graph).reconcile(key["organization_id"], key["project_id"], document_ids)
