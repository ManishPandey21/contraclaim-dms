"""Links between events and claims or variations, and the Potential Claims Register (Phase 5).

Two different things, kept apart on purpose.

**A link** says that an event has to do with a claim or a variation the
project already holds. It is part of the shared, neutral register. It is a
proposal with an author until a person reviews it, and its wording never goes
beyond "relates to", "supports", "rebuts" or "indicates potential ...":
linking an event to a claim does not establish entitlement, causation or
responsibility, and no relation exists that says so. A link is its own
record; it is not written to ``event_links``, whose approved rows travel to
drafting as verified evidence.

**A potential claim** is an early-warning assessment prepared for the party
the organisation represents on the project. It is not part of the shared
register: no event, view, link or lifecycle shows it, it is read and written
under the claims permissions and not the chronology ones, and only while the
project records whom the organisation represents. Its perspective follows
that record and cannot be chosen against it. It is an assessment with an
author; it becomes a submitted claim only by pointing at a claim that exists.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from bson import ObjectId
from bson.errors import InvalidId

from ...core.permissions import Permissions
from ...models.event_register import Origin, RecordState, ReviewState, assert_storable
from . import identifiers, register_graph, scope
from .service import RegisterNotFound, _plain
from .store import (
    DEVELOPMENTS, ISSUES, POTENTIAL_CLAIMS, PROVISION_ENTRIES, RECORD_LINKS, RegisterConflict, RegisterError,
    RegisterStore,
)

__all__ = ["ClaimService", "LINK_TARGETS", "PERSPECTIVE_OF", "RELATIONS"]

#: What an event can be linked to, and the collection that holds it.
LINK_TARGETS = {"claim": "claims", "variation": "variations"}
#: The whole vocabulary. Nothing here says caused, established, entitled or responsible.
RELATIONS = (
    "relates_to", "supports_claim", "rebuts_claim", "indicates_potential_cause_of_delay",
    "indicates_potential_cause_of_variation", "indicates_potential_breach", "indicates_potential_entitlement",
)
#: The perspective a potential claim takes, by the party the organisation represents.
PERSPECTIVE_OF = {"contractor": "contractor_claim", "subcontractor": "contractor_claim", "employer": "employer_counterclaim"}
_LIST_FIELDS = ("evidence_gaps", "recommended_actions")
_TEXT_LIMIT = 1000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _actor(current_user: Any) -> str:
    return str(getattr(current_user, "id", None) or getattr(current_user, "user_id", None) or "")


def _reason(actor: str, reason: Any, what: str) -> str:
    text = str(reason or "").strip()
    if not actor or len(text) < 10:
        raise RegisterError(f"{what} is made by a named person, with a reason of at least 10 characters")
    return text


def _ids(value: str) -> List[Any]:
    out: List[Any] = [value]
    try:
        out.append(ObjectId(value))
    except (InvalidId, TypeError):
        pass
    return out


class ClaimService:
    def __init__(self, db: Any, policy_service: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service
        self.store = RegisterStore(db)

    async def _authorize(self, current_user: Any, key: Mapping[str, str], permission: str,
                         resource_type: str = "event_register") -> None:
        if self.policy_service is not None:
            await self.policy_service.authorize(
                current_user, permission, resource_type=resource_type,
                organization_id=key["organization_id"], project_id=key["project_id"],
            )
        if not scope.reading_allowed(key["organization_id"], key["project_id"]):
            raise RegisterNotFound("The event register is not switched on for this project")

    async def _event(self, key: Mapping[str, str], reference: str) -> Dict[str, Any]:
        row = await self.store.resolve_event(key, reference)
        if not row or row.get("state") != RecordState.ACTIVE.value:
            raise RegisterNotFound("No such event in this project")
        return row

    async def _target(self, key: Mapping[str, str], target_type: str, target_id: str) -> Dict[str, Any]:
        """The claim or variation, which must be of this organisation and this project."""
        collection = LINK_TARGETS.get(target_type)
        if not collection:
            raise RegisterError("An event is linked to one of: " + ", ".join(sorted(LINK_TARGETS)))
        row = await self.db[collection].find_one({"_id": {"$in": _ids(str(target_id))}})
        if (not row or str(row.get("organization_id") or "") != key["organization_id"]
                or str(row.get("project_id") or "") != key["project_id"]):
            raise RegisterNotFound(f"No such {target_type} in this project")
        return row

    # ------------------------------------------------------------------ #
    # Links between an event and a claim or a variation
    # ------------------------------------------------------------------ #
    async def link(self, current_user: Any, *, org_id: str, project_id: str, reference: str, target_type: str,
                   target_id: str, relation: str, basis_development_ids: Sequence[str] = (),
                   note: Optional[str] = None) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        if relation not in RELATIONS:
            raise RegisterError("The relation is one of: " + ", ".join(RELATIONS))
        event = await self._event(key, reference)
        target = await self._target(key, target_type, target_id)
        basis = [str(value) for value in dict.fromkeys(basis_development_ids or [])]
        if basis:
            held = await self.db[DEVELOPMENTS].count_documents(
                {**key, "event_uuid": event["event_uuid"], "development_id": {"$in": basis},
                 "state": RecordState.ACTIVE.value})
            if held != len(basis):
                raise RegisterError("Every development relied on must be an active development of the event")
        same = {**key, "event_uuid": event["event_uuid"], "target_type": target_type, "target_id": str(target["_id"]),
                "relation": relation, "state": RecordState.ACTIVE.value}
        if await self.db[RECORD_LINKS].find_one(same):
            raise RegisterConflict("The event already has this link")
        now, actor = _now(), _actor(current_user)
        text = (str(note).strip()[:_TEXT_LIMIT] or None) if note else None
        row = {
            **same, "link_id": identifiers.new_uuid(), "origin": Origin.PERSON.value, "proposed_by": actor,
            "basis_development_ids": basis, "note": text,
            "review_state": ReviewState.UNREVIEWED.value, "revision": 1, "created_at": now, "updated_at": now,
        }
        assert_storable(row)
        await self.db[RECORD_LINKS].insert_one(dict(row))
        await self.store._revise(key, "record_link", row["link_id"], 1, "linked", actor_id=actor,
                                 origin=Origin.PERSON.value, reason=text, after=row)
        await register_graph.after_change(self.db, key, [event["event_uuid"]])
        return self._link_out(row)

    @staticmethod
    def _link_out(row: Mapping[str, Any]) -> Dict[str, Any]:
        out = _plain(dict(row))
        out["what_this_is"] = ("A link proposed or checked by a person. It does not establish entitlement, "
                               "causation or responsibility.")
        return out

    async def _link(self, key: Mapping[str, str], link_id: str) -> Dict[str, Any]:
        row = await self.db[RECORD_LINKS].find_one({**key, "link_id": str(link_id)})
        if not row:
            raise RegisterNotFound("No such link in this project")
        return row

    async def list_links(self, current_user: Any, *, org_id: str, project_id: str, reference: Optional[str] = None,
                         target_type: Optional[str] = None, target_id: Optional[str] = None) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VIEW)
        query: Dict[str, Any] = {**key, "state": RecordState.ACTIVE.value}
        if reference:
            query["event_uuid"] = (await self._event(key, reference))["event_uuid"]
        if target_type:
            query["target_type"] = target_type
        if target_id:
            query["target_id"] = str(target_id)
        rows = [row async for row in self.db[RECORD_LINKS].find(query).sort([("created_at", 1)]).limit(2000)]
        return {"items": [self._link_out(row) for row in rows], "total": len(rows)}

    async def review_link(self, current_user: Any, *, org_id: str, project_id: str, link_id: str,
                          note: Optional[str] = None, verify: bool = False) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VERIFY if verify else Permissions.CHRONOLOGY_EDIT)
        row = await self._link(key, link_id)
        if row.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("The link is no longer active")
        result = await self.store.record_review(
            key, collection=RECORD_LINKS, id_field="link_id", record_id=row["link_id"], kind="record_link",
            actor_id=_actor(current_user), verify=verify, note=note)
        await register_graph.after_change(self.db, key, [row.get("event_uuid")])
        return self._link_out(result)

    async def withdraw_link(self, current_user: Any, *, org_id: str, project_id: str, link_id: str,
                            reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        actor = _actor(current_user)
        why = _reason(actor, reason, "A withdrawal")
        row = await self._link(key, link_id)
        now = _now()
        change = {"state": RecordState.WITHDRAWN.value, "withdrawn_by": actor, "withdrawn_at": now, "withdrawal_reason": why}
        updated = await self.db[RECORD_LINKS].update_one(
            {**key, "link_id": row["link_id"], "state": RecordState.ACTIVE.value},
            {"$set": {**change, "updated_at": now}, "$inc": {"revision": 1}})
        if not updated.modified_count:
            raise RegisterConflict("The link is no longer active")
        await self.store._revise(key, "record_link", row["link_id"],
                                 await self.store._next_revision(key, "record_link", row["link_id"]), "withdrawn",
                                 actor_id=actor, origin=Origin.PERSON.value, reason=why,
                                 before={"state": row.get("state")}, after=change)
        await register_graph.after_change(self.db, key, [row.get("event_uuid")])
        return self._link_out(await self._link(key, link_id))

    # ------------------------------------------------------------------ #
    # The Potential Claims Register
    # ------------------------------------------------------------------ #
    async def _engagement(self, key: Mapping[str, str]) -> Dict[str, Any]:
        """Whom the organisation represents on the project. Without that record there is no register."""
        record = await self.db.project_engagements.find_one(dict(key))
        if not record or not record.get("represented_party"):
            raise RegisterConflict(
                "Record whom your organisation represents on this project first; a potential claim is prepared for that party")
        return record

    @staticmethod
    def _perspective(engagement: Mapping[str, Any]) -> str:
        party = str(getattr(engagement.get("represented_party"), "value", engagement.get("represented_party")) or "")
        perspective = PERSPECTIVE_OF.get(party)
        if not perspective:
            raise RegisterConflict(
                f"A potential claim is prepared for a Contractor or an Employer; this project records '{party}'")
        return perspective

    async def _checked_references(self, key: Mapping[str, str], body: Mapping[str, Any]) -> Dict[str, List[str]]:
        """Every record a potential claim names must be of this project."""
        out: Dict[str, List[str]] = {}
        events = []
        for reference in dict.fromkeys(body.get("event_references") or []):
            events.append((await self._event(key, str(reference)))["event_uuid"])
        out["event_uuids"] = events
        for field, collection, id_field in (
            ("issue_uuids", ISSUES, "issue_uuid"), ("provision_entry_ids", PROVISION_ENTRIES, "entry_id"),
            ("supporting_development_ids", DEVELOPMENTS, "development_id"),
            ("contrary_development_ids", DEVELOPMENTS, "development_id"),
        ):
            wanted = [str(value) for value in dict.fromkeys(body.get(field) or [])]
            if wanted and await self.db[collection].count_documents({**key, id_field: {"$in": wanted}}) != len(wanted):
                raise RegisterError(f"Every entry of {field} must be a record of this project")
            out[field] = wanted
        return out

    @staticmethod
    def _exposure(values: Any, actor: str, now: datetime, represented: str) -> List[Dict[str, Any]]:
        out = []
        for item in values or []:
            out.append({"value": float(item["value"]), "unit": str(item["unit"]).strip()[:40], "basis": "assessed",
                        "stated_by": {"party_role": represented}, "entered_by": actor, "entered_at": now,
                        "note": (str(item.get("note") or "").strip()[:_TEXT_LIMIT] or None)})
        return out

    def _potential_out(self, row: Mapping[str, Any], engagement: Mapping[str, Any]) -> Dict[str, Any]:
        out = _plain(dict(row))
        current = int(engagement.get("revision") or 0)
        out["prepared_under_current_record"] = int(row.get("represented_party_revision") or 0) == current
        out["what_this_is"] = ("An assessment prepared for the represented party. Not a submitted, determined, "
                               "settled or adjudicated claim.")
        return out

    async def list_potential_claims(self, current_user: Any, *, org_id: str, project_id: str,
                                    include_earlier: bool = False) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CLAIM_VIEW, "potential_claim")
        engagement = await self.db.project_engagements.find_one(dict(key))
        if not engagement or not engagement.get("represented_party"):
            return {"represented_party_recorded": False, "items": [], "total": 0}
        rows = [row async for row in self.db[POTENTIAL_CLAIMS].find(
            {**key, "state": RecordState.ACTIVE.value}).sort([("created_at", -1)]).limit(2000)]
        shown = [self._potential_out(row, engagement) for row in rows]
        # An assessment prepared while the organisation represented someone else is kept, and not shown by default.
        earlier = sum(1 for row in shown if not row["prepared_under_current_record"])
        if not include_earlier:
            shown = [row for row in shown if row["prepared_under_current_record"]]
        return {
            "represented_party_recorded": True, "represented_party": _plain(engagement.get("represented_party")),
            "notice": "Assessments prepared for the represented party. Not submitted, determined or adjudicated claims.",
            "prepared_under_an_earlier_record": earlier, "items": shown, "total": len(shown),
        }

    async def create_potential_claim(self, current_user: Any, *, org_id: str, project_id: str,
                                     body: Mapping[str, Any]) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CLAIM_ASSESS, "potential_claim")
        engagement = await self._engagement(key)
        perspective = self._perspective(engagement)
        now, actor = _now(), _actor(current_user)
        if not actor:
            raise RegisterError("A potential claim is prepared by a named person")
        represented = str(getattr(engagement["represented_party"], "value", engagement["represented_party"]))
        row = {
            **key, "potential_claim_uuid": identifiers.new_uuid(), "perspective": perspective,
            "represented_party_revision": int(engagement.get("revision") or 0),
            "title": str(body.get("title") or "").strip(), **await self._checked_references(key, body),
            "obligation_instance_ids": [],
            "potential_time_exposure": self._exposure(body.get("potential_time_exposure"), actor, now, represented),
            "potential_cost_exposure": self._exposure(body.get("potential_cost_exposure"), actor, now, represented),
            **{field: [str(v).strip()[:_TEXT_LIMIT] for v in body.get(field) or [] if str(v).strip()] for field in _LIST_FIELDS},
            "linked_claim_id": None, "origin": Origin.PERSON.value, "assessed_by": actor,
            "review_state": ReviewState.UNREVIEWED.value, "state": RecordState.ACTIVE.value, "revision": 1,
            "created_at": now, "updated_at": now,
        }
        if not row["title"]:
            raise RegisterError("A potential claim needs a title")
        assert_storable(row)
        await self.db[POTENTIAL_CLAIMS].insert_one(dict(row))
        await self.store._revise(key, "potential_claim", str(row["potential_claim_uuid"]), 1, "created", actor_id=actor,
                                 origin=Origin.PERSON.value, after=row)
        return self._potential_out(row, engagement)

    async def _potential(self, key: Mapping[str, str], potential_claim_uuid: str) -> Dict[str, Any]:
        row = await self.db[POTENTIAL_CLAIMS].find_one({**key, "potential_claim_uuid": str(potential_claim_uuid)})
        if not row:
            raise RegisterNotFound("No such potential claim in this project")
        return row

    async def _change(self, key: Mapping[str, str], row: Mapping[str, Any], change: Mapping[str, Any], action: str,
                      actor: str, reason: Optional[str]) -> Dict[str, Any]:
        assert_storable(dict(change))
        revision = int(row.get("revision") or 1) + 1
        updated = await self.db[POTENTIAL_CLAIMS].update_one(
            {**key, "potential_claim_uuid": row["potential_claim_uuid"], "revision": row.get("revision")},
            {"$set": {**change, "revision": revision, "updated_at": _now()}})
        if not updated.modified_count:
            raise RegisterConflict("The potential claim changed while it was being changed; read it again")
        await self.store._revise(key, "potential_claim", row["potential_claim_uuid"], revision, action, actor_id=actor,
                                 origin=Origin.PERSON.value, reason=reason,
                                 before={name: row.get(name) for name in change}, after=dict(change))
        return await self._potential(key, row["potential_claim_uuid"])

    async def update_potential_claim(self, current_user: Any, *, org_id: str, project_id: str,
                                     potential_claim_uuid: str, body: Mapping[str, Any], reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CLAIM_ASSESS, "potential_claim")
        engagement = await self._engagement(key)
        actor = _actor(current_user)
        why = _reason(actor, reason, "A change")
        row = await self._potential(key, potential_claim_uuid)
        if row.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("The potential claim is no longer active")
        if int(row.get("represented_party_revision") or 0) != int(engagement.get("revision") or 0):
            raise RegisterConflict(
                "This assessment was prepared under an earlier record of the represented party; prepare a new one")
        now = _now()
        represented = str(getattr(engagement["represented_party"], "value", engagement["represented_party"]))
        change: Dict[str, Any] = {}
        if "title" in body:
            change["title"] = str(body.get("title") or "").strip()
            if not change["title"]:
                raise RegisterError("A potential claim needs a title")
        references = await self._checked_references(key, body)
        for name, source in (("event_uuids", "event_references"), ("issue_uuids", "issue_uuids"),
                             ("provision_entry_ids", "provision_entry_ids"),
                             ("supporting_development_ids", "supporting_development_ids"),
                             ("contrary_development_ids", "contrary_development_ids")):
            if source in body:
                change[name] = references[name]
        for name in ("potential_time_exposure", "potential_cost_exposure"):
            if name in body:
                change[name] = self._exposure(body.get(name), actor, now, represented)
        for name in _LIST_FIELDS:
            if name in body:
                change[name] = [str(v).strip()[:_TEXT_LIMIT] for v in body.get(name) or [] if str(v).strip()]
        if not change:
            return self._potential_out(row, engagement)
        # A changed assessment is a new assessment: an earlier check does not cover it.
        change.update({"review_state": ReviewState.UNREVIEWED.value, "reviewed_by": None, "reviewed_at": None})
        return self._potential_out(await self._change(key, row, change, "changed", actor, why), engagement)

    async def review_potential_claim(self, current_user: Any, *, org_id: str, project_id: str,
                                     potential_claim_uuid: str, note: Optional[str] = None) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CLAIM_ASSESS, "potential_claim")
        engagement = await self._engagement(key)
        actor = _actor(current_user)
        row = await self._potential(key, potential_claim_uuid)
        if row.get("state") != RecordState.ACTIVE.value or row.get("review_state") != ReviewState.UNREVIEWED.value:
            raise RegisterConflict("The potential claim is not waiting for a review")
        if str(row.get("assessed_by") or "") == actor:
            raise RegisterConflict("A potential claim is reviewed by a different person from the one who prepared it")
        change = {"review_state": ReviewState.REVIEWED.value, "reviewed_by": actor, "reviewed_at": _now()}
        return self._potential_out(await self._change(key, row, change, "reviewed", actor, note), engagement)

    async def withdraw_potential_claim(self, current_user: Any, *, org_id: str, project_id: str,
                                       potential_claim_uuid: str, reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CLAIM_ASSESS, "potential_claim")
        engagement = await self._engagement(key)
        actor = _actor(current_user)
        why = _reason(actor, reason, "A withdrawal")
        row = await self._potential(key, potential_claim_uuid)
        if row.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("The potential claim is no longer active")
        return self._potential_out(
            await self._change(key, row, {"state": RecordState.WITHDRAWN.value}, "withdrawn", actor, why), engagement)

    async def link_submitted_claim(self, current_user: Any, *, org_id: str, project_id: str,
                                   potential_claim_uuid: str, claim_id: str, reason: str) -> Dict[str, Any]:
        """Point the assessment at the claim that was actually submitted. The claim itself is not changed."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CLAIM_ASSESS, "potential_claim")
        engagement = await self._engagement(key)
        actor = _actor(current_user)
        why = _reason(actor, reason, "A link to a submitted claim")
        row = await self._potential(key, potential_claim_uuid)
        if row.get("state") != RecordState.ACTIVE.value:
            raise RegisterConflict("The potential claim is no longer active")
        claim = await self._target(key, "claim", claim_id)
        return self._potential_out(
            await self._change(key, row, {"linked_claim_id": str(claim["_id"])}, "linked_to_submitted_claim", actor, why),
            engagement)
