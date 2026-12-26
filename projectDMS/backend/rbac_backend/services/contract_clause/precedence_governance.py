"""Governance of a project's order of priority between its contract documents.

:mod:`precedence` holds the order as one contract states it; the structure
service stores it per project. This module is how that stored order is kept
under control once it is in force:

* an authorised person **confirms** the recorded order, with a reason;
* a confirmed order is never edited in place. A change is **proposed** (by a
  Super Admin, ContraClaim Staff, an Organisation Admin or a Project Admin,
  each within the scope they are authorised for) with the contractual
  reference and the justification for it, and optionally the documents that
  support it. It is stored beside the order in force and changes nothing. A
  reviewer **approves** it (see ``APPROVES``: who may approve depends on who
  proposed), and only then does it replace the order in force; or rejects it,
  or its author withdraws it;
* supporting contractual documents already held for the project are **linked**
  to the order or to a proposal;
* every one of those steps is written to a **history** that is only ever added
  to, each row carrying the order as it stood, and to the audit trail;
* whether the **executed Contract Agreement** has been verified is its own
  record. It is never inferred from the order being confirmed, and the order
  being in force never waits for it.

The read side (:func:`read_approved_precedence`) is the one place search,
question answering and the drafting benches ask "which order is in force for
this project?". It answers only with an order a person has confirmed or
approved. A proposal awaiting review is reported as pending and never applied.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from ...core.permissions import Permissions
from .precedence import PrecedenceError, clean_profile_fields, order_statement

PROFILES = "contract_precedence_profiles"
CHANGES = "contract_precedence_changes"
HISTORY = "contract_precedence_history"
AGREEMENTS = "contract_agreement_verifications"

PENDING, APPROVED, REJECTED, WITHDRAWN = "pending_review", "approved", "rejected", "withdrawn"

#: Executed Contract Agreement: where its verification stands.
AGREEMENT_NOT_UPLOADED = "not_uploaded"
AGREEMENT_UPLOADED = "uploaded_not_reviewed"
AGREEMENT_VERIFIED = "verified"
#: How it came to be verified.
BASIS_REVIEW = "document_review"
BASIS_CONFIRMATION = "express_confirmation"
#: What the reviewer found the agreement does to the order of priority.
EFFECTS_ON_ORDER = ("none", "changes_order", "not_assessed")

#: Who a person is for the purpose of changing an order of priority.
SUPER_ADMIN, STAFF, ORG_ADMIN, PROJECT_ADMIN = (
    "super_admin", "contraclaim_staff", "organisation_admin", "project_admin",
)
ROLE_LABELS = {
    SUPER_ADMIN: "Super Admin",
    STAFF: "ContraClaim Staff",
    ORG_ADMIN: "Organisation Admin",
    PROJECT_ADMIN: "Project Admin",
}
#: Whose change each role may approve, besides a Super Admin, who may approve
#: any (owner decision, 22 Dec 2026). A Project Admin's change goes up to an
#: Organisation Admin; an Organisation Admin may approve an Organisation
#: Admin's change, their own included; a staff member's change is approved by
#: another staff member; a Super Admin's change by a Super Admin.
APPROVES = {
    ORG_ADMIN: frozenset({PROJECT_ADMIN, ORG_ADMIN}),
    STAFF: frozenset({STAFF}),
}
#: Roles whose own proposal they may not approve themselves.
NOT_OWN = frozenset({STAFF})

_ORDER_FIELDS = ("source_reference", "entries", "discrepancy_rule", "discipline_rules")


class PrecedenceGovernanceError(ValueError):
    """The step cannot be taken as asked; the message says what to do instead."""


class PrecedenceConflict(PrecedenceGovernanceError):
    """The record moved on since the caller read it."""


class PrecedenceForbidden(PermissionError):
    """The person may not take this step."""


class PrecedenceNotFound(LookupError):
    """No order, proposal or document answers to that identifier."""


def _public(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if doc is None:
        return None
    out: Dict[str, Any] = {}
    for key, value in doc.items():
        if key == "_id":
            continue
        out[key] = _plain(value)
    return out


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k != "_id"}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _actor_name(actor: Any) -> str:
    full = " ".join(
        part for part in (getattr(actor, "first_name", None), getattr(actor, "last_name", None)) if part
    ).strip()
    return full or str(getattr(actor, "username", None) or getattr(actor, "email", None) or "")


def order_snapshot(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The order itself, without who saved it: what a history row keeps."""
    record = record or {}
    return {
        "source_reference": record.get("source_reference") or "",
        "entries": [dict(entry) for entry in record.get("entries") or []],
        "discrepancy_rule": record.get("discrepancy_rule") or "",
        "discipline_rules": [dict(rule) for rule in record.get("discipline_rules") or []],
        "confirmed": bool(record.get("confirmed")),
        "revision": int(record.get("revision") or 0),
    }


async def record_history(
    db: Any,
    key: Dict[str, str],
    *,
    event: str,
    actor: Any,
    reason: Optional[str],
    profile: Optional[Dict[str, Any]] = None,
    change_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Add one row to the history. Rows are never updated or removed."""
    row = {
        "history_id": uuid.uuid4().hex,
        **key,
        "sequence": await db[HISTORY].count_documents(key) + 1,
        "event": event,
        "at": datetime.utcnow(),
        "actor_id": getattr(actor, "id", None),
        "actor_name": _actor_name(actor),
        "reason": reason,
        "change_id": change_id,
        "order": order_snapshot(profile) if profile is not None else None,
        "details": details or {},
    }
    await db[HISTORY].insert_one(dict(row))
    return row


class ContractPrecedenceService:
    """Confirm, change under review, evidence and history for one project's order."""

    def __init__(self, db: Any, policy_service: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service

    # ------------------------------------------------------------------ #
    async def _authorize(self, current_user: Any, permission: Any, key: Dict[str, str]) -> None:
        if self.policy_service is None:
            return
        await self.policy_service.authorize(
            current_user,
            permission,
            resource_type="contract_clause",
            organization_id=key["org_id"],
            project_id=key["project_id"],
        )

    async def _is_reviewer(self, current_user: Any, key: Dict[str, str]) -> bool:
        """Who confirms the order, verifies the Contract Agreement and removes a link.

        The Super Admin anywhere, and an Organisation Admin for their own
        organisation (owner's decision, 22 December 2026).
        """
        return await self._role(current_user, key) in (SUPER_ADMIN, ORG_ADMIN)

    async def _role(self, current_user: Any, key: Dict[str, str]) -> Optional[str]:
        """Which of the four roles the person holds for this organisation, highest first.

        The role says who may propose and approve; whether the person reaches
        this project at all is the policy check's answer, made separately.
        """
        from ..scope_service import ScopeService

        scope = ScopeService(self.db)
        if scope.is_superadmin(current_user):
            return SUPER_ADMIN
        if scope.is_staff(current_user):
            return STAFF
        names = scope.role_names(current_user)
        if "orgadmin" in names and key["org_id"] in await scope.client_organization_ids(current_user):
            return ORG_ADMIN
        if "projectadmin" in names:
            return PROJECT_ADMIN
        return None

    @staticmethod
    def _may_decide(role: Optional[str], current_user: Any, change: Dict[str, Any]) -> bool:
        if role == SUPER_ADMIN:
            return True
        proposer_role = change.get("proposed_by_role")
        if role is None or proposer_role not in APPROVES.get(role, frozenset()):
            return False
        own = str(change.get("proposed_by")) == str(getattr(current_user, "id", ""))
        return not (own and role in NOT_OWN)

    @staticmethod
    def approver_hint(change: Dict[str, Any]) -> str:
        """Who can approve this proposal, in words for the screen and a refusal."""
        proposer_role = change.get("proposed_by_role")
        if proposer_role == PROJECT_ADMIN:
            return "An Organisation Admin of this organisation, or a Super Admin, approves this change."
        if proposer_role == ORG_ADMIN:
            return "An Organisation Admin of this organisation (the proposer included), or a Super Admin, approves this change."
        if proposer_role == STAFF:
            return "Another ContraClaim Staff member allocated to this project, or a Super Admin, approves this change."
        return "A Super Admin approves this change."

    async def _require_reviewer(self, current_user: Any, key: Dict[str, str], what: str) -> None:
        if not await self._is_reviewer(current_user, key):
            raise PrecedenceForbidden(
                f"Only a Super Admin, or an Organisation Admin of this organisation, can {what}"
            )

    @staticmethod
    def _text(value: Optional[str], minimum: int, ask: str) -> str:
        cleaned = (value or "").strip()
        if len(cleaned) < minimum:
            raise PrecedenceGovernanceError(f"{ask} (at least {minimum} characters)")
        return cleaned

    async def _audit(self, action: str, current_user: Any, key: Dict[str, str], reason: Optional[str],
                     after: Dict[str, Any], resource_type: str = "contract_precedence_profile") -> None:
        from ..audit_event_service import AuditEventService

        await AuditEventService(self.db).emit(
            action=action,
            actor_id=getattr(current_user, "id", None),
            resource_type=resource_type,
            resource_id=f"{key['project_id']}:{key['contract_id']}",
            organization_id=key["org_id"],
            project_id=key["project_id"],
            reason=reason,
            after=after,
        )

    @staticmethod
    def _key(org_id: str, project_id: str, contract_id: str) -> Dict[str, str]:
        if not org_id or not project_id:
            raise PrecedenceGovernanceError("Select the organisation and the project first")
        return {"org_id": str(org_id), "project_id": str(project_id), "contract_id": str(contract_id or "primary")}

    async def _documents(self, key: Dict[str, str], document_ids: Sequence[str]) -> List[Dict[str, Any]]:
        """The named documents, each held for this project. Anything else is refused."""
        from bson import ObjectId

        found: List[Dict[str, Any]] = []
        for wanted_id in dict.fromkeys(str(d).strip() for d in document_ids if str(d).strip()):
            candidates: List[Any] = [wanted_id]
            try:
                candidates.append(ObjectId(wanted_id))
            except Exception:
                pass
            document = None
            for candidate in candidates:
                document = await self.db.documents.find_one({"_id": candidate})
                if document:
                    break
            # One answer for "does not exist" and "belongs elsewhere": a
            # document of another project is not disclosed by a different error.
            if (
                not document
                or str(document.get("organization_id") or "") != key["org_id"]
                or str(document.get("project_id") or "") != key["project_id"]
            ):
                raise PrecedenceNotFound(f"Document {wanted_id} is not held for this project")
            found.append(
                {
                    "document_id": str(document.get("_id")),
                    "name": str(
                        document.get("subject")
                        or document.get("filename")
                        or document.get("original_filename")
                        or document.get("title")
                        or "Document"
                    ),
                    "upload_type": str(document.get("uploadType") or document.get("upload_type") or ""),
                }
            )
        return found

    async def _profile(self, key: Dict[str, str]) -> Optional[Dict[str, Any]]:
        return await self.db[PROFILES].find_one(key)

    async def _agreement(self, key: Dict[str, str]) -> Dict[str, Any]:
        stored = await self.db[AGREEMENTS].find_one(key)
        if stored:
            return stored
        return {**key, "status": AGREEMENT_NOT_UPLOADED, "verified": False, "revision": 0}

    # ------------------------------------------------------------------ #
    # Read
    # ------------------------------------------------------------------ #
    async def overview(self, current_user: Any, *, org_id: str, project_id: str,
                       contract_id: str = "primary") -> Dict[str, Any]:
        key = self._key(org_id, project_id, contract_id)
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, key)
        profile = await self._profile(key)
        changes = [
            _public(row)
            async for row in self.db[CHANGES].find(key).sort("proposed_at", -1).limit(50)
        ]
        history = [
            _public(row)
            async for row in self.db[HISTORY].find(key).sort("sequence", -1).limit(200)
        ]
        role = await self._role(current_user, key)
        can_manage = True
        if self.policy_service is not None:
            try:
                await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
            except Exception:
                can_manage = False
        for change in changes:
            if change and change.get("status") == PENDING:
                change["can_decide"] = can_manage and self._may_decide(role, current_user, change)
                change["can_withdraw"] = can_manage and (
                    change["can_decide"] or str(change.get("proposed_by")) == str(getattr(current_user, "id", ""))
                )
                change["approver_hint"] = self.approver_hint(change)
        return {
            "profile": _public(profile),
            "in_force": bool(profile and profile.get("confirmed")),
            "pending_change": next((c for c in changes if c and c.get("status") == PENDING), None),
            "changes": changes,
            "history": history,
            "agreement": _public(await self._agreement(key)),
            "your_role": ROLE_LABELS.get(role or ""),
            # Linking documents and the uploaded agreement: the permission alone.
            "can_manage": can_manage,
            "can_propose": can_manage and role is not None,
            # Confirming the order and verifying the Contract Agreement.
            "can_review": can_manage and role in (SUPER_ADMIN, ORG_ADMIN),
        }

    # ------------------------------------------------------------------ #
    # Confirm the recorded order
    # ------------------------------------------------------------------ #
    async def confirm(self, current_user: Any, *, org_id: str, project_id: str, contract_id: str = "primary",
                      expected_revision: int, reason: str) -> Dict[str, Any]:
        """A reviewer confirms the recorded order as the one in force.

        Confirming again later (after reading an amendment, say) changes
        nothing in the order and is still written to the history.
        """
        key = self._key(org_id, project_id, contract_id)
        reason = self._text(reason, 10, "State the reason")
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
        await self._require_reviewer(current_user, key, "confirm a project's order of priority")
        profile = await self._profile(key)
        if not profile:
            raise PrecedenceNotFound("No order of priority is recorded for this project")
        if int(profile.get("revision") or 0) != int(expected_revision):
            raise PrecedenceConflict(
                "The recorded order changed since it was shown to you. Read it again before confirming."
            )
        now = datetime.utcnow()
        already = bool(profile.get("confirmed"))
        update = {
            "confirmed": True,
            "confirmed_by": getattr(current_user, "id", None),
            "confirmed_by_name": _actor_name(current_user),
            "confirmed_at": now,
            "confirmation_reason": reason,
            "updated_by": getattr(current_user, "id", None),
            "updated_at": now,
        }
        result = await self.db[PROFILES].update_one({**key, "revision": profile.get("revision")}, {"$set": update})
        if not result.matched_count:
            raise PrecedenceConflict("The recorded order changed while you were confirming it. Read it again.")
        profile = {**profile, **update}
        await record_history(
            self.db, key, event="order_reconfirmed" if already else "order_confirmed", actor=current_user,
            reason=reason, profile=profile,
        )
        await self._audit(
            "contract_precedence.confirmed", current_user, key, reason,
            {"revision": profile.get("revision"), "already_confirmed": already,
             "entries": [e.get("label") for e in profile.get("entries") or []]},
        )
        from .authority_graph import reconcile_after_change

        # The confirmed order is what the authority graph shows from now on.
        await reconcile_after_change(self.db, project=(org_id, project_id))
        return _public(profile) or {}

    # ------------------------------------------------------------------ #
    # Change under review
    # ------------------------------------------------------------------ #
    async def propose_change(self, current_user: Any, *, org_id: str, project_id: str, contract_id: str = "primary",
                             source_reference: str, entries: List[Dict[str, Any]], discrepancy_rule: str = "",
                             discipline_rules: Optional[List[Dict[str, Any]]] = None,
                             contractual_reference: str, justification: str,
                             supporting_document_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Store a proposed order beside the one in force. Nothing takes effect."""
        key = self._key(org_id, project_id, contract_id)
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
        role = await self._role(current_user, key)
        if role is None:
            raise PrecedenceForbidden(
                "Only a Super Admin, ContraClaim Staff, an Organisation Admin or a Project Admin "
                "can propose a change to the order of priority"
            )
        reference = self._text(
            contractual_reference, 5,
            "Give the contractual reference for the change (the agreement, amendment or clause that requires it)",
        )
        justification = self._text(justification, 20, "Explain why the order has to change")
        try:
            proposed = clean_profile_fields(
                organization_id=key["org_id"], project_id=key["project_id"], contract_id=key["contract_id"],
                source_reference=source_reference, entries=entries, discrepancy_rule=discrepancy_rule,
                discipline_rules=discipline_rules,
            )
        except PrecedenceError as exc:
            raise PrecedenceGovernanceError(str(exc)) from None
        if await self.db[CHANGES].find_one({**key, "status": PENDING}):
            raise PrecedenceGovernanceError(
                "A proposed change is already awaiting review for this project. "
                "It has to be approved, rejected or withdrawn before another is proposed."
            )
        profile = await self._profile(key)
        if profile and all(order_snapshot(profile)[f] == proposed[f] for f in _ORDER_FIELDS):
            raise PrecedenceGovernanceError("The proposal is the same as the order already recorded")
        documents = await self._documents(key, supporting_document_ids or [])
        now = datetime.utcnow()
        change: Dict[str, Any] = {
            "change_id": uuid.uuid4().hex,
            **key,
            "status": PENDING,
            "base_revision": int((profile or {}).get("revision") or 0),
            "proposed": proposed,
            "contractual_reference": reference,
            "justification": justification,
            "supporting_documents": documents,
            "proposed_by": getattr(current_user, "id", None),
            "proposed_by_name": _actor_name(current_user),
            "proposed_by_role": role,
            "proposed_at": now,
            "decided_by": None,
            "decided_by_name": None,
            "decided_at": None,
            "decision_reason": None,
        }
        await self.db[CHANGES].insert_one(dict(change))
        await record_history(
            self.db, key, event="change_proposed", actor=current_user, reason=justification, profile=profile,
            change_id=change["change_id"],
            details={"contractual_reference": reference, "proposed": proposed,
                     "supporting_documents": documents, "proposed_by_role": role},
        )
        await self._audit(
            "contract_precedence.change_proposed", current_user, key, justification,
            {"change_id": change["change_id"], "base_revision": change["base_revision"],
             "contractual_reference": reference,
             "entries": [e["label"] for e in proposed["entries"]],
             "supporting_documents": [d["document_id"] for d in documents]},
        )
        return _public(change) or {}

    async def _pending(self, key_filter: Dict[str, str], change_id: str) -> Dict[str, Any]:
        change = await self.db[CHANGES].find_one({"change_id": change_id, **key_filter})
        if not change:
            raise PrecedenceNotFound("No such proposed change for this project")
        if change.get("status") != PENDING:
            raise PrecedenceGovernanceError(
                f"This proposal is already {str(change.get('status')).replace('_', ' ')}"
            )
        return change

    async def decide_change(self, current_user: Any, *, org_id: str, project_id: str, change_id: str,
                            approve: bool, reason: str) -> Dict[str, Any]:
        """A reviewer approves or rejects a proposal. Approval puts it in force."""
        scope = {"org_id": str(org_id), "project_id": str(project_id)}
        change = await self._pending(scope, change_id)
        key = self._key(change["org_id"], change["project_id"], change["contract_id"])
        reason = self._text(reason, 10, "State the reason for the decision")
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
        role = await self._role(current_user, key)
        if not self._may_decide(role, current_user, change):
            raise PrecedenceForbidden(f"You cannot decide this proposal. {self.approver_hint(change)}")
        now = datetime.utcnow()
        decision = {
            "decided_by": getattr(current_user, "id", None),
            "decided_by_name": _actor_name(current_user),
            "decided_by_role": role,
            "decided_at": now,
            "decision_reason": reason,
        }
        profile = await self._profile(key)
        if not approve:
            await self._close(change, REJECTED, decision)
            await record_history(self.db, key, event="change_rejected", actor=current_user, reason=reason,
                                 profile=profile, change_id=change_id, details={"decided_by_role": role})
            await self._audit("contract_precedence.change_rejected", current_user, key, reason,
                              {"change_id": change_id})
            return {"change": _public({**change, "status": REJECTED, **decision}), "profile": _public(profile)}

        current_revision = int((profile or {}).get("revision") or 0)
        if current_revision != int(change.get("base_revision") or 0):
            raise PrecedenceConflict(
                "The order in force changed after this proposal was written. "
                "Reject or withdraw it and propose the change again against the current order."
            )
        proposed = change["proposed"]
        documents = list((profile or {}).get("supporting_documents") or [])
        known = {d.get("document_id") for d in documents}
        for document in change.get("supporting_documents") or []:
            if document.get("document_id") not in known:
                documents.append({**document, "linked_by": change.get("proposed_by"),
                                  "linked_by_name": change.get("proposed_by_name"), "linked_at": now,
                                  "note": f"Supports the change approved on {now.date().isoformat()}"})
        record = {
            **key,
            **{field: proposed[field] for field in _ORDER_FIELDS},
            "confirmed": True,
            "confirmed_by": decision["decided_by"],
            "confirmed_by_name": decision["decided_by_name"],
            "confirmed_at": now,
            "confirmation_reason": reason,
            "contractual_reference": change.get("contractual_reference"),
            "approved_change_id": change_id,
            "supporting_documents": documents,
            "revision": current_revision + 1,
            "updated_by": decision["decided_by"],
            "updated_at": now,
        }
        if profile:
            result = await self.db[PROFILES].update_one({**key, "revision": profile.get("revision")}, {"$set": record})
            if not result.matched_count:
                raise PrecedenceConflict("The order in force changed while you were approving. Read it again.")
        else:
            await self.db[PROFILES].insert_one(dict(record))
        await self._close(change, APPROVED, {**decision, "approved_revision": record["revision"]})
        await record_history(
            self.db, key, event="change_approved", actor=current_user, reason=reason, profile=record,
            change_id=change_id,
            details={"contractual_reference": change.get("contractual_reference"),
                     "justification": change.get("justification"),
                     "proposed_by": change.get("proposed_by"), "proposed_by_name": change.get("proposed_by_name"),
                     "proposed_by_role": change.get("proposed_by_role"), "decided_by_role": role,
                     "previous_order": order_snapshot(profile) if profile else None},
        )
        await self._audit(
            "contract_precedence.change_approved", current_user, key, reason,
            {"change_id": change_id, "revision": record["revision"],
             "entries": [e.get("label") for e in record["entries"]],
             "proposed_by": change.get("proposed_by"),
             "proposed_by_role": change.get("proposed_by_role"), "decided_by_role": role},
        )
        from .authority_graph import reconcile_after_change

        await reconcile_after_change(self.db, project=(org_id, project_id))
        return {"change": _public({**change, "status": APPROVED, **decision}), "profile": _public(record)}

    async def _close(self, change: Dict[str, Any], status: str, fields: Dict[str, Any]) -> None:
        result = await self.db[CHANGES].update_one(
            {"change_id": change["change_id"], "status": PENDING}, {"$set": {"status": status, **fields}}
        )
        if not result.matched_count:
            raise PrecedenceConflict("Someone else has just decided this proposal. Read it again.")

    async def withdraw_change(self, current_user: Any, *, org_id: str, project_id: str, change_id: str,
                              reason: str) -> Dict[str, Any]:
        scope = {"org_id": str(org_id), "project_id": str(project_id)}
        change = await self._pending(scope, change_id)
        key = self._key(change["org_id"], change["project_id"], change["contract_id"])
        reason = self._text(reason, 10, "State the reason for withdrawing it")
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
        own = str(change.get("proposed_by")) == str(getattr(current_user, "id", ""))
        if not own and not self._may_decide(await self._role(current_user, key), current_user, change):
            raise PrecedenceForbidden(
                "Only the person who proposed the change, or someone who can approve it, can withdraw it"
            )
        fields = {"decided_by": getattr(current_user, "id", None), "decided_by_name": _actor_name(current_user),
                  "decided_at": datetime.utcnow(), "decision_reason": reason}
        await self._close(change, WITHDRAWN, fields)
        await record_history(self.db, key, event="change_withdrawn", actor=current_user, reason=reason,
                             profile=await self._profile(key), change_id=change_id)
        await self._audit("contract_precedence.change_withdrawn", current_user, key, reason, {"change_id": change_id})
        return _public({**change, "status": WITHDRAWN, **fields}) or {}

    # ------------------------------------------------------------------ #
    # Supporting documents of the order in force
    # ------------------------------------------------------------------ #
    async def link_documents(self, current_user: Any, *, org_id: str, project_id: str, contract_id: str = "primary",
                             document_ids: Sequence[str], note: str) -> Dict[str, Any]:
        """Link documents held for the project to its recorded order. The order is not changed."""
        key = self._key(org_id, project_id, contract_id)
        note = self._text(note, 10, "Say what the document shows")
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
        profile = await self._profile(key)
        if not profile:
            raise PrecedenceNotFound("Record the project's order of priority before linking documents to it")
        documents = await self._documents(key, document_ids)
        if not documents:
            raise PrecedenceGovernanceError("Name at least one document")
        now = datetime.utcnow()
        linked = list(profile.get("supporting_documents") or [])
        known = {d.get("document_id") for d in linked}
        added = [
            {**document, "linked_by": getattr(current_user, "id", None), "linked_by_name": _actor_name(current_user),
             "linked_at": now, "note": note}
            for document in documents if document["document_id"] not in known
        ]
        if not added:
            raise PrecedenceGovernanceError("Those documents are already linked")
        await self.db[PROFILES].update_one(key, {"$set": {"supporting_documents": linked + added}})
        profile = {**profile, "supporting_documents": linked + added}
        await record_history(self.db, key, event="document_linked", actor=current_user, reason=note, profile=profile,
                             details={"documents": added})
        await self._audit("contract_precedence.document_linked", current_user, key, note,
                          {"documents": [d["document_id"] for d in added]})
        return _public(profile) or {}

    async def unlink_document(self, current_user: Any, *, org_id: str, project_id: str,
                              contract_id: str = "primary", document_id: str, reason: str) -> Dict[str, Any]:
        key = self._key(org_id, project_id, contract_id)
        reason = self._text(reason, 10, "State the reason")
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
        await self._require_reviewer(current_user, key, "remove a supporting document from the order of priority")
        profile = await self._profile(key)
        linked = list((profile or {}).get("supporting_documents") or [])
        kept = [d for d in linked if str(d.get("document_id")) != str(document_id)]
        if not profile or len(kept) == len(linked):
            raise PrecedenceNotFound("That document is not linked to this project's order of priority")
        await self.db[PROFILES].update_one(key, {"$set": {"supporting_documents": kept}})
        profile = {**profile, "supporting_documents": kept}
        removed = [d for d in linked if str(d.get("document_id")) == str(document_id)]
        # The link is removed; the row saying it was once linked stays.
        await record_history(self.db, key, event="document_unlinked", actor=current_user, reason=reason,
                             profile=profile, details={"documents": removed})
        await self._audit("contract_precedence.document_unlinked", current_user, key, reason,
                          {"documents": [document_id]})
        return _public(profile) or {}

    # ------------------------------------------------------------------ #
    # Executed Contract Agreement: its own record
    # ------------------------------------------------------------------ #
    async def update_agreement(self, current_user: Any, *, org_id: str, project_id: str,
                               contract_id: str = "primary", action: str, document_id: Optional[str] = None,
                               statement: str = "", effect_on_order: str = "not_assessed",
                               reason: str) -> Dict[str, Any]:
        """Record where verification of the executed Contract Agreement stands.

        ``link_document``: the executed agreement is held as a project document
        (uploaded, not yet reviewed). ``verify_reviewed``: a reviewer has read
        the linked document. ``confirm_provisions``: a reviewer expressly
        confirms its relevant provisions without the document being held.
        ``withdraw``: the verification is taken back. Nothing here touches the
        order of priority; where the agreement changes the order, that is a
        proposal like any other.
        """
        key = self._key(org_id, project_id, contract_id)
        reason = self._text(reason, 10, "State the reason")
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, key)
        if effect_on_order not in EFFECTS_ON_ORDER:
            raise PrecedenceGovernanceError("Say whether the agreement changes the order of priority")
        current = await self._agreement(key)
        now = datetime.utcnow()
        actor = {"id": getattr(current_user, "id", None), "name": _actor_name(current_user)}
        record: Dict[str, Any] = {k: v for k, v in current.items() if k != "_id"}

        if action == "link_document":
            if not document_id:
                raise PrecedenceGovernanceError("Name the uploaded Contract Agreement")
            document = (await self._documents(key, [document_id]))[0]
            if record.get("status") == AGREEMENT_VERIFIED:
                raise PrecedenceGovernanceError(
                    "The agreement is recorded as verified. Withdraw that verification before linking another document."
                )
            record.update({"status": AGREEMENT_UPLOADED, "verified": False, "document": document,
                           "linked_by": actor["id"], "linked_by_name": actor["name"], "linked_at": now})
            event = "agreement_document_linked"
        elif action == "verify_reviewed":
            await self._require_reviewer(current_user, key, "mark the executed Contract Agreement as verified")
            if document_id:
                record["document"] = (await self._documents(key, [document_id]))[0]
            if not record.get("document"):
                raise PrecedenceGovernanceError(
                    "No Contract Agreement is uploaded and linked. Upload it and link it first, or confirm its "
                    "relevant provisions expressly."
                )
            # The linked document must still be held for the project.
            await self._documents(key, [record["document"]["document_id"]])
            if effect_on_order == "not_assessed":
                raise PrecedenceGovernanceError(
                    "Say whether the executed agreement changes the order of priority or leaves it as it is"
                )
            record.update({"status": AGREEMENT_VERIFIED, "verified": True, "basis": BASIS_REVIEW,
                           "statement": self._text(statement, 20, "Record what was reviewed and found"),
                           "effect_on_order": effect_on_order, "verified_by": actor["id"],
                           "verified_by_name": actor["name"], "verified_at": now})
            event = "agreement_verified_by_review"
        elif action == "confirm_provisions":
            await self._require_reviewer(current_user, key, "confirm the provisions of the executed Contract Agreement")
            if effect_on_order == "not_assessed":
                raise PrecedenceGovernanceError(
                    "Say whether the executed agreement changes the order of priority or leaves it as it is"
                )
            record.update({"status": AGREEMENT_VERIFIED, "verified": True, "basis": BASIS_CONFIRMATION,
                           "statement": self._text(statement, 20, "State the provisions you are confirming"),
                           "effect_on_order": effect_on_order, "verified_by": actor["id"],
                           "verified_by_name": actor["name"], "verified_at": now})
            event = "agreement_provisions_confirmed"
        elif action == "withdraw":
            await self._require_reviewer(current_user, key, "withdraw verification of the executed Contract Agreement")
            if record.get("status") != AGREEMENT_VERIFIED:
                raise PrecedenceGovernanceError("The agreement is not recorded as verified")
            record.update({"status": AGREEMENT_UPLOADED if record.get("document") else AGREEMENT_NOT_UPLOADED,
                           "verified": False, "basis": None, "statement": "", "effect_on_order": "not_assessed",
                           "verified_by": None, "verified_by_name": None, "verified_at": None})
            event = "agreement_verification_withdrawn"
        else:
            raise PrecedenceGovernanceError("Unknown step for the Contract Agreement record")

        record.update({**key, "revision": int(current.get("revision") or 0) + 1,
                       "updated_by": actor["id"], "updated_at": now})
        await self.db[AGREEMENTS].update_one(key, {"$set": record}, upsert=True)
        await record_history(
            self.db, key, event=event, actor=current_user, reason=reason, profile=await self._profile(key),
            details={"status": record["status"], "basis": record.get("basis"),
                     "document": record.get("document"), "statement": record.get("statement"),
                     "effect_on_order": record.get("effect_on_order")},
        )
        await self._audit(
            f"contract_agreement.{event.removeprefix('agreement_')}", current_user, key, reason,
            {"status": record["status"], "basis": record.get("basis"),
             "document_id": (record.get("document") or {}).get("document_id"),
             "effect_on_order": record.get("effect_on_order")},
            resource_type="contract_agreement_verification",
        )
        out = _public(record) or {}
        if record.get("verified") and record.get("effect_on_order") == "changes_order":
            out["next_step"] = (
                "The order of priority in force is unchanged. Propose the change the agreement requires; "
                "it takes effect when it is reviewed and approved."
            )
        return out


# ---------------------------------------------------------------------- #
# Read side: the one answer to "which order is in force for this project?"
# ---------------------------------------------------------------------- #
@dataclass(frozen=True)
class ApprovedPrecedence:
    """What search, question answering and the benches may apply.

    ``status`` is ``approved`` only for an order a person confirmed or
    approved. Every other status carries the reason in ``problem`` and no
    order to apply.
    """

    status: str  # approved | unconfirmed | not_configured | ambiguous | unreadable
    record: Optional[Dict[str, Any]] = None
    problem: Optional[str] = None
    pending_change: bool = False
    agreement_verified: bool = False

    @property
    def approved(self) -> bool:
        return self.status == "approved" and self.record is not None

    def summary(self) -> Dict[str, Any]:
        """A small, serialisable description for a drafting context."""
        record = self.record or {}
        return {
            "status": self.status,
            "problem": self.problem,
            "source_reference": record.get("source_reference") if self.approved else None,
            "revision": record.get("revision") if self.approved else None,
            "entries": [
                {"label": e.get("label"), "name": e.get("name")} for e in record.get("entries") or []
            ] if self.approved else [],
            "discrepancy_rule": record.get("discrepancy_rule") if self.approved else None,
            "pending_change": self.pending_change,
            "contract_agreement_verified": self.agreement_verified,
        }


async def read_approved_precedence(db: Any, org_id: Optional[str], project_id: Optional[str]) -> ApprovedPrecedence:
    """The order in force for a project, or why there is none to apply. Never raises."""
    if not org_id or not project_id:
        return ApprovedPrecedence("not_configured", problem="no project is selected")
    try:
        from .structure_service import load_project_profile

        record, problem = await load_project_profile(db, str(org_id), str(project_id))
        if record is None:
            status = "ambiguous" if problem and "more than one" in problem else "not_configured"
            return ApprovedPrecedence(status, problem=problem)
        key = {"org_id": str(org_id), "project_id": str(project_id),
               "contract_id": str(record.get("contract_id") or "primary")}
        pending = bool(await db[CHANGES].find_one({**key, "status": PENDING}, {"_id": 1}))
        agreement = await db[AGREEMENTS].find_one(key, {"verified": 1})
        verified = bool(agreement and agreement.get("verified"))
        if problem:
            return ApprovedPrecedence("unconfirmed", record=record, problem=problem, pending_change=pending,
                                      agreement_verified=verified)
        return ApprovedPrecedence("approved", record=record, pending_change=pending, agreement_verified=verified)
    except Exception as exc:  # the caller's own answer must not fail on this
        return ApprovedPrecedence("unreadable", problem=f"the project's order of priority could not be read ({exc})")


def precedence_instruction(approved: ApprovedPrecedence) -> Optional[str]:
    """The order in force as an instruction for a model, or None when there is none.

    None means the caller keeps whatever it said before this existed; this
    function never invents an order for a project that has not approved one.
    """
    if not approved.approved:
        return None
    from .structure_service import profile_from_record

    try:
        profile = profile_from_record(approved.record or {})
    except Exception:
        return None
    if not profile.entries:
        return None
    lines = [
        "Order of priority of the contract documents approved for this project "
        f"({profile.source_reference}), highest first: {order_statement(profile)}.",
        "Where two of these documents conflict, the one earlier in this list prevails. "
        "Apply this order and no other. Where it does not settle a conflict, state the conflict "
        "and say that contractual review is needed; do not choose.",
    ]
    if profile.discrepancy_rule:
        lines.append(f"The contract's own rule for a discrepancy: {profile.discrepancy_rule}")
    if not approved.agreement_verified:
        lines.append(
            "The executed Contract Agreement has not been verified in this system. Do not state what it "
            "provides unless the evidence contains it; say that it is not available where it matters."
        )
    return " ".join(lines)


__all__ = [
    "AGREEMENTS",
    "CHANGES",
    "HISTORY",
    "ApprovedPrecedence",
    "ContractPrecedenceService",
    "PrecedenceConflict",
    "PrecedenceForbidden",
    "PrecedenceGovernanceError",
    "PrecedenceNotFound",
    "order_snapshot",
    "precedence_instruction",
    "read_approved_precedence",
    "record_history",
]
