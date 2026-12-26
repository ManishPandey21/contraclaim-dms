"""Conflict of interest between a staff member's engagements, and its review.

ContraClaim Staff reach a client only through an expert allocation. One person
may hold several, for different organisations, and the organisations may be
opposing parties to the same Contract. This service finds that before an
allocation gives any access, keeps the allocation held, and records the Super
Admin's review.

**What counts as the same real project.** A project record belongs to one
organisation, so two clients on the same real project hold two records with
different ids and nothing in the data ties them. Two records are treated as the
same real project when

* a Super Admin has linked them as such (``real_project_links``, relation
  ``same_real_project``; links chain: A-B and B-C make A-C), or
* they carry an identical contract code or project code. Codes are typed by each
  client, so this is a reason to look, not a finding: it raises a hold, and a
  Super Admin who finds the records are different projects records that with a
  ``not_the_same_project`` link, which silences the match for that pair.

Names are never compared: "Package 5" matches too much.

**What counts as opposing.** The represented parties of the two records differ,
or either has not been stated. Two records for the same party (two members of a
joint venture, both the Contractor) do not conflict.

**Confidentiality.** A conflict names two clients to each other, so the basis of
a hold lives in ``conflict_reviews`` and is read only by a reviewer. The
allocation carries the state and nothing else; audit events of a review carry no
organisation, so no client's audit view includes them.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from bson import ObjectId
from fastapi import HTTPException, status as http_status

from ..core.database import get_database
from ..models.engagement import (
    ConflictDecision,
    ConflictDecisionRequest,
    ProjectLinkRelation,
    ProjectLinkRequest,
)
from .allocation_catalogue import allocation_state
from .audit_event_service import AuditEventService

#: Who may review a conflict, link project records and read the basis of a hold.
REVIEWER_ROLE_KEYS = frozenset({"superadmin"})

#: An allocation that is not yet live is always held when a conflict is found.
#: This says what happens to one that is *already* live when a conflict appears
#: later (a link is made, a represented party is set or changed, a reviewer asks
#: for a reassessment): ``True`` holds it at once, so its access stops until the
#: review; ``False`` leaves its access in place and only flags it for review.
#: Of two conflicting allocations the newer is the one held. Decided by the
#: owner on 26 Dec 2026: block.
HOLD_ALLOCATIONS_ALREADY_LIVE = True

#: A code shorter than this (after normalisation) is not compared: "P1" is not an identity.
MIN_IDENTIFIER_LENGTH = 4

MIN_SAFEGUARD_LENGTH = 10

#: Shown with every review and stored with every approval.
APPROVAL_NOTICE = (
    "Approval records that the engagement may proceed under the safeguards stated. It does not "
    "override any contractual, professional or legal confidentiality obligation, and it gives no "
    "access to another client's correspondence, assessments, claim strategy or other information."
)

ProjectKey = Tuple[str, str]  # (organization_id, project_id)

_STANDING_STATES = {"active", "scheduled", "held"}
_OPEN_ALLOCATION_STATES = {"held", "flagged"}


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=detail)


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=detail)


def _not_found(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=detail)


def _id_candidates(values: Iterable[Any]) -> List[Any]:
    candidates: List[Any] = []
    for value in values:
        candidates.append(str(value))
        try:
            candidates.append(ObjectId(str(value)))
        except Exception:
            pass
    return candidates


def normalise_identifier(value: Any) -> Optional[str]:
    """A contract or project code reduced to its letters and digits, or ``None`` if too short."""
    text = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
    return text if len(text) >= MIN_IDENTIFIER_LENGTH else None


def parties_oppose(first: Optional[str], second: Optional[str]) -> bool:
    """Whether two represented parties are to be treated as opposing.

    An unstated party is treated as opposing: the check runs before access is
    given, and "nobody has said" is not a reason to give it.
    """
    if not first or not second:
        return True
    return str(first) != str(second)


def project_label(key: ProjectKey) -> str:
    return f"{key[0]}:{key[1]}"


def pair_key(first: ProjectKey, second: ProjectKey) -> str:
    return "|".join(sorted([project_label(first), project_label(second)]))


def is_conflict_reviewer(user: Any) -> bool:
    roles = {str(role).lower() for role in (getattr(user, "roles", []) or []) if role}
    return bool(roles & REVIEWER_ROLE_KEYS)


def public_conflict_state(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What anyone who may see the allocation may know of its review: that there is one."""
    review = row.get("conflict_review") or {}
    if not review.get("state"):
        return None
    return {key: review.get(key) for key in ("state", "raised_at", "decided_at")}


class _Facts:
    """Everything the comparison of project records reads, loaded once."""

    def __init__(self) -> None:
        self.parties: Dict[ProjectKey, Optional[str]] = {}
        self.identifiers: Dict[ProjectKey, Set[str]] = {}
        self.group: Dict[ProjectKey, ProjectKey] = {}
        self.distinct: Set[str] = set()

    def _root(self, key: ProjectKey) -> ProjectKey:
        while self.group.get(key, key) != key:
            key = self.group[key]
        return key

    def link(self, first: ProjectKey, second: ProjectKey) -> None:
        self.group[self._root(first)] = self._root(second)

    def same_real_project(self, first: ProjectKey, second: ProjectKey) -> Optional[str]:
        if first == second or pair_key(first, second) in self.distinct:
            return None
        if self._root(first) == self._root(second):
            return "linked"
        if self.identifiers.get(first, set()) & self.identifiers.get(second, set()):
            return "matching_code"
        return None


class ConflictOfInterestService:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.audit_service = AuditEventService(db)

    async def _get_db(self) -> Any:
        if self.db is not None:
            return self.db
        return await get_database()

    # ------------------------------------------------------------------ #
    # Finding a conflict
    # ------------------------------------------------------------------ #
    async def _covered(self, db: Any, row: Dict[str, Any]) -> List[ProjectKey]:
        """The project records an allocation reaches: its project, or every project of its organisation."""
        organization_id = str(row.get("organization_id") or "").strip()
        if not organization_id:
            return []
        project_id = str(row.get("project_id") or "").strip()
        if project_id:
            return [(organization_id, project_id)]
        candidates = _id_candidates([organization_id])
        cursor = db.projects.find(
            {"$or": [{"organization_id": {"$in": candidates}}, {"organizationId": {"$in": candidates}}],
             "is_active": {"$ne": False}}
        )
        return sorted((organization_id, str(project["_id"])) for project in await cursor.to_list(length=None))

    async def _standing(self, db: Any, staff_id: str) -> List[Dict[str, Any]]:
        rows = await db.expert_allocations.find({"expert_user_id": staff_id, "status": "active"}).to_list(length=None)
        return [row for row in rows if allocation_state(row) in _STANDING_STATES]

    async def _facts(self, db: Any, keys: Set[ProjectKey]) -> _Facts:
        facts = _Facts()
        project_ids = sorted({project for _, project in keys})
        if not project_ids:
            return facts
        async for record in db.project_engagements.find({"project_id": {"$in": project_ids}}):
            key = (str(record.get("organization_id")), str(record.get("project_id")))
            facts.parties[key] = str(record.get("represented_party") or "") or None
        by_project = {project: organization for organization, project in keys}
        async for project in db.projects.find({"_id": {"$in": _id_candidates(project_ids)}}):
            project_id = str(project["_id"])
            code = normalise_identifier(project.get("projectCode"))
            if code and project_id in by_project:
                facts.identifiers.setdefault((by_project[project_id], project_id), set()).add(code)
        async for contract in db.contract_master.find({"project_id": {"$in": project_ids}}):
            project_id = str(contract.get("project_id"))
            code = normalise_identifier(contract.get("contract_code"))
            if code and project_id in by_project:
                facts.identifiers.setdefault((by_project[project_id], project_id), set()).add(code)
        async for link in db.real_project_links.find({"status": "active"}):
            pair = [(str(ref.get("organization_id")), str(ref.get("project_id"))) for ref in link.get("projects") or []]
            if len(pair) != 2:
                continue
            if link.get("relation") == ProjectLinkRelation.DISTINCT.value:
                facts.distinct.add(pair_key(pair[0], pair[1]))
            else:
                facts.link(pair[0], pair[1])
        return facts

    async def _settled(self, db: Any, staff_id: str) -> Tuple[Set[str], Set[str]]:
        """This person's conflicts already approved, and the pairs of records already waiting for review.

        An approval covers two records *and* the parties they were worked for
        when it was given. A review still waiting covers its two records
        whatever the parties are stated to be meanwhile: the reviewer reads the
        current facts, so the same pair is not queued twice.
        """
        approved: Set[str] = set()
        waiting: Set[str] = set()
        async for review in db.conflict_reviews.find({"expert_user_id": staff_id, "state": {"$in": ["approved", "open"]}}):
            for entry in review.get("basis") or []:
                if review.get("state") == "approved":
                    approved.add(str(entry.get("key")))
                else:
                    waiting.add(str(entry.get("pair")))
        return approved, waiting

    async def assess(self, row: Dict[str, Any], *, skip_open: bool = False) -> List[Dict[str, Any]]:
        """The unreviewed conflicts an allocation has with the same person's other engagements.

        ``row`` may be an allocation not yet stored. Each entry names the two
        project records, how they were matched, the party each is worked for and
        the other allocation. A conflict a Super Admin has approved for this
        person, between the same records and the same parties, is not raised
        again; ``skip_open`` also leaves out one already waiting for review.
        """
        db = await self._get_db()
        staff_id = str(row.get("expert_user_id") or "")
        if not staff_id:
            return []
        own_id = str(row["_id"]) if row.get("_id") is not None else None
        own = await self._covered(db, row)
        if not own:
            return []
        others: List[Tuple[Optional[str], ProjectKey]] = [(own_id, key) for key in own]
        for other in await self._standing(db, staff_id):
            if own_id is not None and str(other["_id"]) == own_id:
                continue
            others.extend((str(other["_id"]), key) for key in await self._covered(db, other))

        facts = await self._facts(db, set(own) | {key for _, key in others})
        approved, waiting = await self._settled(db, staff_id)
        basis: Dict[str, Dict[str, Any]] = {}
        for mine in own:
            for other_id, theirs in others:
                match = facts.same_real_project(mine, theirs)
                if not match:
                    continue
                first, second = sorted([mine, theirs])
                parties = (facts.parties.get(first), facts.parties.get(second))
                if not parties_oppose(*parties):
                    continue
                pair = pair_key(first, second)
                key = f"{pair}|{parties[0] or 'not_set'}|{parties[1] or 'not_set'}"
                if key in approved or key in basis or (skip_open and pair in waiting):
                    continue
                basis[key] = {
                    "key": key,
                    "pair": pair,
                    "match": match,
                    "projects": [
                        {"organization_id": first[0], "project_id": first[1], "represented_party": parties[0]},
                        {"organization_id": second[0], "project_id": second[1], "represented_party": parties[1]},
                    ],
                    "other_allocation_id": other_id if other_id != own_id else None,
                }
        return [basis[key] for key in sorted(basis)]

    # ------------------------------------------------------------------ #
    # Raising and closing a review
    # ------------------------------------------------------------------ #
    async def open_review(
        self,
        *,
        allocation_id: str,
        staff_id: str,
        basis: List[Dict[str, Any]],
        effect: str,
        trigger: str,
        actor_id: Optional[str],
    ) -> Dict[str, Any]:
        """Record a conflict for review and return what the allocation row carries about it."""
        db = await self._get_db()
        now = datetime.utcnow()
        review = {
            "_id": uuid.uuid4().hex,
            "allocation_id": allocation_id,
            "expert_user_id": staff_id,
            "state": "open",
            "effect": effect,  # "held": no access until reviewed; "flagged": access unchanged
            "trigger": trigger,
            "basis": basis,
            "raised_at": now,
            "raised_by": actor_id,
        }
        await db.conflict_reviews.insert_one(review)
        await self.audit_service.emit(
            action="conflict_of_interest.raised",
            actor_id=actor_id,
            resource_type="conflict_review",
            resource_id=review["_id"],
            reason=trigger,
            after=review,
            metadata={"allocation_id": allocation_id, "effect": effect},
        )
        return {"state": effect, "review_id": review["_id"], "raised_at": now}

    async def withdraw_for(self, allocation_id: str, *, actor_id: Optional[str], reason: str) -> None:
        """Close the open review of an allocation that has been revoked: nothing is left to decide."""
        db = await self._get_db()
        now = datetime.utcnow()
        async for review in db.conflict_reviews.find({"allocation_id": allocation_id, "state": "open"}):
            await db.conflict_reviews.update_one(
                {"_id": review["_id"], "state": "open"},
                {"$set": {"state": "withdrawn", "decided_at": now, "decided_by": actor_id, "reason": reason}},
            )
            await self.audit_service.emit(
                action="conflict_of_interest.withdrawn",
                actor_id=actor_id,
                resource_type="conflict_review",
                resource_id=str(review["_id"]),
                reason=reason,
                metadata={"allocation_id": allocation_id},
            )

    async def reassess(self, *, actor_id: Optional[str], trigger: str) -> List[str]:
        """Look again at every standing allocation after the facts changed.

        Run when a link is made or a represented party is set or changed. An
        allocation that already waits for review is left alone. A conflict found
        on one that is already live follows ``HOLD_ALLOCATIONS_ALREADY_LIVE``.
        The newer of two conflicting allocations carries the review. Returns the
        ids of the allocations a review was raised for.
        """
        db = await self._get_db()
        raised: List[str] = []
        rows = await db.expert_allocations.find({"status": "active"}).sort([("created_at", -1), ("_id", -1)]).to_list(length=None)
        for row in rows:
            if allocation_state(row) not in _STANDING_STATES:
                continue
            if (row.get("conflict_review") or {}).get("state") in _OPEN_ALLOCATION_STATES:
                continue
            basis = await self.assess(row, skip_open=True)
            if not basis:
                continue
            effect = "held" if HOLD_ALLOCATIONS_ALREADY_LIVE else "flagged"
            stub = await self.open_review(
                allocation_id=str(row["_id"]), staff_id=str(row.get("expert_user_id")), basis=basis,
                effect=effect, trigger=trigger, actor_id=actor_id,
            )
            await db.expert_allocations.update_one({"_id": row["_id"]}, {"$set": {"conflict_review": stub}})
            raised.append(str(row["_id"]))
        return raised

    # ------------------------------------------------------------------ #
    # Review
    # ------------------------------------------------------------------ #
    async def _describe(self, reviews: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        db = await self._get_db()
        organization_ids: Set[str] = set()
        project_ids: Set[str] = set()
        user_ids: Set[str] = set()
        for review in reviews:
            user_ids.update(str(review.get(field)) for field in ("expert_user_id", "raised_by", "decided_by") if review.get(field))
            for entry in review.get("basis") or []:
                for ref in entry.get("projects") or []:
                    organization_ids.add(str(ref.get("organization_id")))
                    project_ids.add(str(ref.get("project_id")))

        async def names(collection: Any, ids: Set[str], field: str = "name") -> Dict[str, str]:
            if not ids:
                return {}
            found = await collection.find({"_id": {"$in": _id_candidates(sorted(ids))}}).to_list(length=None)
            return {str(item["_id"]): str(item.get(field) or "") for item in found}

        organizations = await names(db.organizations, organization_ids)
        projects = await names(db.projects, project_ids)
        users = await names(db.users, user_ids, "email")
        described: List[Dict[str, Any]] = []
        for review in reviews:
            item = dict(review)
            item["id"] = str(item.pop("_id"))
            item["expert_email"] = users.get(str(review.get("expert_user_id") or ""))
            item["decided_by_email"] = users.get(str(review.get("decided_by") or ""))
            item["basis"] = [
                {
                    **entry,
                    "projects": [
                        {
                            **ref,
                            "organization_name": organizations.get(str(ref.get("organization_id"))),
                            "project_name": projects.get(str(ref.get("project_id"))),
                        }
                        for ref in entry.get("projects") or []
                    ],
                }
                for entry in review.get("basis") or []
            ]
            item["notice"] = APPROVAL_NOTICE
            for field in ("raised_at", "decided_at"):
                if isinstance(item.get(field), datetime):
                    item[field] = item[field].isoformat()
            described.append(item)
        return described

    async def list_reviews(self, *, state: Optional[str] = None, allocation_id: Optional[str] = None) -> List[Dict[str, Any]]:
        db = await self._get_db()
        query: Dict[str, Any] = {}
        if state:
            query["state"] = state
        if allocation_id:
            query["allocation_id"] = allocation_id
        reviews = await db.conflict_reviews.find(query).sort([("raised_at", -1), ("_id", -1)]).to_list(length=1000)
        return await self._describe(reviews)

    async def get_review(self, review_id: str) -> Dict[str, Any]:
        db = await self._get_db()
        review = await db.conflict_reviews.find_one({"_id": review_id})
        if not review:
            raise _not_found("Conflict review not found")
        return (await self._describe([review]))[0]

    async def decide(self, review_id: str, payload: ConflictDecisionRequest, current_user: Any) -> Dict[str, Any]:
        """Record the reviewer's decision and act on the allocation.

        Approval releases the hold; rejection revokes the allocation. Both need a
        written reason. Approval also needs the safeguards that apply and what
        consent the clients have given.
        """
        db = await self._get_db()
        actor_id = str(getattr(current_user, "id", "") or "")
        review = await db.conflict_reviews.find_one({"_id": review_id})
        if not review:
            raise _not_found("Conflict review not found")
        if review.get("state") != "open":
            raise _conflict("This conflict review has already been closed")
        if actor_id and actor_id == str(review.get("expert_user_id")):
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="A conflict of interest is not reviewed by the person it concerns",
            )
        approve = payload.decision == ConflictDecision.APPROVE
        if approve:
            for label, value in (("the confidentiality safeguards that apply", payload.safeguards),
                                 ("the clients' consent, or why none is needed", payload.client_consent)):
                if not value or len(value) < MIN_SAFEGUARD_LENGTH:
                    raise _bad_request(f"To approve, record {label}")

        now = datetime.utcnow()
        decision = {
            "state": "approved" if approve else "rejected",
            "decided_at": now,
            "decided_by": actor_id or None,
            "reason": payload.reason,
            "safeguards": payload.safeguards,
            "client_consent": payload.client_consent,
            "notice": APPROVAL_NOTICE if approve else None,
        }
        claimed = await db.conflict_reviews.update_one({"_id": review_id, "state": "open"}, {"$set": decision})
        if not claimed.modified_count:
            raise _conflict("This conflict review has already been closed")

        allocation = await db.expert_allocations.find_one({"_id": {"$in": _id_candidates([review["allocation_id"]])}})
        if allocation:
            stub = {**(allocation.get("conflict_review") or {}), "state": decision["state"],
                    "review_id": review_id, "decided_at": now}
            update: Dict[str, Any] = {"conflict_review": stub, "updated_at": now, "updated_by": actor_id or None}
            if not approve and str(allocation.get("status") or "") != "revoked":
                update.update({"status": "revoked", "revoked_at": now, "revoked_by": actor_id or None,
                               "status_reason": "Conflict-of-interest review: not approved"})
            await db.expert_allocations.update_one({"_id": allocation["_id"]}, {"$set": update})
            if "status" in update:
                saved = await db.expert_allocations.find_one({"_id": allocation["_id"]})
                await self.audit_service.emit(
                    action="expert_allocation.revoked",
                    actor_id=actor_id or None,
                    resource_type="expert_allocation",
                    resource_id=str(allocation["_id"]),
                    organization_id=str(allocation.get("organization_id")) if allocation.get("organization_id") else None,
                    project_id=str(allocation.get("project_id")) if allocation.get("project_id") else None,
                    # The client's audit view shows this event: it says why in
                    # general terms and names no other client.
                    reason="Conflict-of-interest review: not approved",
                    before=_without_review(allocation),
                    after=_without_review(saved),
                )
        saved_review = await db.conflict_reviews.find_one({"_id": review_id})
        await self.audit_service.emit(
            action=f"conflict_of_interest.{decision['state']}",
            actor_id=actor_id or None,
            resource_type="conflict_review",
            resource_id=review_id,
            reason=payload.reason,
            before=review,
            after=saved_review,
            metadata={"allocation_id": review.get("allocation_id")},
        )
        if approve and allocation:
            # The facts may have moved while the review waited: what this
            # decision did not cover is raised again rather than waved through.
            fresh = await db.expert_allocations.find_one({"_id": allocation["_id"]})
            remaining = await self.assess(fresh, skip_open=True) if allocation_state(fresh) in _STANDING_STATES else []
            if remaining:
                stub = await self.open_review(
                    allocation_id=str(allocation["_id"]), staff_id=str(allocation.get("expert_user_id")),
                    basis=remaining, effect=str(review.get("effect") or "held"),
                    trigger="facts_changed_during_review", actor_id=actor_id or None,
                )
                await db.expert_allocations.update_one({"_id": allocation["_id"]}, {"$set": {"conflict_review": stub}})
        return await self.get_review(review_id)

    # ------------------------------------------------------------------ #
    # Links between project records
    # ------------------------------------------------------------------ #
    @staticmethod
    def _link_out(link: Dict[str, Any]) -> Dict[str, Any]:
        item = dict(link)
        item["id"] = str(item.pop("_id"))
        for field in ("created_at", "removed_at"):
            if isinstance(item.get(field), datetime):
                item[field] = item[field].isoformat()
        return item

    async def list_links(self, *, include_removed: bool = False) -> List[Dict[str, Any]]:
        db = await self._get_db()
        query: Dict[str, Any] = {} if include_removed else {"status": "active"}
        links = await db.real_project_links.find(query).sort([("created_at", -1), ("_id", -1)]).to_list(length=2000)
        return [self._link_out(link) for link in links]

    async def create_link(self, payload: ProjectLinkRequest, current_user: Any) -> Dict[str, Any]:
        db = await self._get_db()
        actor_id = getattr(current_user, "id", None)
        pair = [(ref.organization_id.strip(), ref.project_id.strip()) for ref in payload.projects]
        if pair[0] == pair[1]:
            raise _bad_request("Name two different project records")
        for organization_id, project_id in pair:
            project = await db.projects.find_one({"_id": {"$in": _id_candidates([project_id])}})
            if not project:
                raise _bad_request("One of the project records does not exist")
            if str(project.get("organization_id") or project.get("organizationId") or "") != organization_id:
                raise _bad_request("A project record does not belong to the organisation named with it")
        key = pair_key(pair[0], pair[1])
        if await db.real_project_links.find_one({"pair_key": key, "status": "active"}):
            raise _conflict("These two project records are already linked. Remove that link before recording another.")
        now = datetime.utcnow()
        link = {
            "_id": uuid.uuid4().hex,
            "pair_key": key,
            "projects": [{"organization_id": organization_id, "project_id": project_id}
                         for organization_id, project_id in sorted(pair)],
            "relation": payload.relation.value,
            "reason": payload.reason,
            "status": "active",
            "created_at": now,
            "created_by": actor_id,
        }
        await db.real_project_links.insert_one(link)
        await self.audit_service.emit(
            action="conflict_of_interest.project_link_created",
            actor_id=actor_id,
            resource_type="real_project_link",
            resource_id=link["_id"],
            reason=payload.reason,
            after=link,
        )
        raised: List[str] = []
        if payload.relation == ProjectLinkRelation.SAME:
            raised = await self.reassess(actor_id=actor_id, trigger="project_records_linked")
        return {**self._link_out(link), "allocations_raised_for_review": raised}

    async def remove_link(self, link_id: str, reason: str, current_user: Any) -> Dict[str, Any]:
        db = await self._get_db()
        actor_id = getattr(current_user, "id", None)
        link = await db.real_project_links.find_one({"_id": link_id})
        if not link:
            raise _not_found("Link not found")
        if link.get("status") != "active":
            raise _conflict("This link has already been removed")
        now = datetime.utcnow()
        await db.real_project_links.update_one(
            {"_id": link_id},
            {"$set": {"status": "removed", "removed_at": now, "removed_by": actor_id, "removal_reason": reason}},
        )
        saved = await db.real_project_links.find_one({"_id": link_id})
        await self.audit_service.emit(
            action="conflict_of_interest.project_link_removed",
            actor_id=actor_id,
            resource_type="real_project_link",
            resource_id=link_id,
            reason=reason,
            before=link,
            after=saved,
        )
        raised: List[str] = []
        if link.get("relation") == ProjectLinkRelation.DISTINCT.value:
            # Removing "not the same project" lets a matching code count again.
            raised = await self.reassess(actor_id=actor_id, trigger="project_link_removed")
        return {**self._link_out(saved), "allocations_raised_for_review": raised}


def _without_review(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return {key: value for key, value in row.items() if key != "conflict_review"}
