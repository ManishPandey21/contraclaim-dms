"""Read + editorial operations for the Clause Index UI (Phase 4, req 24-25).

Authorization is PolicyService-only. Mutations are scoped to the clause's own
org/project (loaded from the record). Corrections to a clause (wording,
number, boundaries, split, merge) and review decisions live in
:mod:`correction_service`, which keeps the revision history; the quick
actions here go through it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from ...core.permissions import Permissions


class ClauseNotFoundError(LookupError):
    """Raised when a clause_uid does not resolve to a stored clause."""


class ClauseMergeError(ValueError):
    """Raised when clauses cannot be merged (empty / cross-scope)."""


class ClauseAuthorisationError(ValueError):
    """Raised when a document's clauses cannot be authorised for AI as a whole."""


# Fields surfaced to the Clause Index table (req 25 columns).
_ROW_FIELDS = (
    "clause_uid", "clause_no", "clause_title", "parent_clause_no", "clause_path",
    "level", "document_type", "volume", "page_start", "page_end", "chunk_type",
    "chunk_part", "chunk_total", "confidence", "quality_status", "is_current",
    "is_superseded", "superseded_by_clause_id", "is_authorised_for_ai",
    "embedding_status", "human_review_required", "manually_edited",
    "verified_by", "linked_clause_no", "table_title", "table_type", "table_rows",
    "contract_section", "special_conditions_part", "section_label", "excluded_from_ai",
    "text_reader", "margin_title", "heading_only", "start_needs_review",
    "starts_mid_paragraph", "lines_taken_from_above",
    "record_revision", "content_revision", "correction_pending_review", "correction_required",
    "withheld_from_ai", "verified_at", "disciplines", "origin", "merged_into", "split_from",
    "search_index_state", "last_corrected_by", "last_corrected_at", "classification_set_by_person",
)


class ClauseIndexService:
    COLLECTION = "contract_clauses"

    def __init__(self, db: Any, policy_service: Any = None, index_sync: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service
        #: Search-index synchroniser handed to the correction service (tests inject one).
        self.index_sync = index_sync

    # ------------------------------------------------------------------ #
    async def _authorize(self, current_user, permission, org_id, project_id) -> None:
        if self.policy_service is None:
            return
        await self.policy_service.authorize(
            current_user,
            permission,
            resource_type="contract_clause",
            organization_id=org_id,
            project_id=project_id,
        )

    @staticmethod
    def _row(doc: Dict[str, Any]) -> Dict[str, Any]:
        from .correction_service import _iso, review_state

        row = {field: _iso(doc.get(field)) for field in _ROW_FIELDS}
        row["review_state"] = review_state(doc)
        return row

    async def _load(self, clause_uid: str) -> Dict[str, Any]:
        doc = await self.db[self.COLLECTION].find_one({"clause_uid": clause_uid})
        if not doc:
            raise ClauseNotFoundError(clause_uid)
        return doc

    # ------------------------------------------------------------------ #
    # Read
    # ------------------------------------------------------------------ #
    async def list_clauses(
        self,
        current_user,
        *,
        document_id: str,
        org_id: str,
        project_id: str,
        include_retired: bool = False,
    ) -> List[Dict[str, Any]]:
        """The Clause Index rows of a document.

        Records a page-layout reader retired when it rebuilt a section (the
        old flat-text records of the General Conditions) are left out unless
        ``include_retired`` is asked for: they are history, nobody reviews
        them, and on a large volume they were a third of an answer too big to
        reach the browser in time. Records a person superseded stay listed so
        they can be restored. Wording is not listed; the review panel loads it.
        """
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, org_id, project_id)
        query: Dict[str, Any] = {"document_id": document_id}
        if not include_retired:
            query["retired_by_reader"] = {"$in": [None, ""]}
        projection = {field: 1 for field in _ROW_FIELDS}
        cursor = self.db[self.COLLECTION].find(query, projection)
        rows = [self._row(doc) async for doc in cursor]
        rows.sort(key=lambda r: (r.get("page_start") or 0, str(r.get("clause_no") or ""), r.get("chunk_part") or 0))
        return rows

    # ------------------------------------------------------------------ #
    # Editorial mutations
    # ------------------------------------------------------------------ #
    async def update_clause(
        self,
        current_user,
        clause_uid: str,
        *,
        clause_title: Optional[str] = None,
        mark_verified: bool = False,
        is_superseded: Optional[bool] = None,
        superseded_by_clause_id: Optional[str] = None,
        reason: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """The Clause Index's quick actions: edit title, mark verified, mark superseded.

        Each is carried out by the correction service, so it is recorded in
        the clause's revision history like any other correction or review:
        a title change is a correction (and withdraws verification), "mark
        verified" is a Super Admin verifying and authorising the clause as it
        now reads, and superseding is a Super Admin's review decision.
        """
        from .correction_service import (
            ClauseCorrectionError,
            ClauseCorrectionNotFound,
            ClauseCorrectionService,
        )

        service = ClauseCorrectionService(self.db, self.policy_service, index_sync=self.index_sync)
        try:
            row = await service.load(clause_uid)
            if clause_title is not None and (clause_title.strip() or None) != row.get("clause_title"):
                await service.correct(
                    current_user, clause_uid, changes={"clause_title": clause_title},
                    reason=reason or "Title corrected from the Clause Index",
                    expected_revision=expected_revision,
                )
                expected_revision = None
            if mark_verified:
                await service.review(
                    current_user, clause_uid, decision="verify_and_authorise",
                    reason=reason or "Marked verified from the Clause Index", expected_revision=expected_revision,
                )
                expected_revision = None
            if is_superseded is not None:
                await service.review(
                    current_user, clause_uid, decision="supersede" if is_superseded else "restore",
                    reason=reason or "Changed from the Clause Index", expected_revision=expected_revision,
                    superseded_by_clause_id=superseded_by_clause_id,
                )
        except ClauseCorrectionNotFound as exc:
            raise ClauseNotFoundError(str(exc)) from exc
        except ClauseCorrectionError as exc:
            raise ClauseAuthorisationError(str(exc)) from exc
        return self._row(await self._load(clause_uid))

    async def authorise_document_clauses(
        self,
        current_user,
        *,
        document_id: str,
        org_id: str,
        project_id: str,
        reason: str,
    ) -> Dict[str, Any]:
        """Authorise every current clause of one contract document for AI use.

        Clause indexing authorises a clause by itself only when its quality rule
        passes, and "mark verified" works one clause at a time. A contract
        volume has thousands of clauses, so neither gives a person a way to say
        "this volume may be read by the drafting assistant". This is that
        statement: one recorded decision by a Super Admin, for one document,
        with a reason. It authorises nothing without that person.

        Refused when the document may not publish (held, quarantined, deleted):
        a row of such a document is kept out of drafting whatever its flag says,
        and marking it authorised would only make the record misleading.
        """
        from ..audit_event_service import AuditEventService
        from ..publication_policy import blocked_document_ids
        from ..scope_service import ScopeService

        reason = (reason or "").strip()
        if len(reason) < 10:
            raise ClauseAuthorisationError("State the reason for authorising this document (at least 10 characters)")
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_CREATE, org_id, project_id)
        if not ScopeService(self.db).is_superadmin(current_user):
            raise ClauseAuthorisationError("Only a Super Admin can authorise a whole document for AI use")
        if await blocked_document_ids(self.db, [document_id]):
            raise ClauseAuthorisationError(
                "This document is held, quarantined or deleted; its clauses cannot be authorised for AI use"
            )

        # A file whose division into General and Special Conditions has been
        # read but not confirmed is not authorised as a whole: its clause
        # records do not yet say which conditions they belong to.
        structure = await self.db["contract_document_structures"].find_one({"document_id": document_id})
        if structure and structure.get("status") != "confirmed":
            raise ClauseAuthorisationError(
                "This document's structure (General Conditions, Special Conditions, schedules) is proposed "
                "but not confirmed; confirm it before authorising its clauses for AI use"
            )

        scope = {"document_id": document_id, "org_id": org_id, "project_id": project_id}
        collection = self.db[self.COLLECTION]
        total = await collection.count_documents(scope)
        if not total:
            raise ClauseAuthorisationError("This document has no clause records; run clause indexing first")
        # Cover and contents lines are not provisions; a confirmed structure
        # marks them and they are never authorised. A clause whose start the
        # page-layout reader could not settle is left for a person to verify
        # one by one: authorising the document does not vouch for its wording.
        pending = {
            **scope,
            "is_current": True,
            "is_authorised_for_ai": {"$ne": True},
            "excluded_from_ai": {"$ne": True},
            "start_needs_review": {"$ne": True},
            # A corrected record is reviewed by itself, as it now reads; one a
            # reviewer flagged or withheld is not swept in with the rest.
            "correction_pending_review": {"$ne": True},
            "correction_required": {"$ne": True},
            "withheld_from_ai": {"$ne": True},
        }
        now = datetime.utcnow()
        actor_id = getattr(current_user, "id", None)
        result = await collection.update_many(
            pending,
            {
                "$set": {
                    "quality_status": "validated",
                    "human_review_required": False,
                    "is_authorised_for_ai": True,
                    "verified_by": actor_id,
                    "verified_at": now,
                    "authorisation_basis": "document",
                    "authorisation_reason": reason,
                    "updated_at": now,
                }
            },
        )
        summary = {
            "document_id": document_id,
            "clauses_total": total,
            "clauses_authorised_now": int(getattr(result, "modified_count", 0) or 0),
            "clauses_authorised": await collection.count_documents(
                {**scope, "is_current": True, "is_authorised_for_ai": True}
            ),
            "clauses_not_current": await collection.count_documents({**scope, "is_current": {"$ne": True}}),
            "clauses_excluded": await collection.count_documents({**scope, "excluded_from_ai": True}),
            "clauses_awaiting_start_check": await collection.count_documents(
                {**scope, "is_current": True, "start_needs_review": True}
            ),
            "clauses_awaiting_review_of_correction": await collection.count_documents(
                {**scope, "is_current": True, "correction_pending_review": True}
            ),
            "clauses_needing_correction": await collection.count_documents(
                {**scope, "is_current": True, "correction_required": True}
            ),
            "clauses_withheld": await collection.count_documents(
                {**scope, "is_current": True, "withheld_from_ai": True}
            ),
            "structure_confirmed": bool(structure),
        }
        from .authority_graph import reconcile_after_change

        summary["authority_graph"] = await reconcile_after_change(self.db, [document_id])
        await AuditEventService(self.db).emit(
            action="contract_clause.document_authorised_for_ai",
            actor_id=actor_id,
            resource_type="contract_document",
            resource_id=document_id,
            organization_id=org_id,
            project_id=project_id,
            reason=reason,
            after=summary,
        )
        return summary

    async def regenerate_embedding(self, current_user, clause_uid: str) -> Dict[str, Any]:
        """Queue the clause for re-embedding (req 25)."""
        clause = await self._load(clause_uid)
        await self._authorize(
            current_user, Permissions.AI_CONTRACT_PROCESSING_RUN, clause["org_id"], clause["project_id"]
        )
        updates = {"embedding_status": "pending", "qdrant_point_id": None, "updated_at": datetime.utcnow()}
        await self.db[self.COLLECTION].update_one({"clause_uid": clause_uid}, {"$set": updates})
        return self._row({**clause, **updates})


__all__ = ["ClauseIndexService", "ClauseNotFoundError", "ClauseMergeError", "ClauseAuthorisationError"]
