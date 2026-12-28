"""What a reviewer does to the register (Phase 6).

A reviewer checks, corrects and rearranges. Nothing here lets a person say
who is right:

* "reviewed" records that one named person compared the entry with its source
  and "verified" that a second, different person confirmed it. Neither says the
  statement behind it is true;
* a correction changes how an event is described, never a responsibility,
  an entitlement or an outcome, which the records refuse to store;
* a rejected development leaves every reading and stays on record;
* merge, unmerge, split and move change which event a development belongs
  to. Each is made by a named person with a reason, is written to the history
  of every record it touches, and can be undone. Event IDs are never reused:
  a merged event's ID keeps leading to the event it joined, and comes back
  with an unmerge.

Every action is held to the selected organisation and project and to the
pilot list, exactly as reading is.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence

from ...core.permissions import Permissions
from . import register_graph, scope
from .service import RegisterNotFound, _plain
from .store import DEVELOPMENTS, EVENTS, RegisterStore

__all__ = ["ReviewService"]


def _actor(current_user: Any) -> str:
    return str(getattr(current_user, "id", None) or getattr(current_user, "user_id", None) or "")


class ReviewService:
    def __init__(self, db: Any, policy_service: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service
        self.store = RegisterStore(db)

    async def _authorize(self, current_user: Any, key: Mapping[str, str], permission: str) -> None:
        if self.policy_service is not None:
            await self.policy_service.authorize(
                current_user, permission, resource_type="event_register",
                organization_id=key["organization_id"], project_id=key["project_id"],
            )
        if not scope.reading_allowed(key["organization_id"], key["project_id"]):
            raise RegisterNotFound("The event register is not switched on for this project")

    async def _event(self, key: Mapping[str, str], reference: str, *, follow_merges: bool = True) -> Dict[str, Any]:
        """The event a code or identifier names. ``follow_merges`` off returns the named record itself."""
        if follow_merges:
            row = await self.store.resolve_event(key, reference)
        else:
            wanted = str(reference or "").strip()
            row = await self.db[EVENTS].find_one({**key, "$or": [{"event_uuid": wanted}, {"event_code": wanted.upper()}]})
        if not row:
            raise RegisterNotFound("No such event in this project")
        return row

    async def _development(self, key: Mapping[str, str], development_id: str) -> Dict[str, Any]:
        row = await self.db[DEVELOPMENTS].find_one({**key, "development_id": str(development_id)})
        if not row:
            raise RegisterNotFound("No such development in this project")
        return row

    # ------------------------------------------------------------------ #
    # Checking
    # ------------------------------------------------------------------ #
    async def review_event(self, current_user: Any, *, org_id: str, project_id: str, reference: str,
                           note: Optional[str] = None, verify: bool = False) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VERIFY if verify else Permissions.CHRONOLOGY_EDIT)
        event = await self._event(key, reference)
        result = await self.store.record_review(
            key, collection=EVENTS, id_field="event_uuid", record_id=event["event_uuid"], kind="event",
            actor_id=_actor(current_user), verify=verify, note=note)
        await register_graph.after_change(self.db, key, [event["event_uuid"]])
        return _plain(result)

    async def review_development(self, current_user: Any, *, org_id: str, project_id: str, development_id: str,
                                 note: Optional[str] = None, verify: bool = False) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_VERIFY if verify else Permissions.CHRONOLOGY_EDIT)
        row = await self._development(key, development_id)
        result = await self.store.record_review(
            key, collection=DEVELOPMENTS, id_field="development_id", record_id=row["development_id"],
            kind="development", actor_id=_actor(current_user), verify=verify, note=note)
        await register_graph.after_change(self.db, key, [row.get("event_uuid")])
        return _plain(result)

    async def reject_development(self, current_user: Any, *, org_id: str, project_id: str, development_id: str,
                                 reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        row = await self._development(key, development_id)
        result = await self.store.withdraw_development(
            key, development_id=row["development_id"], actor_id=_actor(current_user), reason=reason)
        await register_graph.after_change(self.db, key, [row.get("event_uuid")])
        return _plain(result)

    async def restore_development(self, current_user: Any, *, org_id: str, project_id: str, development_id: str,
                                  reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        row = await self._development(key, development_id)
        result = await self.store.restore_development(
            key, development_id=row["development_id"], actor_id=_actor(current_user), reason=reason)
        await register_graph.after_change(self.db, key, [row.get("event_uuid")])
        return _plain(result)

    # ------------------------------------------------------------------ #
    # Correcting and rearranging
    # ------------------------------------------------------------------ #
    async def correct_event(self, current_user: Any, *, org_id: str, project_id: str, reference: str,
                            changes: Mapping[str, Any], reason: str,
                            expected_revision: Optional[int] = None) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        event = await self._event(key, reference)
        result = await self.store.edit_event(
            key, event_uuid=event["event_uuid"], changes=changes, actor_id=_actor(current_user), reason=reason,
            expected_revision=expected_revision)
        await register_graph.after_change(self.db, key, [event["event_uuid"]])
        return _plain(result)

    async def merge_event(self, current_user: Any, *, org_id: str, project_id: str, reference: str,
                          into_reference: str, reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        absorbed = await self._event(key, reference)
        target = await self._event(key, into_reference)
        result = await self.store.merge_events(
            key, absorbed_uuid=absorbed["event_uuid"], into_uuid=target["event_uuid"],
            actor_id=_actor(current_user), reason=reason)
        await register_graph.after_change(self.db, key, [absorbed["event_uuid"], target["event_uuid"]])
        return _plain(result)

    async def unmerge_event(self, current_user: Any, *, org_id: str, project_id: str, reference: str,
                            reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        absorbed = await self._event(key, reference, follow_merges=False)
        result = await self.store.unmerge_event(
            key, absorbed_uuid=absorbed["event_uuid"], actor_id=_actor(current_user), reason=reason)
        await register_graph.after_change(self.db, key, [absorbed["event_uuid"], absorbed.get("merged_into_event_uuid")])
        return _plain(result)

    async def split_event(self, current_user: Any, *, org_id: str, project_id: str, reference: str,
                          development_ids: Sequence[str], title: str, reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        event = await self._event(key, reference)
        result = await self.store.split_event(
            key, event_uuid=event["event_uuid"], development_ids=development_ids, title=title,
            actor_id=_actor(current_user), reason=reason)
        await register_graph.after_change(self.db, key, [event["event_uuid"], result.get("event_uuid")])
        return _plain(result)

    async def move_developments(self, current_user: Any, *, org_id: str, project_id: str, reference: str,
                                into_reference: str, development_ids: Sequence[str], reason: str) -> Dict[str, Any]:
        key = self.store.key(org_id, project_id)
        await self._authorize(current_user, key, Permissions.CHRONOLOGY_EDIT)
        source = await self._event(key, reference)
        target = await self._event(key, into_reference)
        result = await self.store.move_developments(
            key, from_uuid=source["event_uuid"], into_uuid=target["event_uuid"], development_ids=development_ids,
            actor_id=_actor(current_user), reason=reason)
        await register_graph.after_change(self.db, key, [source["event_uuid"], target["event_uuid"]])
        return _plain(result)
