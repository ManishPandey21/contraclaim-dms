from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from bson import ObjectId

from ..core.database import get_database
from ..core.permissions import tenant_organization_ids
from ..models.rbac_monetization import AccountType

#: The role keys whose holders reach every project of their organisation without a
#: project assignment. The one definition: ``is_client_scope_allowed`` answers
#: project access with it, and ``has_organization_wide_scope`` exposes it to routes
#: that act organisation-wide (Contract Master reconciliation), so the two can never
#: disagree about who is organisation tier.
ORGANIZATION_WIDE_ROLE_KEYS = frozenset({"orgadmin", "orguser"})


class ScopeService:
    """Computes client membership and ContraClaim expert allocation scopes."""

    def __init__(self, db: Any = None) -> None:
        self.db = db

    async def _get_db(self) -> Any:
        if self.db is not None:
            return self.db
        return await get_database()

    @staticmethod
    def role_names(user: Any) -> Set[str]:
        return {str(role).lower() for role in (getattr(user, "roles", []) or []) if role}

    @staticmethod
    def account_type(user: Any) -> str:
        return str(getattr(user, "account_type", None) or AccountType.CLIENT_USER.value)

    def is_superadmin(self, user: Any) -> bool:
        return "superadmin" in self.role_names(user)

    def is_staff(self, user: Any) -> bool:
        return self.account_type(user) == AccountType.CONTRACLAIM_STAFF.value

    async def client_organization_ids(self, user: Any) -> Set[str]:
        org_ids = {str(getattr(user, "organization_id"))} if getattr(user, "organization_id", None) else set()
        org_ids.update({str(org) for org in (getattr(user, "organizations", []) or []) if org})

        db = await self._get_db()
        cursor = db.organization_memberships.find(
            {
                "user_id": str(getattr(user, "id", "")),
                "status": {"$in": ["active", None]},
            }
        )
        for membership in await cursor.to_list(length=None):
            if membership.get("organization_id"):
                org_ids.add(str(membership["organization_id"]))
        return set(tenant_organization_ids(self.role_names(user), getattr(user, "organization_id", None), sorted(org_ids)))

    async def client_project_ids(self, user: Any) -> Set[str]:
        project_ids = {str(project) for project in (getattr(user, "projects", []) or []) if project}

        db = await self._get_db()
        cursor = db.project_memberships.find(
            {
                "user_id": str(getattr(user, "id", "")),
                "status": {"$in": ["active", None]},
            }
        )
        for membership in await cursor.to_list(length=None):
            if membership.get("project_id"):
                project_ids.add(str(membership["project_id"]))
        return project_ids

    async def project_belongs_to_organization(self, *, project_id: str, organization_id: str) -> bool:
        """Return whether a project exists under the supplied organization.

        This is a tenant-isolation guard, not a convenience lookup. If the
        projects collection is unavailable, the project is missing, or the
        project document has no organization, the safe answer is ``False``.
        """
        if not project_id or not organization_id:
            return False

        db = await self._get_db()
        projects = getattr(db, "projects", None)
        if projects is None or not hasattr(projects, "find_one"):
            return False

        project = await projects.find_one({"_id": self.object_id_query(str(project_id))})
        if not project:
            return False

        project_org = project.get("organization_id") or project.get("organizationId")
        if not project_org:
            return False
        return str(project_org) == str(organization_id)

    async def is_client_scope_allowed(
        self,
        user: Any,
        *,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> bool:
        if self.is_superadmin(user):
            return True

        org_ids = await self.client_organization_ids(user)
        project_ids = await self.client_project_ids(user)
        roles = self.role_names(user)

        if organization_id and str(organization_id) not in org_ids:
            return False

        if project_id:
            if organization_id and not await self.project_belongs_to_organization(
                project_id=str(project_id),
                organization_id=str(organization_id),
            ):
                return False
            if str(project_id) in project_ids:
                return True
            if roles & ORGANIZATION_WIDE_ROLE_KEYS and organization_id and str(organization_id) in org_ids:
                return True
            return False

        return bool(org_ids)

    async def has_organization_wide_scope(self, user: Any, *, organization_id: Optional[str]) -> bool:
        """Whether ``user`` reaches the whole of ``organization_id``, not just assigned projects.

        ``is_client_scope_allowed(organization_id=X)`` with no project is true for any
        member of X - a Project Admin included - so it cannot answer this. This is the
        rule that grants unassigned project access above, stated once.
        """
        if self.is_superadmin(user):
            return True
        if not organization_id:
            return False
        if not self.role_names(user) & ORGANIZATION_WIDE_ROLE_KEYS:
            return False
        return str(organization_id) in await self.client_organization_ids(user)

    async def active_expert_allocations(
        self,
        user: Any,
        *,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
        package_id: Optional[str] = None,
        letter_id: Optional[str] = None,
        drafting_request_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        db = await self._get_db()
        now = datetime.utcnow()
        query: Dict[str, Any] = {
            "expert_user_id": str(getattr(user, "id", "")),
            "status": "active",
            "$and": [
                {"$or": [{"start_date": {"$exists": False}}, {"start_date": None}, {"start_date": {"$lte": now}}]},
                {"$or": [{"end_date": {"$exists": False}}, {"end_date": None}, {"end_date": {"$gte": now}}]},
            ],
        }
        if organization_id:
            query["organization_id"] = str(organization_id)
        if project_id:
            query.setdefault("$and", []).append(
                {
                    "$or": [
                        {"project_id": None},
                        {"project_id": ""},
                        {"project_id": str(project_id)},
                    ]
                }
            )
        if package_id:
            query.setdefault("$and", []).append(
                {
                    "$or": [
                        {"package_id": None},
                        {"package_id": ""},
                        {"package_id": str(package_id)},
                    ]
                }
            )
        if letter_id:
            query.setdefault("$and", []).append(
                {"$or": [{"letter_id": None}, {"letter_id": ""}, {"letter_id": str(letter_id)}]}
            )
        if drafting_request_id:
            query.setdefault("$and", []).append(
                {
                    "$or": [
                        {"drafting_request_id": None},
                        {"drafting_request_id": ""},
                        {"drafting_request_id": str(drafting_request_id)},
                    ]
                }
            )
        rows = await db.expert_allocations.find(query).to_list(length=None)
        # An allocation held for conflict-of-interest review gives no access
        # until a Super Admin has approved it (ConflictOfInterestService).
        return [row for row in rows if (row.get("conflict_review") or {}).get("state") != "held"]

    async def has_expert_allocation(
        self,
        user: Any,
        *,
        permission: str,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
        package_id: Optional[str] = None,
        letter_id: Optional[str] = None,
        drafting_request_id: Optional[str] = None,
        explicit_only: bool = False,
        record_bound: bool = False,
    ) -> bool:
        """Whether a live allocation grants ``permission`` to this staff account here.

        An allocation is the only tie between a staff account and a client, so it
        needs an organisation to be judged against. With no project named, the
        question is membership of the organisation, as for a client's project-tier
        account, and a project allocation answers it. ``record_bound`` is for a
        check on one record: there a missing project means the record has none,
        and an allocation made for a project says nothing about it.
        ``explicit_only`` is for permissions outside drafting (reading the client's
        documents): only a permission the allocation names counts, never ``*`` and
        never what an assignment role implies; it is always record-bound.
        """
        if self.is_superadmin(user):
            return True
        if not self.is_staff(user):
            return False
        if not organization_id:
            return False
        allocations = await self.active_expert_allocations(
            user,
            organization_id=organization_id,
            project_id=project_id,
            package_id=package_id,
            letter_id=letter_id,
            drafting_request_id=drafting_request_id,
        )
        for allocation in allocations:
            if (record_bound or explicit_only) and allocation.get("project_id") and not project_id:
                continue
            granted = {str(item) for item in (allocation.get("permissions_granted") or [])}
            if permission in granted:
                return True
            if explicit_only:
                continue
            if "*" in granted:
                return True
            if not granted:
                role = str(allocation.get("assignment_role") or "")
                if role == "drafter" and permission.startswith("drafting.draft."):
                    return True
                if role in {"reviewer", "senior_reviewer"} and permission.startswith("drafting.review."):
                    return True
                if role == "drafting_manager" and permission.startswith("drafting."):
                    return True
        return False

    async def expert_allocation_scopes(self, user: Any, *, permission: str) -> List[Dict[str, Optional[str]]]:
        """Where a staff account's live allocations grant ``permission``.

        One entry per allocation: its organisation, and its project or ``None`` for
        the whole organisation. Used to bound a listing, which has no single record
        to judge; it applies the same reading as ``has_expert_allocation``.
        """
        if not self.is_staff(user):
            return []
        scopes: List[Dict[str, Optional[str]]] = []
        for allocation in await self.active_expert_allocations(user):
            organization_id = str(allocation.get("organization_id") or "")
            if not organization_id:
                continue
            project_id = str(allocation.get("project_id") or "") or None
            if await self.has_expert_allocation(
                user,
                permission=permission,
                organization_id=organization_id,
                project_id=project_id,
                record_bound=True,
            ):
                scope = {"organization_id": organization_id, "project_id": project_id}
                if scope not in scopes:
                    scopes.append(scope)
        return scopes

    async def staff_navigation_scope(self, user: Any) -> Dict[str, List[Dict[str, str]]]:
        """The organisations and projects a staff account may pick in the navbar.

        A ContraClaim Staff account has no organisation of its own; a live expert
        allocation is its only tie to a client. So its selectable scope is read
        from those allocations and nothing else: the organisation of each one,
        and either the project the allocation names or, for an allocation made
        for the whole organisation, that organisation's active projects.

        It is a list of names to choose from, not an entitlement. Every route
        still answers permission and row visibility for itself; an account that
        is not staff, or has no live allocation, gets two empty lists.
        """
        empty: Dict[str, List[Dict[str, str]]] = {"organizations": [], "projects": []}
        if not self.is_staff(user):
            return empty

        organization_ids: Set[str] = set()
        organization_wide: Set[str] = set()
        named_projects: Dict[str, str] = {}
        for allocation in await self.active_expert_allocations(user):
            organization_id = str(allocation.get("organization_id") or "").strip()
            if not organization_id:
                continue
            organization_ids.add(organization_id)
            project_id = str(allocation.get("project_id") or "").strip()
            if project_id:
                named_projects[project_id] = organization_id
            else:
                organization_wide.add(organization_id)
        if not organization_ids:
            return empty

        db = await self._get_db()
        active = {"$ne": False}

        def candidates(values: Set[str]) -> List[Any]:
            found: List[Any] = []
            for value in sorted(values):
                found.extend(self.object_id_query(value)["$in"])
            return found

        organizations: List[Dict[str, str]] = []
        cursor = db.organizations.find({"_id": {"$in": candidates(organization_ids)}, "is_active": active})
        for organization in await cursor.to_list(length=None):
            organizations.append(
                {"_id": str(organization["_id"]), "name": str(organization.get("name") or "")}
            )
        live_organizations = {organization["_id"] for organization in organizations}

        clauses: List[Dict[str, Any]] = []
        if named_projects:
            clauses.append({"_id": {"$in": candidates(set(named_projects))}})
        if organization_wide:
            clauses.append({"organization_id": {"$in": candidates(organization_wide)}})
        projects: List[Dict[str, str]] = []
        if clauses:
            cursor = db.projects.find({"$or": clauses, "is_active": active})
            for project in await cursor.to_list(length=None):
                project_id = str(project["_id"])
                project_org = str(project.get("organization_id") or project.get("organizationId") or "")
                # A project is offered only under the organisation its allocation
                # was made for, and only while that organisation is itself live.
                if project_org not in live_organizations:
                    continue
                if project_org not in organization_wide and named_projects.get(project_id) != project_org:
                    continue
                projects.append(
                    {"_id": project_id, "name": str(project.get("name") or ""), "organization_id": project_org}
                )

        organizations.sort(key=lambda row: (row["name"].lower(), row["_id"]))
        projects.sort(key=lambda row: (row["name"].lower(), row["_id"]))
        return {"organizations": organizations, "projects": projects}

    @staticmethod
    def object_id_query(value: str) -> Dict[str, Any]:
        candidates: list[Any] = [str(value)]
        try:
            candidates.append(ObjectId(str(value)))
        except Exception:
            pass
        return {"$in": candidates}
