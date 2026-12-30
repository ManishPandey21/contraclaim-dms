"""Decision documents: awards, judgments, orders, settlements, Engineer's determinations.

Owner's decisions of 26 December 2026:

* A definitive finding on entitlement, breach, liability or responsibility
  comes only from a verified source document, attributed to its issuing
  authority with its legal status. Nobody declares one by hand.
* Only a Super Admin, or an Organisation Admin inside their own organisation,
  classifies a document as an arbitral award, court judgment or court order.
* Classifying a document establishes nothing about its authenticity or
  correctness. The source is verified separately, by a different person,
  before anything read from it can be relied on.
* The issuing authority, case reference, parties, decision date and project
  are recorded. Later stays, modifications, challenges and orders are recorded
  against the decision they affect.
* A duplicate or wrongly classified document must not create duplicate or
  false findings.

This module is the record of a decision document and its verification. It
extracts nothing: reading a verified decision into findings is a later step,
and it only ever starts from ``reliance_eligible``.

Every step is appended to ``decision_document_history`` and audited; nothing
is deleted. The original file and its versions stay in ``documents``.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence
from uuid import uuid4

from ..core.permissions import Permissions

__all__ = [
    "CLASSIFIER_ROLES",
    "DECISIONS",
    "DecisionConflict",
    "DecisionDocumentService",
    "DecisionError",
    "DecisionForbidden",
    "DecisionNotFound",
    "HISTORY",
    "KIND_LABELS",
    "KINDS",
    "LEGAL_EFFECTS",
    "reliance_eligible",
]

DECISIONS = "decision_documents"
HISTORY = "decision_document_history"

ARBITRAL_AWARD = "arbitral_award"
COURT_JUDGMENT = "court_judgment"
COURT_ORDER = "court_order"
BINDING_SETTLEMENT = "binding_settlement"
ENGINEERS_DETERMINATION = "engineers_determination"

KIND_LABELS = {
    ARBITRAL_AWARD: "Arbitral Award",
    COURT_JUDGMENT: "Court Judgment",
    COURT_ORDER: "Court Order",
    BINDING_SETTLEMENT: "Binding Settlement",
    ENGINEERS_DETERMINATION: "Engineer's Determination",
}
KINDS = frozenset(KIND_LABELS)

SUPER_ADMIN, ORG_ADMIN, PROJECT_ADMIN = "super_admin", "organisation_admin", "project_admin"

#: Who may classify, and who may verify the source of, each kind: the owner's
#: decision of 26 Dec 2026 ("Final Governance Decisions", section 4), always
#: inside the person's own organisation and project scope. One setting.
CLASSIFIER_ROLES: Dict[str, FrozenSet[str]] = {
    ARBITRAL_AWARD: frozenset({SUPER_ADMIN, ORG_ADMIN}),
    COURT_JUDGMENT: frozenset({SUPER_ADMIN, ORG_ADMIN}),
    COURT_ORDER: frozenset({SUPER_ADMIN, ORG_ADMIN}),
    BINDING_SETTLEMENT: frozenset({SUPER_ADMIN, ORG_ADMIN}),
    ENGINEERS_DETERMINATION: frozenset({SUPER_ADMIN, ORG_ADMIN, PROJECT_ADMIN}),
}

CLASSIFIED = "classified_unverified"
SOURCE_VERIFIED = "source_verified"
WITHDRAWN = "withdrawn"

IN_FORCE = "in_force"
#: What a later decision does to an earlier one, and the legal status it leaves.
LEGAL_EFFECTS = {
    "stayed": "stayed",
    "modified": "modified",
    "challenged": "under_challenge",
    "set_aside": "set_aside",
    "superseded": "superseded",
    "upheld": IN_FORCE,
    "stay_lifted": IN_FORCE,
}
#: A decision in one of these states is not relied on, whatever was verified.
_NOT_RELIABLE = frozenset({"stayed", "set_aside", "superseded"})

#: The decision's own character, as the document states it. Recorded apart
#: from the legal status, which is what later decisions have done to it.
NOT_STATED = "not_stated"
FINALITY = frozenset({"interim", "final", NOT_STATED})
BINDING = frozenset({"binding", "non_binding", NOT_STATED})


def _character(finality: Any, binding: Any) -> Dict[str, str]:
    chosen_finality = str(finality or NOT_STATED).strip().lower()
    chosen_binding = str(binding or NOT_STATED).strip().lower()
    if chosen_finality not in FINALITY:
        raise DecisionError("Say whether the decision is interim or final: " + ", ".join(sorted(FINALITY)))
    if chosen_binding not in BINDING:
        raise DecisionError("Say whether the decision is binding: " + ", ".join(sorted(BINDING)))
    return {"finality": chosen_finality, "binding": chosen_binding}

_VERIFICATION_METHODS = frozenset(
    {"certified_copy", "signed_original", "court_or_tribunal_registry", "counterparty_confirmation", "other"}
)


class DecisionError(ValueError):
    """The request cannot be recorded as given."""


class DecisionConflict(DecisionError):
    """It would duplicate, or contradict the state of, an existing record."""


class DecisionForbidden(PermissionError):
    """This person may not take this step."""


class DecisionNotFound(LookupError):
    """No such record in this project."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _plain(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k != "_id"}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _norm(value: Any) -> str:
    """A case reference or authority compared without case, spacing or punctuation."""
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _text(value: Any, ask: str, minimum: int = 2) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) < minimum:
        raise DecisionError(ask)
    return cleaned


def _date(value: Any) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        parsed = value
    else:
        try:
            parsed = date.fromisoformat(str(value or "").strip()[:10])
        except ValueError as exc:
            raise DecisionError("Give the decision date as YYYY-MM-DD") from exc
    if parsed > _now().date():
        raise DecisionError("The decision date cannot be in the future")
    return parsed.isoformat()


def reliance_eligible(record: Optional[Mapping[str, Any]]) -> bool:
    """Whether anything read from this decision may be relied on at all.

    Classification alone never is. The source must have been verified by a
    different person, the record not withdrawn, and the decision not stayed or
    set aside. Each finding still needs its own verification on top of this.
    """
    if not record:
        return False
    return (
        record.get("status") == SOURCE_VERIFIED
        and record.get("legal_status", IN_FORCE) not in _NOT_RELIABLE
    )


async def publish_adjudication(db: Any, key: Mapping[str, str], decision_ids: Sequence[Any]) -> str:
    """Bring the adjudication layer of the graph in step with the records. Never raises."""
    from .adjudication_graph import reconcile_decisions

    return await reconcile_decisions(db, key["organization_id"], key["project_id"], decision_ids)


class DecisionDocumentService:
    def __init__(self, db: Any, policy_service: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service

    # ------------------------------------------------------------------ #
    @staticmethod
    def _key(org_id: Any, project_id: Any) -> Dict[str, str]:
        if not org_id or not project_id:
            raise DecisionError("Select the organisation and the project first")
        return {"organization_id": str(org_id), "project_id": str(project_id)}

    async def _authorize(self, current_user: Any, key: Dict[str, str]) -> None:
        """The person must reach this project at all; the role is checked separately."""
        if self.policy_service is None:
            return
        await self.policy_service.authorize(
            current_user,
            Permissions.DOCUMENT_VIEW,
            resource_type="decision_document",
            organization_id=key["organization_id"],
            project_id=key["project_id"],
        )

    async def _role(self, current_user: Any, key: Dict[str, str]) -> Optional[str]:
        from .scope_service import ScopeService

        scope = ScopeService(self.db)
        if scope.is_superadmin(current_user):
            return SUPER_ADMIN
        if scope.is_staff(current_user):
            # A staff allocation is not one of the roles the owner named.
            return None
        names = scope.role_names(current_user)
        if "orgadmin" in names and key["organization_id"] in await scope.client_organization_ids(current_user):
            return ORG_ADMIN
        if "projectadmin" in names:
            return PROJECT_ADMIN
        return None

    async def _require_role(self, current_user: Any, key: Dict[str, str], kind: str, what: str) -> str:
        role = await self._role(current_user, key)
        allowed = CLASSIFIER_ROLES[kind]
        if role not in allowed:
            names = {
                SUPER_ADMIN: "a Super Admin",
                ORG_ADMIN: "an Organisation Admin of this organisation",
                PROJECT_ADMIN: "a Project Admin",
            }
            who = " or ".join(names[item] for item in (SUPER_ADMIN, ORG_ADMIN, PROJECT_ADMIN) if item in allowed)
            raise DecisionForbidden(f"Only {who} can {what} {KIND_LABELS[kind]}")
        return str(role)

    async def _document(self, key: Dict[str, str], document_id: str) -> Dict[str, Any]:
        from bson import ObjectId

        wanted = str(document_id or "").strip()
        candidates: List[Any] = [wanted]
        try:
            candidates.append(ObjectId(wanted))
        except Exception:
            pass
        document = None
        for candidate in candidates:
            document = await self.db.documents.find_one({"_id": candidate})
            if document:
                break
        # One answer for "does not exist" and "belongs elsewhere".
        if (
            not document
            or str(document.get("organization_id") or "") != key["organization_id"]
            or str(document.get("project_id") or "") != key["project_id"]
        ):
            raise DecisionNotFound(f"Document {wanted} is not held for this project")
        return document

    async def _history(self, record: Mapping[str, Any], action: str, current_user: Any,
                       reason: Optional[str], detail: Optional[Dict[str, Any]] = None) -> None:
        entry = {
            "_id": uuid4().hex,
            "decision_id": record["decision_id"],
            "organization_id": record["organization_id"],
            "project_id": record["project_id"],
            "action": action,
            "actor_id": str(getattr(current_user, "id", "") or ""),
            "reason": reason,
            "detail": detail or {},
            "status": record.get("status"),
            "legal_status": record.get("legal_status"),
            "at": _now(),
        }
        await self.db[HISTORY].insert_one(entry)
        from .audit_event_service import AuditEventService

        await AuditEventService(self.db).emit(
            action=f"decision_document.{action}",
            actor_id=getattr(current_user, "id", None),
            resource_type="decision_document",
            resource_id=record["decision_id"],
            organization_id=record["organization_id"],
            project_id=record["project_id"],
            reason=reason,
            after=_plain(dict(record)),
        )

    async def _find(self, key: Dict[str, str], decision_id: str) -> Dict[str, Any]:
        record = await self.db[DECISIONS].find_one({**key, "decision_id": str(decision_id)})
        if not record:
            raise DecisionNotFound("No such decision document in this project")
        return record

    async def _active(self, key: Dict[str, str]) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        async for row in self.db[DECISIONS].find({**key}):
            if row.get("status") != WITHDRAWN:
                rows.append(row)
        return rows

    @staticmethod
    def _view(record: Mapping[str, Any]) -> Dict[str, Any]:
        out = _plain(dict(record))
        out["kind_label"] = KIND_LABELS.get(str(record.get("kind")), str(record.get("kind")))
        out.setdefault("finality", NOT_STATED)
        out.setdefault("binding", NOT_STATED)
        out["reliance_eligible"] = reliance_eligible(record)
        return out

    # ------------------------------------------------------------------ #
    async def _checked(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        kind: str,
        issuing_authority: str,
        case_reference: str,
        parties: Sequence[str],
        decision_date: Any,
        reason: str,
        finality: Any = NOT_STATED,
        binding: Any = NOT_STATED,
    ) -> Dict[str, Any]:
        """Everything about a classification that can be checked without the document."""
        key = self._key(org_id, project_id)
        if kind not in KINDS:
            raise DecisionError("Choose the kind of decision document: " + ", ".join(sorted(KIND_LABELS.values())))
        await self._authorize(current_user, key)
        role = await self._require_role(current_user, key, kind, "classify a document as")
        authority = _text(issuing_authority, "Name the issuing tribunal, court or authority")
        reference = _text(case_reference, "Give the case or determination reference")
        party_list = [str(item).strip() for item in (parties or []) if str(item).strip()]
        if len(party_list) < 2:
            raise DecisionError("Name the parties to the decision (at least two)")
        decided_on = _date(decision_date)
        why = _text(reason, "Say why this document is being classified (at least 10 characters)", 10)
        character = _character(finality, binding)
        active = await self._active(key)
        for other in active:
            if (
                other.get("kind") == kind
                and _norm(other.get("issuing_authority")) == _norm(authority)
                and _norm(other.get("case_reference")) == _norm(reference)
                and other.get("decision_date") == decided_on
            ):
                raise DecisionConflict(
                    "A decision of this kind, authority, reference and date is already recorded in this project"
                )
        return {
            "key": key, "role": role, "authority": authority, "reference": reference,
            "parties": party_list, "decided_on": decided_on, "why": why, "active": active,
            "character": character,
        }

    async def check_declaration(self, current_user: Any, **declaration: Any) -> None:
        """Refuse, before a file is stored, a declaration that could not be recorded.

        Used by the upload: the person's role for this kind, the particulars and
        the duplicate of authority, reference and date are checked first, so a
        refused declaration leaves no file behind. The file itself is checked
        when the classification is recorded.
        """
        await self._checked(current_user, **declaration)

    async def classify(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        document_id: str,
        kind: str,
        issuing_authority: str,
        case_reference: str,
        parties: Sequence[str],
        decision_date: Any,
        reason: str,
        finality: Any = NOT_STATED,
        binding: Any = NOT_STATED,
    ) -> Dict[str, Any]:
        """Record that a held document is a decision of this kind. Establishes nothing else."""
        checked = await self._checked(
            current_user, org_id=org_id, project_id=project_id, kind=kind, issuing_authority=issuing_authority,
            case_reference=case_reference, parties=parties, decision_date=decision_date, reason=reason,
            finality=finality, binding=binding,
        )
        key, role, authority, reference = checked["key"], checked["role"], checked["authority"], checked["reference"]
        party_list, decided_on, why = checked["parties"], checked["decided_on"], checked["why"]
        document = await self._document(key, document_id)
        fingerprint = str(document.get("sha256") or "")

        for other in checked["active"]:
            if str(other.get("document_id")) == str(document.get("_id")):
                raise DecisionConflict(
                    f"This document is already classified as {KIND_LABELS.get(other.get('kind'), other.get('kind'))}"
                )
            if fingerprint and other.get("document_sha256") == fingerprint:
                raise DecisionConflict(
                    "A document with the same content is already classified as a decision in this project"
                )

        now = _now()
        record: Dict[str, Any] = {
            "_id": uuid4().hex,
            "decision_id": uuid4().hex,
            **key,
            "document_id": str(document.get("_id")),
            "document_sha256": fingerprint or None,
            "kind": kind,
            "issuing_authority": authority,
            "case_reference": reference,
            "parties": party_list,
            "decision_date": decided_on,
            "status": CLASSIFIED,
            "legal_status": IN_FORCE,
            **checked["character"],
            "classified_by": str(getattr(current_user, "id", "") or ""),
            "classified_by_role": role,
            "classified_at": now,
            "source_verification": None,
            "subsequent": [],
            "updated_at": now,
        }
        await self.db[DECISIONS].insert_one(record)
        await self._history(record, "classified", current_user, why)
        return self._view(record)

    async def verify_source(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        decision_id: str,
        method: str,
        note: str,
    ) -> Dict[str, Any]:
        """A different person confirms the document is the genuine decision it is classified as."""
        key = self._key(org_id, project_id)
        await self._authorize(current_user, key)
        record = await self._find(key, decision_id)
        role = await self._require_role(current_user, key, str(record["kind"]), "verify the source of")
        if record.get("status") == WITHDRAWN:
            raise DecisionConflict("This classification was withdrawn")
        if record.get("status") == SOURCE_VERIFIED:
            raise DecisionConflict("The source of this decision is already verified")
        actor = str(getattr(current_user, "id", "") or "")
        if not actor or actor == str(record.get("classified_by") or ""):
            raise DecisionForbidden(
                "The source must be verified by a different person from the one who classified the document"
            )
        if method not in _VERIFICATION_METHODS:
            raise DecisionError("Say how the source was verified: " + ", ".join(sorted(_VERIFICATION_METHODS)))
        why = _text(note, "Describe what was checked against the source (at least 10 characters)", 10)
        document = await self._document(key, str(record["document_id"]))
        if record.get("document_sha256") and str(document.get("sha256") or "") != record["document_sha256"]:
            raise DecisionConflict(
                "The stored file has changed since it was classified. Withdraw this classification and classify the current file."
            )
        now = _now()
        update = {
            "status": SOURCE_VERIFIED,
            "source_verification": {
                "verified_by": actor,
                "verified_by_role": role,
                "verified_at": now,
                "method": method,
                "note": why,
            },
            "updated_at": now,
        }
        await self.db[DECISIONS].update_one({"_id": record["_id"]}, {"$set": update})
        record.update(update)
        await self._history(record, "source_verified", current_user, why, {"method": method})
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record)

    async def withdraw(self, current_user: Any, *, org_id: str, project_id: str, decision_id: str,
                       reason: str) -> Dict[str, Any]:
        """Take back a wrong classification. The record and its history are kept."""
        key = self._key(org_id, project_id)
        await self._authorize(current_user, key)
        record = await self._find(key, decision_id)
        await self._require_role(current_user, key, str(record["kind"]), "withdraw the classification of")
        if record.get("status") == WITHDRAWN:
            raise DecisionConflict("This classification is already withdrawn")
        why = _text(reason, "Say why the classification is withdrawn (at least 10 characters)", 10)
        now = _now()
        update = {
            "status": WITHDRAWN,
            "withdrawn_by": str(getattr(current_user, "id", "") or ""),
            "withdrawn_at": now,
            "updated_at": now,
        }
        await self.db[DECISIONS].update_one({"_id": record["_id"]}, {"$set": update})
        record.update(update)
        await self._history(record, "withdrawn", current_user, why)
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record)

    async def record_character(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        decision_id: str,
        finality: Any,
        binding: Any,
        reason: str,
    ) -> Dict[str, Any]:
        """Record whether the decision is interim or final, and whether it is binding.

        This is what the document itself states. What a later decision did to
        it (stay, challenge, setting aside, supersession) is recorded with
        ``record_subsequent`` and never here.
        """
        key = self._key(org_id, project_id)
        await self._authorize(current_user, key)
        record = await self._find(key, decision_id)
        await self._require_role(current_user, key, str(record["kind"]), "record the character of")
        if record.get("status") == WITHDRAWN:
            raise DecisionConflict("This classification was withdrawn")
        character = _character(finality, binding)
        before = {"finality": record.get("finality", NOT_STATED), "binding": record.get("binding", NOT_STATED)}
        if character == before:
            raise DecisionConflict("The decision is already recorded with this character")
        why = _text(reason, "Give the paragraph or wording that shows this (at least 10 characters)", 10)
        update = {**character, "updated_at": _now()}
        await self.db[DECISIONS].update_one({"_id": record["_id"]}, {"$set": update})
        record.update(update)
        await self._history(record, "character_recorded", current_user, why, {"before": before, "after": character})
        await publish_adjudication(self.db, key, [record["decision_id"]])
        return self._view(record)

    async def record_subsequent(
        self,
        current_user: Any,
        *,
        org_id: str,
        project_id: str,
        decision_id: str,
        by_decision_id: str,
        effect: str,
        note: str,
    ) -> Dict[str, Any]:
        """Record that a later, source-verified decision stays, modifies, challenges or upholds this one."""
        key = self._key(org_id, project_id)
        await self._authorize(current_user, key)
        record = await self._find(key, decision_id)
        await self._require_role(current_user, key, str(record["kind"]), "record a later order against")
        if effect not in LEGAL_EFFECTS:
            raise DecisionError("Say what the later decision does: " + ", ".join(sorted(LEGAL_EFFECTS)))
        if str(by_decision_id) == str(decision_id):
            raise DecisionError("A decision cannot affect itself")
        later = await self._find(key, by_decision_id)
        if later.get("status") != SOURCE_VERIFIED:
            raise DecisionConflict("The later decision must have its source verified before it can affect another")
        if record.get("status") == WITHDRAWN:
            raise DecisionConflict("This classification was withdrawn")
        if str(later.get("decision_date")) < str(record.get("decision_date")):
            raise DecisionError("The later decision is dated before the decision it is said to affect")
        why = _text(note, "Describe the effect, with the paragraph of the later decision (at least 10 characters)", 10)
        now = _now()
        entry = {
            "by_decision_id": str(later["decision_id"]),
            "effect": effect,
            "note": why,
            "recorded_by": str(getattr(current_user, "id", "") or ""),
            "recorded_at": now,
        }
        subsequent = list(record.get("subsequent") or []) + [entry]
        update = {"subsequent": subsequent, "legal_status": LEGAL_EFFECTS[effect], "updated_at": now}
        await self.db[DECISIONS].update_one({"_id": record["_id"]}, {"$set": update})
        record.update(update)
        await self._history(record, f"subsequent_{effect}", current_user, why, {"by_decision_id": entry["by_decision_id"]})
        await publish_adjudication(self.db, key, [later["decision_id"], record["decision_id"]])
        return self._view(record)

    # ------------------------------------------------------------------ #
    async def get(self, current_user: Any, *, org_id: str, project_id: str, decision_id: str) -> Dict[str, Any]:
        key = self._key(org_id, project_id)
        await self._authorize(current_user, key)
        record = await self._find(key, decision_id)
        view = self._view(record)
        history: List[Dict[str, Any]] = []
        async for row in self.db[HISTORY].find({**key, "decision_id": record["decision_id"]}):
            history.append(_plain(row))
        view["history"] = sorted(history, key=lambda item: str(item.get("at")))
        return view

    async def list(self, current_user: Any, *, org_id: str, project_id: str,
                   include_withdrawn: bool = False) -> List[Dict[str, Any]]:
        key = self._key(org_id, project_id)
        await self._authorize(current_user, key)
        rows: List[Dict[str, Any]] = []
        async for row in self.db[DECISIONS].find({**key}):
            if include_withdrawn or row.get("status") != WITHDRAWN:
                rows.append(self._view(row))
        return sorted(rows, key=lambda item: str(item.get("decision_date")), reverse=True)


DECLARATION_FIELD = "decision_declaration"


def declaration_from_upload(
    *, kind: Any, authority: Any, reference: Any, parties: Any, decision_date: Any, reason: Any,
    finality: Any = None, binding: Any = None,
) -> Optional[Dict[str, Any]]:
    """The upload form's declaration, or None when the uploader declared nothing.

    Parties may arrive as repeated form fields or as one field with a party per
    line or separated by semicolons.
    """
    chosen = str(kind or "").strip().lower()
    if not chosen:
        if any(str(item or "").strip() for item in (authority, reference, decision_date, reason, finality, binding)):
            raise DecisionError("Choose the kind of decision document, or leave its particulars empty")
        return None
    names: List[str] = []
    for item in parties if isinstance(parties, (list, tuple)) else [parties]:
        names.extend(part.strip() for part in str(item or "").replace("\n", ";").split(";") if part.strip())
    return {
        "kind": chosen,
        "issuing_authority": str(authority or ""),
        "case_reference": str(reference or ""),
        "parties": names,
        "decision_date": str(decision_date or "").strip(),
        "reason": str(reason or ""),
        "finality": str(finality or NOT_STATED),
        "binding": str(binding or NOT_STATED),
    }


async def declare_uploaded_document(
    service: "DecisionDocumentService",
    current_user: Any,
    *,
    org_id: str,
    project_id: str,
    document_id: str,
    declaration: Mapping[str, Any],
) -> Dict[str, Any]:
    """Record the classification declared at upload, and say on the document what happened.

    The declaration was checked before the file was stored. What can still
    refuse it is the file itself (the same content already classified) or a
    change made meanwhile; the upload is then kept as an ordinary document and
    the document says plainly that it was not classified, and why.
    """
    from bson import ObjectId

    try:
        record = await service.classify(
            current_user, org_id=org_id, project_id=project_id, document_id=document_id, **dict(declaration)
        )
        note: Dict[str, Any] = {
            "kind": record["kind"],
            "status": record["status"],
            "decision_id": record["decision_id"],
            "reason": None,
        }
    except (DecisionError, DecisionForbidden, DecisionNotFound) as exc:
        note = {"kind": declaration.get("kind"), "status": "not_classified", "decision_id": None, "reason": str(exc)}
    note["declared_by"] = str(getattr(current_user, "id", "") or "")
    note["declared_at"] = _now()
    candidates: List[Any] = [document_id]
    try:
        candidates.insert(0, ObjectId(str(document_id)))
    except Exception:
        pass
    for candidate in candidates:
        result = await service.db.documents.update_one({"_id": candidate}, {"$set": {DECLARATION_FIELD: note}})
        if getattr(result, "matched_count", 0):
            break
    return _plain(note)
