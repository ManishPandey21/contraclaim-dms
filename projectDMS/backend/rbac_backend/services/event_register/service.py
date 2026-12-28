"""Authorised reads of the event register.

Every read is held to one organisation and one project, checked through
``PolicyService.authorize`` with the chronology permissions, and answers a
record of another project as not found. What a reader is shown beyond the
stored record (the label of each development, the lifecycle of an event, the
state of an obligation, whether a provision may be relied on) is computed
here on each read.

Potential claims are an assessment prepared for the represented party. They
are returned only by their own read and never inside an event.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from ...core.permissions import Permissions
from ...models.event_register import RecordState
from ..decision_documents import DECISIONS, reliance_eligible
from . import lifecycle, scope, views
from .identifiers import graph_key
from .store import (
    ASSERTIONS,
    DEVELOPMENTS,
    EVENTS,
    ISSUES,
    OBLIGATION_INSTANCES,
    POTENTIAL_CLAIMS,
    PROVISION_ENTRIES,
    REVISIONS,
    RegisterError,
    RegisterStore,
    authorised_clauses,
)

__all__ = ["EventRegisterService", "RegisterNotFound"]

_REVISION_KINDS = frozenset(
    {"assertion", "development", "event", "issue", "provision_entry", "obligation_instance", "potential_claim", "party_role"}
)


class RegisterNotFound(LookupError):
    """Not held for this project. Also the answer for a record of another project."""


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items() if key != "_id"}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class EventRegisterService:
    def __init__(self, db: Any, policy_service: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service
        self.store = RegisterStore(db)

    async def _authorize(self, current_user: Any, key: Mapping[str, str],
                         permission: str = Permissions.CHRONOLOGY_VIEW) -> None:
        if self.policy_service is not None:
            await self.policy_service.authorize(
                current_user,
                permission,
                resource_type="event_register",
                organization_id=key["organization_id"],
                project_id=key["project_id"],
            )
        # Asked only after the permission check, so a refusal says nothing
        # about which projects the register is switched on for.
        if not scope.reading_allowed(key["organization_id"], key["project_id"]):
            raise RegisterNotFound("The event register is not switched on for this project")

    async def _rows(self, collection: str, query: Mapping[str, Any], sort: Optional[List[Any]] = None,
                    limit: int = 2000) -> List[Dict[str, Any]]:
        cursor = self.db[collection].find(dict(query))
        if sort:
            cursor = cursor.sort(sort)
        return [row async for row in cursor.limit(limit)]

    # ------------------------------------------------------------------ #
    async def _event_view(self, key: Mapping[str, str], event: Mapping[str, Any], view: str,
                          as_of: Optional[datetime]) -> Optional[Dict[str, Any]]:
        developments = await self._rows(DEVELOPMENTS, {**key, "event_uuid": event["event_uuid"]})
        if as_of is not None:
            developments = [
                row for row in developments
                if (_aware(row.get("recorded_at")) or as_of) <= as_of
                and not ((_aware(row.get("superseded_at")) or datetime.max.replace(tzinfo=timezone.utc)) <= as_of)
            ]
        wanted = sorted({str(row["assertion_id"]) for row in developments if row.get("assertion_id")})
        assertions = {
            row["assertion_id"]: row
            for row in await self._rows(ASSERTIONS, {**key, "assertion_id": {"$in": wanted}})
        } if wanted else {}
        shown = views.select(view, developments, assertions)
        if view != views.LIVE_WORKING and not shown:
            return None
        decision_ids = sorted({str(row["decision_id"]) for row in shown if row.get("decision_id")})
        reliable = [
            row["decision_id"]
            for row in (await self._rows(DECISIONS, {**key, "decision_id": {"$in": decision_ids}}) if decision_ids else [])
            if reliance_eligible(row)
        ]
        instances = await self._rows(OBLIGATION_INSTANCES, {**key, "event_uuid": event["event_uuid"],
                                                           "state": RecordState.ACTIVE.value})
        out = _plain(dict(event))
        out["graph_key"] = graph_key(key["organization_id"], key["project_id"], "event", event["event_uuid"])
        out["view"] = view
        out["developments"] = _plain(shown)
        out["unreviewed_developments"] = sum(1 for row in shown if row["label"]["unreviewed"])
        # Potential claims are deliberately not counted here: this is the shared reading.
        out["lifecycle"] = lifecycle.event_lifecycle(shown, obligation_instances=instances, reliable_decision_ids=reliable)
        return out

    async def list_events(self, current_user: Any, *, org_id: str, project_id: str, view: str = views.LIVE_WORKING,
                          as_of: Optional[datetime] = None) -> Dict[str, Any]:
        if view not in views.VIEWS:
            raise RegisterError("The view is one of: live_working, reviewed, evidence_grade")
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        events = await self._rows(EVENTS, {**key, "state": RecordState.ACTIVE.value}, sort=[("event_code", 1)])
        if as_of is not None:
            events = [row for row in events if (_aware(row.get("created_at")) or as_of) <= as_of]
        items = []
        for event in events:
            shown = await self._event_view(key, event, view, as_of)
            if shown is not None:
                items.append(shown)
        return {"view": view, "as_of": as_of.isoformat() if as_of else None, "items": items, "total": len(items)}

    async def get_event(self, current_user: Any, *, org_id: str, project_id: str, reference: str,
                        view: str = views.LIVE_WORKING) -> Dict[str, Any]:
        if view not in views.VIEWS:
            raise RegisterError("The view is one of: live_working, reviewed, evidence_grade")
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        event = await self.store.resolve_event(key, reference)
        if not event:
            raise RegisterNotFound("No such event in this project")
        shown = await self._event_view(key, event, view, None)
        if shown is None:
            raise RegisterNotFound("The event has nothing in this view yet")
        asked = str(reference).strip()
        shown["requested_reference"] = asked
        shown["reached_through_merge"] = asked not in {event["event_uuid"], event["event_code"]} and asked.upper() != event["event_code"]
        return shown

    async def list_issues(self, current_user: Any, *, org_id: str, project_id: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        rows = await self._rows(ISSUES, {**key, "state": RecordState.ACTIVE.value}, sort=[("title", 1)])
        return {"items": _plain(rows), "total": len(rows)}

    # ------------------------------------------------------------------ #
    async def _entries(self, key: Mapping[str, str]) -> List[Dict[str, Any]]:
        rows = await self._rows(PROVISION_ENTRIES, {**key, "state": RecordState.ACTIVE.value}, sort=[("clause_no", 1)])
        wanted: Dict[str, set] = {}
        for row in rows:
            wanted.setdefault(str(row.get("source_document_id") or ""), set()).add(str(row.get("clause_no") or ""))
        standing_now = await authorised_clauses(self.db, key["organization_id"], key["project_id"], wanted)
        for row in rows:
            fingerprint = standing_now.get(str(row.get("clause_key")))
            current = fingerprint is not None
            # Authorised again after a correction or an amendment: same key, different wording.
            unchanged = current and (not row.get("verified_clause_fingerprint")
                                     or row.get("verified_clause_fingerprint") == fingerprint)
            verified = row.get("review_state") == "verified"
            row["clause_current_and_authorised"] = current
            row["clause_changed_since_verification"] = bool(current and verified and not unchanged)
            row["readable_for_reliance"] = lifecycle.provision_readable_for_reliance(row, bool(current and unchanged))
            row["withheld"] = not row["readable_for_reliance"]
        return rows

    async def list_provisions(self, current_user: Any, *, org_id: str, project_id: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        rows = await self._entries(key)
        return {"items": _plain(rows), "total": len(rows)}

    async def list_obligations(self, current_user: Any, *, org_id: str, project_id: str,
                               as_of: Optional[date] = None) -> Dict[str, Any]:
        """Occurrences of provisions in the project, each with its state on the given day (today by default)."""
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        day = as_of or datetime.now(timezone.utc).date()
        entries = {row["entry_id"]: row for row in await self._entries(key)}
        instances = await self._rows(OBLIGATION_INSTANCES, {**key, "state": RecordState.ACTIVE.value})
        items = []
        for instance in instances:
            entry = entries.get(str(instance.get("entry_id")))
            computed = lifecycle.obligation_state(
                instance, entry, as_of=day, entry_reliable=bool(entry and entry["readable_for_reliance"])
            )
            items.append({**_plain(instance), "computed": computed,
                          "provision": _plain({k: entry.get(k) for k in ("entry_id", "kind", "clause_no", "clause_key",
                                                                         "required_action", "responsible_party")})
                          if entry else None})
        items.sort(key=lambda row: (row["computed"]["due_date"] is None, row["computed"]["due_date"] or ""))
        return {"as_of": day.isoformat(), "items": items, "total": len(items)}

    # ------------------------------------------------------------------ #
    async def list_potential_claims(self, current_user: Any, *, org_id: str, project_id: str) -> Dict[str, Any]:
        """The Potential Claims Register of the represented party.

        Answered only once the project records whom the organisation
        represents; before that there is no party to prepare an assessment for.
        """
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        engagement = await self.db.project_engagements.find_one(dict(key))
        if not engagement:
            return {"represented_party_recorded": False, "items": [], "total": 0}
        rows = await self._rows(POTENTIAL_CLAIMS, {**key, "state": RecordState.ACTIVE.value}, sort=[("created_at", -1)])
        return {
            "represented_party_recorded": True,
            "notice": "Assessments prepared for the represented party. Not submitted, determined or adjudicated claims.",
            "items": _plain(rows),
            "total": len(rows),
        }

    async def revisions(self, current_user: Any, *, org_id: str, project_id: str, record_kind: str,
                        record_id: str) -> Dict[str, Any]:
        if record_kind not in _REVISION_KINDS:
            raise RegisterError("Unknown kind of record")
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        if record_kind == "potential_claim" and not await self.db.project_engagements.find_one(dict(key)):
            raise RegisterNotFound("No history for this record in this project")
        rows = await self._rows(REVISIONS, {**key, "record_kind": record_kind, "record_id": str(record_id)},
                                sort=[("revision", 1)])
        if not rows:
            raise RegisterNotFound("No history for this record in this project")
        return {"items": _plain(rows), "total": len(rows)}
