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
from . import lifecycle, register_views, scope, views
from .identifiers import graph_key
from .store import (
    ASSERTIONS,
    DEVELOPMENTS,
    EVENTS,
    ISSUES,
    OBLIGATION_INSTANCES,
    PROVISION_ENTRIES,
    RECORD_LINKS,
    REVISIONS,
    RegisterError,
    RegisterStore,
    authorised_clauses,
)

__all__ = ["EventRegisterService", "RegisterNotFound"]

_REVISION_KINDS = frozenset(
    {"assertion", "development", "event", "issue", "provision_entry", "obligation_instance", "potential_claim", "party_role",
     "record_link"}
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
    # The thirteen views and the chronology as of a date (Phase 4)
    # ------------------------------------------------------------------ #
    async def _read_events(self, key: Mapping[str, str], reading: str, as_of_date: Optional[date],
                           day: date) -> Dict[str, List[Dict[str, Any]]]:
        """Every active event through one reading, each development with what the views group by."""
        events = await self._rows(EVENTS, {**key, "state": RecordState.ACTIVE.value}, sort=[("event_code", 1)])
        developments = await self._rows(DEVELOPMENTS, dict(key), limit=20000)
        if as_of_date is not None:
            history: Dict[str, List[Dict[str, Any]]] = {}
            for revision in await self._rows(REVISIONS, {**key, "record_kind": "development"}, limit=100000):
                history.setdefault(str(revision["record_id"]), []).append(revision)
            recorded = [_aware(d.get("recorded_at")) for d in developments]
            started = min((r for r in recorded if r is not None), default=None)
            stood = (register_views.as_it_stood(d, history.get(str(d["development_id"]), []), as_of_date,
                                                started.date() if started else None)
                     for d in developments)
            developments = [d for d in stood if d is not None]
        wanted = sorted({str(d["assertion_id"]) for d in developments if d.get("assertion_id")})
        assertions = {
            row["assertion_id"]: row
            for row in (await self._rows(ASSERTIONS, {**key, "assertion_id": {"$in": wanted}}, limit=20000) if wanted else [])
        }
        if as_of_date is not None:
            end_of_day = datetime.combine(as_of_date, datetime.max.time(), tzinfo=timezone.utc)
            for assertion in assertions.values():
                # The statement as it stood: current then, and reviewed only if a person had reviewed it by then.
                assertion["state"] = RecordState.ACTIVE.value
                if (_aware(assertion.get("reviewed_at")) or end_of_day) > end_of_day or not assertion.get("reviewed_at"):
                    assertion["review_state"] = "unreviewed"
        decision_ids = sorted({str(d["decision_id"]) for d in developments if d.get("decision_id")})
        reliable = {
            row["decision_id"]
            for row in (await self._rows(DECISIONS, {**key, "decision_id": {"$in": decision_ids}}) if decision_ids else [])
            if reliance_eligible(row)
        }
        entries = {row["entry_id"]: row for row in await self._entries(key)}
        obligations: Dict[str, List[Dict[str, Any]]] = {}
        for instance in await self._rows(OBLIGATION_INSTANCES, {**key, "state": RecordState.ACTIVE.value}):
            entry = entries.get(str(instance.get("entry_id")))
            obligations.setdefault(str(instance.get("event_uuid")), []).append({
                **_plain(instance),
                "computed": lifecycle.obligation_state(
                    instance, entry, as_of=day, entry_reliable=bool(entry and entry["readable_for_reliance"])),
                "provision": _plain({k: entry.get(k) for k in ("entry_id", "kind", "clause_no", "required_action",
                                                               "responsible_party")}) if entry else None,
            })
        by_event: Dict[str, List[Dict[str, Any]]] = {}
        for development in developments:
            by_event.setdefault(str(development.get("event_uuid")), []).append(development)
        # Links to claims and variations, as far as this reading goes: every proposal in the live working
        # reading, only what a person has checked in the reviewed one, only what two have in the evidence-grade one.
        accepted = {views.LIVE_WORKING: None, views.REVIEWED: {"reviewed", "verified"}}.get(reading, {"verified"})
        links_until = (datetime.combine(as_of_date, datetime.max.time(), tzinfo=timezone.utc)
                      if as_of_date is not None else None)
        record_links: Dict[str, List[Dict[str, Any]]] = {}
        for link in await self._rows(RECORD_LINKS, {**key, "state": RecordState.ACTIVE.value}, limit=20000):
            if accepted is not None and link.get("review_state") not in accepted:
                continue
            if links_until is not None and (_aware(link.get("created_at")) or links_until) > links_until:
                continue
            record_links.setdefault(str(link["event_uuid"]), []).append(_plain({
                name: link.get(name) for name in ("link_id", "target_type", "target_id", "relation", "origin",
                                                  "proposed_by", "review_state")}))
        shown_events: List[Dict[str, Any]] = []
        discovered: List[Dict[str, Any]] = []
        for event in events:
            rows = views.select(reading, by_event.get(event["event_uuid"], []), assertions)
            for row in rows:
                assertion = assertions.get(str(row.get("assertion_id") or "")) or {}
                row["issue_codes"] = list(assertion.get("issue_codes") or [])
                row["links"] = [
                    {"target_type": ref.get("target_type"), "target_id": ref.get("target_id")}
                    for ref in assertion.get("references") or [] if ref.get("target_type") and ref.get("target_id")
                ]
                row["decision_reliable"] = bool(row.get("decision_id") and row["decision_id"] in reliable)
            later = [row for row in rows if row.get("subsequently_discovered")]
            rows = [row for row in rows if not row.get("subsequently_discovered")]
            base = _plain({k: v for k, v in event.items() if k != "_id"})
            base["record_links"] = record_links.get(event["event_uuid"], [])
            if rows:
                shown_events.append({**base, "developments": _plain(rows),
                                     "unreviewed_developments": sum(1 for r in rows if r["label"]["unreviewed"]),
                                     "obligations": obligations.get(event["event_uuid"], []) if as_of_date is None else []})
            if later:
                discovered.append({**base, "developments": _plain(later)})
        return {"events": shown_events, "subsequently_discovered": discovered}

    async def list_views(self, current_user: Any, *, org_id: str, project_id: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        return {"items": register_views.catalogue(), "readings": sorted(views.VIEWS)}

    async def read_view(self, current_user: Any, *, org_id: str, project_id: str, view_key: str,
                        reading: str = views.LIVE_WORKING, as_of_date: Optional[date] = None,
                        reference: Optional[str] = None, group: Optional[str] = None) -> Dict[str, Any]:
        """One of the thirteen views, through one reading, today or as the chronology stood on a day."""
        if view_key not in register_views.VIEW_KEYS:
            raise RegisterNotFound("No such view")
        if reading not in views.VIEWS:
            raise RegisterError("The reading is one of: live_working, reviewed, evidence_grade")
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        today = datetime.now(timezone.utc).date()
        if as_of_date is not None and as_of_date > today:
            raise RegisterError("The date is in the future")
        if view_key == "event" and reference:
            resolved = await self.store.resolve_event(key, reference)
            reference = resolved["event_code"] if resolved else reference
        read = await self._read_events(key, reading, as_of_date, as_of_date or today)
        groups = register_views.arrange(view_key, read["events"], reference=reference, group=group)
        out: Dict[str, Any] = {
            "view": view_key, "reading": reading, "as_of_date": as_of_date.isoformat() if as_of_date else None,
            "groups": groups, "total": sum(int(g.get("total") or 0) for g in groups),
        }
        if as_of_date is not None:
            # Dated on or before the day, but not in the system until later: shown apart.
            out["subsequently_discovered"] = register_views.arrange(
                "correspondence", read["subsequently_discovered"])[0]["developments"]
            out["note"] = ("Developments whose documents are dated on or before this day, with the review they had "
                           "by the end of it. Deadlines are not computed for a past day in this view.")
        return out

    # ------------------------------------------------------------------ #
    async def revisions(self, current_user: Any, *, org_id: str, project_id: str, record_kind: str,
                        record_id: str) -> Dict[str, Any]:
        if record_kind not in _REVISION_KINDS:
            raise RegisterError("Unknown kind of record")
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key)
        if record_kind == "potential_claim":
            # The history of a potential claim is read as the claim is: under the claims permission, and only
            # while the project records whom the organisation represents.
            if self.policy_service is not None:
                await self.policy_service.authorize(
                    current_user, Permissions.CLAIM_VIEW, resource_type="potential_claim",
                    organization_id=key["organization_id"], project_id=key["project_id"])
            if not await self.db.project_engagements.find_one(dict(key)):
                raise RegisterNotFound("No history for this record in this project")
        rows = await self._rows(REVISIONS, {**key, "record_kind": record_kind, "record_id": str(record_id)},
                                sort=[("revision", 1)])
        if not rows:
            raise RegisterNotFound("No history for this record in this project")
        return {"items": _plain(rows), "total": len(rows)}
