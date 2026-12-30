"""The represented party of an engagement: who an organisation's work on a project is done for.

One record per organisation and project record. It is stated by an authorised
person (an Organisation Admin for their own organisation's projects, a Super
Admin for any, which is how it is set for a project ContraClaim Staff are
allocated to) and is never derived from a job title, an organisation's name or a
system role. An allocation of ContraClaim Staff has no record of its own: staff
working in a project's records work for the party that project's record names.

The record decides the perspective of advice, analysis and drafting. It is kept
outside both knowledge graphs, changes no contractual record and grants no
access: every route still asks the policy service as before.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import HTTPException, status as http_status
from pymongo.errors import DuplicateKeyError

from ..core.database import get_database
from ..models.engagement import RepresentedPartyRequest
from .audit_event_service import AuditEventService
from .conflict_of_interest_service import ConflictOfInterestService
from .scope_service import ScopeService

#: Role keys that may set the represented party of a project of their own
#: organisation. A Super Admin may set it for any project.
SETTER_ROLE_KEYS = frozenset({"orgadmin"})

MIN_CHANGE_REASON_LENGTH = 10

RECORD_FIELDS = (
    "represented_party",
    "represented_party_name",
    "acting_as",
    "capacity",
    "correspondence_author",
    "correspondence_recipient_party",
    "correspondence_recipient",
)


def _id_candidates(value: Any) -> List[Any]:
    candidates: List[Any] = [str(value)]
    try:
        candidates.append(ObjectId(str(value)))
    except Exception:
        pass
    return candidates


def may_set_by_role(user: Any) -> bool:
    """Whether the account's role lets it set a represented party at all (scope is checked separately)."""
    roles = ScopeService.role_names(user)
    return "superadmin" in roles or bool(roles & SETTER_ROLE_KEYS)


class EngagementService:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.audit_service = AuditEventService(db)

    async def _get_db(self) -> Any:
        if self.db is not None:
            return self.db
        return await get_database()

    @staticmethod
    def _out(organization_id: str, project_id: str, record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """The record as it is read. An unset record says so; nothing is filled in for it."""
        out: Dict[str, Any] = {
            "organization_id": organization_id,
            "project_id": project_id,
            "state": "set" if record else "not_set",
            "revision": int(record.get("revision") or 0) if record else 0,
        }
        for field in RECORD_FIELDS:
            out[field] = record.get(field) if record else None
        for field in ("set_by", "set_at", "updated_by", "updated_at"):
            value = record.get(field) if record else None
            out[field] = value.isoformat() if isinstance(value, datetime) else value
        #: Stated on every read so no caller mistakes the record for a grant.
        out["grants_access"] = False
        return out

    async def _project(self, db: Any, organization_id: str, project_id: str) -> Dict[str, Any]:
        project = await db.projects.find_one({"_id": {"$in": _id_candidates(project_id)}})
        project_org = str((project or {}).get("organization_id") or (project or {}).get("organizationId") or "")
        if not project or project_org != str(organization_id):
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Project not found")
        return project

    async def get(self, organization_id: str, project_id: str) -> Dict[str, Any]:
        db = await self._get_db()
        await self._project(db, organization_id, project_id)
        record = await db.project_engagements.find_one({"organization_id": organization_id, "project_id": project_id})
        return self._out(organization_id, project_id, record)

    async def set(self, payload: RepresentedPartyRequest, current_user: Any) -> Dict[str, Any]:
        db = await self._get_db()
        organization_id, project_id = payload.organization_id.strip(), payload.project_id.strip()
        await self._project(db, organization_id, project_id)
        actor_id = getattr(current_user, "id", None)
        now = datetime.utcnow()
        values: Dict[str, Any] = {
            "represented_party": payload.represented_party.value,
            "represented_party_name": payload.represented_party_name,
            "acting_as": payload.acting_as.value,
            "capacity": payload.capacity,
            "correspondence_author": payload.correspondence_author,
            "correspondence_recipient_party": (
                payload.correspondence_recipient_party.value if payload.correspondence_recipient_party else None
            ),
            "correspondence_recipient": payload.correspondence_recipient,
        }
        key = {"organization_id": organization_id, "project_id": project_id}
        before = await db.project_engagements.find_one(key)
        stale = HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="The represented party was changed by someone else. Read it again before changing it.",
        )
        if before is None:
            if payload.expected_revision not in (None, 0):
                raise stale
            record = {"_id": uuid.uuid4().hex, **key, **values, "revision": 1,
                      "set_by": actor_id, "set_at": now, "updated_by": actor_id, "updated_at": now}
            try:
                await db.project_engagements.insert_one(record)
            except DuplicateKeyError as exc:
                raise stale from exc
            action = "engagement.represented_party_set"
        else:
            if all(before.get(field) == value for field, value in values.items()):
                return self._out(organization_id, project_id, before)
            if not payload.reason or len(payload.reason) < MIN_CHANGE_REASON_LENGTH:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail="Give a reason for changing the represented party of a project",
                )
            revision = int(before.get("revision") or 0)
            if payload.expected_revision is not None and payload.expected_revision != revision:
                raise stale
            changed = await db.project_engagements.update_one(
                {"_id": before["_id"], "revision": before.get("revision")},
                {"$set": {**values, "revision": revision + 1, "updated_by": actor_id, "updated_at": now}},
            )
            if not changed.modified_count:
                raise stale
            action = "engagement.represented_party_changed"
        saved = await db.project_engagements.find_one(key)
        await self.audit_service.emit(
            action=action,
            actor_id=actor_id,
            resource_type="project_engagement",
            resource_id=str(saved["_id"]),
            organization_id=organization_id,
            project_id=project_id,
            reason=payload.reason,
            before=before,
            after=saved,
        )
        if before is None or before.get("represented_party") != saved.get("represented_party"):
            # Who a project is worked for decides whether a staff member's two
            # engagements oppose each other. What this finds is reported to the
            # reviewer only; the person setting the party is told nothing of it.
            await ConflictOfInterestService(db).reassess(actor_id=actor_id, trigger="represented_party_set")
        return self._out(organization_id, project_id, saved)

    async def history(self, organization_id: str, project_id: str) -> List[Dict[str, Any]]:
        """Every setting and change of the record, oldest first."""
        db = await self._get_db()
        await self._project(db, organization_id, project_id)
        events = await db.audit_events.find(
            {"resource_type": "project_engagement", "organization_id": organization_id, "project_id": project_id,
             "action": {"$regex": r"^engagement\."}}
        ).sort([("created_at", 1), ("_id", 1)]).to_list(length=None)
        entries: List[Dict[str, Any]] = []
        for event in events:
            before, after = event.get("before") or {}, event.get("after") or {}
            created = event.get("created_at")
            entries.append(
                {
                    "action": str(event.get("action") or "").split(".", 1)[-1],
                    "at": created.isoformat() if isinstance(created, datetime) else created,
                    "actor_id": event.get("actor_id"),
                    "reason": event.get("reason"),
                    "changes": [
                        {"field": field, "before": before.get(field), "after": after.get(field)}
                        for field in RECORD_FIELDS
                        if before.get(field) != after.get(field)
                    ],
                }
            )
        return entries

    async def context(self, current_user: Any, organization_id: str, project_id: str) -> Dict[str, Any]:
        """The represented-party context of one account on one project.

        What analysis and drafting read to know whose position they prepare: the
        organisation using ContraClaim, the contractual party it works for and
        in what capacity, the usual author and recipient of its correspondence,
        the project, and on what footing this account is there. It is assembled
        for an account the caller has already authorised and adds no access.
        """
        db = await self._get_db()
        project = await self._project(db, organization_id, project_id)
        organization = await db.organizations.find_one({"_id": {"$in": _id_candidates(organization_id)}}) or {}
        record = await db.project_engagements.find_one({"organization_id": organization_id, "project_id": project_id})
        scope = ScopeService(db)
        allocations: List[Dict[str, Any]] = []
        if scope.is_superadmin(current_user):
            basis = "super_admin"
        elif scope.is_staff(current_user):
            basis = "expert_allocation"
            for row in await scope.active_expert_allocations(
                current_user, organization_id=organization_id, project_id=project_id
            ):
                allocations.append(
                    {"id": str(row["_id"]), "assignment_role": row.get("assignment_role"),
                     "covers": "project" if row.get("project_id") else "organization"}
                )
        else:
            basis = "client_membership"
        return {
            "using_organization": {"id": organization_id, "name": str(organization.get("name") or "")},
            "project": {"id": project_id, "name": str(project.get("name") or "")},
            "represented_party": self._out(organization_id, project_id, record),
            "user": {
                "id": str(getattr(current_user, "id", "") or ""),
                "account_type": scope.account_type(current_user),
                "roles": sorted(scope.role_names(current_user)),
                "access_basis": basis,
                "allocations": allocations,
            },
            "grants_access": False,
        }
