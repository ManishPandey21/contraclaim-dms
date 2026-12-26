"""Expert allocations: the one record that ties ContraClaim Staff to a client.

One row names one staff account, one organisation and either one project or the
whole organisation, with a service role, the permissions granted there, optional
dates and a status. A person holds as many rows as they serve organisations and
projects. ``ScopeService`` reads these rows to decide access; this service is the
only writer, and it refuses a row the access check could not honour as intended
(an unknown or non-staff account, a project of another organisation, a
permission that does not exist, dates out of order, a second live row for the
same scope).

Every write emits an audit event carrying the row before and after; the
allocation's history is read back from those events.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from bson import ObjectId
from fastapi import HTTPException, status as http_status

from ..core.database import get_database
from ..models.rbac_monetization import AccountType, ExpertAllocationCreate, ExpertAllocationUpdate
from ..services.audit_event_service import AuditEventService
from .allocation_catalogue import (
    NOT_ALLOCATABLE,
    allocation_state,
    as_utc_naive,
    is_allocatable,
    permission_catalogue,
    role_catalogue,
    stage_signing_conflict,
)
from .conflict_of_interest_service import ConflictOfInterestService, public_conflict_state

#: Statuses an administrator may set. ``expired`` is read from the end date.
SETTABLE_STATUSES = {"active", "inactive", "revoked"}
#: Fields an explicit ``null`` clears on update.
CLEARABLE_FIELDS = {"start_date", "end_date", "allocation_reason", "work_order_reference",
                    "package_id", "drafting_request_id", "letter_id"}
SCOPE_FIELDS = ("project_id", "package_id", "drafting_request_id", "letter_id")
HISTORY_FIELDS = ("assignment_role", "permissions_granted", "status", "start_date", "end_date",
                  "allocation_reason", "work_order_reference", "package_id", "drafting_request_id", "letter_id")
MIN_REASON_LENGTH = 5
LIST_CAP = 5000


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=detail)


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=detail)


def _id_candidates(value: Any) -> List[Any]:
    candidates: List[Any] = [str(value)]
    try:
        candidates.append(ObjectId(str(value)))
    except Exception:
        pass
    return candidates


def _blank_to_none(value: Any) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    return text or None


def _person_name(user: Dict[str, Any]) -> str:
    name = " ".join(part for part in (user.get("first_name"), user.get("last_name")) if part).strip()
    return name or str(user.get("username") or user.get("email") or user.get("_id"))


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return value


class AllocationService:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.audit_service = AuditEventService(db)

    async def _get_db(self) -> Any:
        if self.db is not None:
            return self.db
        return await get_database()

    @staticmethod
    def _lookup_id(value: str) -> Any:
        try:
            return ObjectId(str(value))
        except Exception:
            return str(value)

    @staticmethod
    def _normalize(doc: Dict[str, Any]) -> Dict[str, Any]:
        doc = dict(doc)
        doc["id"] = str(doc.pop("_id"))
        doc["state"] = allocation_state(doc)
        return doc

    # ------------------------------------------------------------------ #
    # Reading
    # ------------------------------------------------------------------ #
    async def _find(self, allocation_id: str) -> Dict[str, Any]:
        db = await self._get_db()
        row = await db.expert_allocations.find_one({"_id": {"$in": _id_candidates(allocation_id)}})
        if not row:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Allocation not found")
        return row

    async def get_allocation(self, allocation_id: str) -> Dict[str, Any]:
        row = await self._find(allocation_id)
        return (await self._describe([row]))[0]

    async def _describe(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Rows as the screen shows them: with the names behind each id and the state."""
        db = await self._get_db()

        async def names(collection: Any, ids: Set[str]) -> Dict[str, Dict[str, Any]]:
            if not ids:
                return {}
            candidates: List[Any] = []
            for value in sorted(ids):
                candidates.extend(_id_candidates(value))
            found = await collection.find({"_id": {"$in": candidates}}).to_list(length=None)
            return {str(item["_id"]): item for item in found}

        users = await names(db.users, {str(r.get("expert_user_id")) for r in rows if r.get("expert_user_id")})
        organizations = await names(db.organizations, {str(r.get("organization_id")) for r in rows if r.get("organization_id")})
        projects = await names(db.projects, {str(r.get("project_id")) for r in rows if r.get("project_id")})

        described: List[Dict[str, Any]] = []
        for row in rows:
            item = self._normalize(row)
            user = users.get(str(row.get("expert_user_id") or ""))
            organization = organizations.get(str(row.get("organization_id") or ""))
            project = projects.get(str(row.get("project_id") or ""))
            item["project_id"] = _blank_to_none(row.get("project_id"))
            item["expert_name"] = _person_name(user) if user else None
            item["expert_email"] = str(user.get("email") or "") if user else None
            item["organization_name"] = str(organization.get("name") or "") if organization else None
            item["project_name"] = str(project.get("name") or "") if project else None
            item["covers"] = "project" if item["project_id"] else "organization"
            item["stage_signing_conflict"] = stage_signing_conflict(list(row.get("permissions_granted") or []))
            # Only that a review exists and how it stands. Its basis names
            # another client and is read by the reviewer alone.
            item["conflict_review"] = public_conflict_state(row)
            described.append(_jsonable(item))
        return described

    async def list_allocations(
        self,
        *,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
        expert_user_id: Optional[str] = None,
        status: Optional[str] = None,
        assignment_role: Optional[str] = None,
        state: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 100,
        skip: int = 0,
    ) -> List[Dict[str, Any]]:
        rows, _ = await self.list_allocations_with_total(
            organization_id=organization_id, project_id=project_id, expert_user_id=expert_user_id,
            status=status, assignment_role=assignment_role, state=state, search=search, limit=limit, skip=skip,
        )
        return rows

    async def list_allocations_with_total(
        self,
        *,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
        expert_user_id: Optional[str] = None,
        status: Optional[str] = None,
        assignment_role: Optional[str] = None,
        state: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 100,
        skip: int = 0,
    ) -> Tuple[List[Dict[str, Any]], int]:
        db = await self._get_db()
        query: Dict[str, Any] = {}
        if organization_id:
            query["organization_id"] = organization_id
        if project_id:
            query["project_id"] = project_id
        if expert_user_id:
            query["expert_user_id"] = expert_user_id
        if status:
            query["status"] = status
        if assignment_role:
            query["assignment_role"] = assignment_role
        rows = await db.expert_allocations.find(query).sort([("updated_at", -1), ("_id", -1)]).to_list(length=LIST_CAP)
        described = await self._describe(rows)
        if state:
            described = [row for row in described if row["state"] == state]
        needle = (search or "").strip().lower()
        if needle:
            fields = ("expert_name", "expert_email", "organization_name", "project_name", "assignment_role",
                      "work_order_reference", "allocation_reason")
            described = [
                row for row in described
                if any(needle in str(row.get(field) or "").lower() for field in fields)
            ]
        return described[skip: skip + limit], len(described)

    async def options(self) -> Dict[str, Any]:
        """What the allocation form chooses from: staff, organisations, projects, roles, permissions."""
        from .permission_service import PermissionService

        db = await self._get_db()
        permission_service = PermissionService()
        staff: List[Dict[str, Any]] = []
        cursor = db.users.find({"account_type": AccountType.CONTRACLAIM_STAFF.value})
        for user in await cursor.to_list(length=None):
            user_id = str(user["_id"])
            role_permissions = sorted(
                name for name in await permission_service.get_effective_permission_names(user_id)
                if is_allocatable(name)
            )
            staff.append(
                {
                    "id": user_id,
                    "name": _person_name(user),
                    "email": str(user.get("email") or ""),
                    "disabled": bool(user.get("disabled")) or user.get("is_active") is False,
                    "role_permissions": role_permissions,
                }
            )
        staff.sort(key=lambda row: (row["name"].lower(), row["id"]))

        projects_by_org: Dict[str, List[Dict[str, str]]] = {}
        for project in await db.projects.find({"is_active": {"$ne": False}}).to_list(length=None):
            org = str(project.get("organization_id") or project.get("organizationId") or "")
            if org:
                projects_by_org.setdefault(org, []).append(
                    {"id": str(project["_id"]), "name": str(project.get("name") or "")}
                )
        organizations: List[Dict[str, Any]] = []
        for organization in await db.organizations.find({"is_active": {"$ne": False}}).to_list(length=None):
            org_id = str(organization["_id"])
            organizations.append(
                {
                    "id": org_id,
                    "name": str(organization.get("name") or ""),
                    "projects": sorted(projects_by_org.get(org_id, []), key=lambda row: (row["name"].lower(), row["id"])),
                }
            )
        organizations.sort(key=lambda row: (row["name"].lower(), row["id"]))
        return {
            "staff": staff,
            "organizations": organizations,
            "roles": role_catalogue(),
            "permissions": permission_catalogue(),
            "states": ["active", "held", "scheduled", "suspended", "expired", "revoked", "unreadable_dates"],
        }

    async def history(self, allocation_id: str) -> List[Dict[str, Any]]:
        """Every recorded change of one allocation, oldest first."""
        row = await self._find(allocation_id)
        db = await self._get_db()
        events = await db.audit_events.find(
            {"resource_type": "expert_allocation", "resource_id": str(row["_id"]),
             "action": {"$regex": r"^expert_allocation\."}}
        ).sort([("created_at", 1), ("_id", 1)]).to_list(length=None)

        actor_ids: Set[str] = {str(event.get("actor_id")) for event in events if event.get("actor_id")}
        candidates: List[Any] = []
        for value in sorted(actor_ids):
            candidates.extend(_id_candidates(value))
        actors = {
            str(user["_id"]): _person_name(user)
            for user in await db.users.find({"_id": {"$in": candidates}}).to_list(length=None)
        } if candidates else {}

        entries: List[Dict[str, Any]] = []
        for event in events:
            before, after = event.get("before") or {}, event.get("after") or {}
            changes = [
                {"field": field, "before": _jsonable(before.get(field)), "after": _jsonable(after.get(field))}
                for field in HISTORY_FIELDS
                # A creation has no "before": listing every field as a change says nothing.
                if before and _jsonable(before.get(field)) != _jsonable(after.get(field))
            ]
            actor_id = str(event.get("actor_id")) if event.get("actor_id") else None
            entries.append(
                {
                    "action": str(event.get("action") or "").split(".", 1)[-1],
                    "at": _jsonable(event.get("created_at")),
                    "actor_id": actor_id,
                    "actor_name": actors.get(actor_id or "") if actor_id else None,
                    "reason": event.get("reason"),
                    "changes": changes,
                }
            )
        if not entries or entries[0]["action"] != "created":
            # A row written before changes were recorded: say what the row itself knows.
            entries.insert(
                0,
                {"action": "created", "at": _jsonable(row.get("created_at")),
                 "actor_id": row.get("created_by"), "actor_name": None,
                 "reason": row.get("allocation_reason"), "changes": [], "from_record": True},
            )
        return entries

    # ------------------------------------------------------------------ #
    # Validation
    # ------------------------------------------------------------------ #
    async def _require_staff(self, db: Any, user_id: str) -> Dict[str, Any]:
        user = await db.users.find_one({"_id": {"$in": _id_candidates(user_id)}})
        if not user:
            raise _bad_request("The selected staff account does not exist")
        if str(user.get("account_type") or "") != AccountType.CONTRACLAIM_STAFF.value:
            raise _bad_request("Only a ContraClaim Staff account can be allocated")
        if user.get("disabled") or user.get("is_active") is False:
            raise _bad_request("The selected staff account is disabled")
        return user

    async def _require_scope(self, db: Any, organization_id: str, project_id: Optional[str]) -> None:
        organization = await db.organizations.find_one({"_id": {"$in": _id_candidates(organization_id)}})
        if not organization:
            raise _bad_request("The selected organisation does not exist")
        if project_id:
            project = await db.projects.find_one({"_id": {"$in": _id_candidates(project_id)}})
            if not project:
                raise _bad_request("The selected project does not exist")
            project_org = str(project.get("organization_id") or project.get("organizationId") or "")
            if project_org != str(organization["_id"]):
                raise _bad_request("The selected project does not belong to the selected organisation")

    @staticmethod
    def _checked_permissions(values: Iterable[Any]) -> List[str]:
        permissions: List[str] = []
        for value in values or []:
            name = str(value).strip()
            if name and name not in permissions:
                permissions.append(name)
        if not permissions:
            raise _bad_request("Name at least one permission: an allocation grants only what it names")
        refused = sorted(name for name in permissions if name in NOT_ALLOCATABLE)
        if refused:
            raise _bad_request(f"These cannot be granted through an allocation: {', '.join(refused)}")
        unknown = sorted(name for name in permissions if not is_allocatable(name))
        if unknown:
            raise _bad_request(f"Unknown or non-allocatable permissions: {', '.join(unknown)}")
        return permissions

    @staticmethod
    def _checked_dates(start: Any, end: Any) -> Tuple[Optional[datetime], Optional[datetime]]:
        start_date, end_date = as_utc_naive(start), as_utc_naive(end)
        if (start is not None and start_date is None) or (end is not None and end_date is None):
            raise _bad_request("Start and end dates must be dates")
        if start_date and end_date and end_date < start_date:
            raise _bad_request("The end date is before the start date")
        return start_date, end_date

    async def _refuse_duplicate(self, db: Any, doc: Dict[str, Any], *, ignore_id: Any = None) -> None:
        """One standing allocation per staff account and scope.

        A second one would leave access in place after the first is revoked. An
        allocation that has ended (revoked, or past its end date) does not count.
        """
        query: Dict[str, Any] = {
            "expert_user_id": doc["expert_user_id"],
            "organization_id": doc["organization_id"],
            "status": {"$in": ["active", "inactive"]},
        }
        for field in SCOPE_FIELDS:
            query[field] = doc.get(field) if doc.get(field) else {"$in": [None, ""]}
        for other in await db.expert_allocations.find(query).to_list(length=None):
            if ignore_id is not None and other["_id"] == ignore_id:
                continue
            if allocation_state(other) == "expired":
                continue
            raise _conflict(
                "This staff account already has an allocation for the same organisation and project. "
                "Edit that allocation instead of adding another."
            )

    # ------------------------------------------------------------------ #
    # Writing
    # ------------------------------------------------------------------ #
    async def create_allocation(self, payload: ExpertAllocationCreate, current_user: Any) -> Dict[str, Any]:
        db = await self._get_db()
        now = datetime.utcnow()
        # Python mode keeps dates as dates: the access check compares dates, and
        # a date stored as text would never admit anyone.
        doc = payload.model_dump(mode="python")
        doc["assignment_role"] = payload.assignment_role.value
        doc["status"] = payload.status.value
        doc["expert_user_id"] = str(payload.expert_user_id).strip()
        doc["organization_id"] = str(payload.organization_id).strip()
        for field in (*SCOPE_FIELDS, "allocation_reason", "work_order_reference"):
            doc[field] = _blank_to_none(doc.get(field))
        if doc["status"] not in {"active", "inactive"}:
            raise _bad_request("A new allocation is active or suspended")
        doc["permissions_granted"] = self._checked_permissions(payload.permissions_granted)
        doc["start_date"], doc["end_date"] = self._checked_dates(payload.start_date, payload.end_date)
        if doc["end_date"] and doc["end_date"] < now:
            raise _bad_request("The end date is already past")

        user = await self._require_staff(db, doc["expert_user_id"])
        doc["expert_user_id"] = str(user["_id"])
        await self._require_scope(db, doc["organization_id"], doc["project_id"])
        await self._refuse_duplicate(db, doc)

        actor_id = getattr(current_user, "id", None)
        doc.update({"created_by": actor_id, "updated_by": actor_id, "created_at": now, "updated_at": now})
        # Looked for before the row exists, so an allocation that conflicts with
        # another engagement of the same person is never live, even for a moment.
        conflicts = ConflictOfInterestService(db)
        basis = await conflicts.assess(doc) if doc["status"] == "active" else []
        if basis:
            doc["conflict_review"] = {"state": "held", "raised_at": now}
        result = await db.expert_allocations.insert_one(doc)
        if basis:
            stub = await conflicts.open_review(
                allocation_id=str(result.inserted_id), staff_id=doc["expert_user_id"], basis=basis,
                effect="held", trigger="allocation_created", actor_id=actor_id,
            )
            await db.expert_allocations.update_one({"_id": result.inserted_id}, {"$set": {"conflict_review": stub}})
        saved = await db.expert_allocations.find_one({"_id": result.inserted_id})
        await self.audit_service.emit(
            action="expert_allocation.created",
            actor_id=actor_id,
            resource_type="expert_allocation",
            resource_id=str(result.inserted_id),
            organization_id=doc["organization_id"],
            project_id=doc["project_id"],
            reason=doc.get("allocation_reason"),
            after=saved,
        )
        return (await self._describe([saved]))[0]

    async def update_allocation(self, allocation_id: str, payload: ExpertAllocationUpdate, current_user: Any) -> Dict[str, Any]:
        db = await self._get_db()
        before = await self._find(allocation_id)
        if str(before.get("status") or "") == "revoked":
            raise _conflict("A revoked allocation cannot be changed. Create a new allocation instead.")

        sent = payload.model_dump(mode="python", exclude_unset=True)
        change_reason = _blank_to_none(sent.pop("change_reason", None))
        update_doc: Dict[str, Any] = {}
        for key, value in sent.items():
            if value is None:
                if key in CLEARABLE_FIELDS:
                    update_doc[key] = None
                continue
            update_doc[key] = value
        if "assignment_role" in update_doc:
            update_doc["assignment_role"] = payload.assignment_role.value  # type: ignore[union-attr]
        for field in ("allocation_reason", "work_order_reference", "package_id", "drafting_request_id", "letter_id"):
            if field in update_doc:
                update_doc[field] = _blank_to_none(update_doc[field])
        if "permissions_granted" in update_doc:
            update_doc["permissions_granted"] = self._checked_permissions(update_doc["permissions_granted"])
        if "start_date" in update_doc or "end_date" in update_doc:
            start, end = self._checked_dates(
                update_doc["start_date"] if "start_date" in update_doc else before.get("start_date"),
                update_doc["end_date"] if "end_date" in update_doc else before.get("end_date"),
            )
            if "start_date" in update_doc:
                update_doc["start_date"] = start
            if "end_date" in update_doc:
                update_doc["end_date"] = end

        now = datetime.utcnow()
        actor_id = getattr(current_user, "id", None)
        action = "expert_allocation.updated"
        old_status = str(before.get("status") or "")
        new_status = old_status
        if "status" in update_doc:
            new_status = payload.status.value  # type: ignore[union-attr]
            update_doc["status"] = new_status
            if new_status not in SETTABLE_STATUSES:
                raise _bad_request("An allocation expires by its end date; set active, inactive or revoked")
        if new_status != old_status:
            if new_status in {"inactive", "revoked"}:
                if not change_reason or len(change_reason) < MIN_REASON_LENGTH:
                    raise _bad_request("Give a reason for suspending or revoking an allocation")
                update_doc["status_reason"] = change_reason
            if new_status == "revoked":
                action = "expert_allocation.revoked"
                update_doc["revoked_at"] = now
                update_doc["revoked_by"] = actor_id
            elif new_status == "inactive":
                action = "expert_allocation.suspended"
            else:
                action = "expert_allocation.resumed"
                update_doc["status_reason"] = change_reason
        if new_status == "active":
            merged = {**before, **update_doc}
            # Resuming, or moving a scope field, must not create a second standing row.
            await self._refuse_duplicate(db, merged, ignore_id=before["_id"])

        conflicts = ConflictOfInterestService(db)
        review_state = (before.get("conflict_review") or {}).get("state")
        merged_row = {**before, **update_doc}
        was_standing = allocation_state(before) in {"active", "scheduled", "held"}
        will_stand = allocation_state(merged_row) in {"active", "scheduled"}
        if will_stand and not was_standing and review_state not in {"held", "flagged"}:
            # Resuming an allocation, or giving an ended one new dates, puts it
            # back to work: it is checked as a new one is.
            basis = await conflicts.assess(merged_row)
            if basis:
                update_doc["conflict_review"] = await conflicts.open_review(
                    allocation_id=str(before["_id"]), staff_id=str(before.get("expert_user_id")), basis=basis,
                    effect="held", trigger="allocation_resumed", actor_id=actor_id,
                )

        update_doc["updated_at"] = now
        update_doc["updated_by"] = actor_id
        await db.expert_allocations.update_one({"_id": before["_id"]}, {"$set": update_doc})
        if new_status == "revoked" and review_state in {"held", "flagged"}:
            await conflicts.withdraw_for(str(before["_id"]), actor_id=actor_id, reason="The allocation was revoked")
            await db.expert_allocations.update_one(
                {"_id": before["_id"]}, {"$set": {"conflict_review.state": "withdrawn", "conflict_review.decided_at": now}}
            )
        saved = await db.expert_allocations.find_one({"_id": before["_id"]})
        await self.audit_service.emit(
            action=action,
            actor_id=actor_id,
            resource_type="expert_allocation",
            resource_id=str(before["_id"]),
            organization_id=str(saved.get("organization_id")) if saved.get("organization_id") else None,
            project_id=str(saved.get("project_id")) if saved.get("project_id") else None,
            reason=change_reason,
            before=before,
            after=saved,
        )
        return (await self._describe([saved]))[0]
