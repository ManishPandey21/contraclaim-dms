"""Correction, revision history and review of clause records.

A clause record is what a reader made of a page of a contract. Where the
reader got it wrong, a person corrects the record here. The uploaded PDF is
never touched: it stays the source the record is checked against.

What this service keeps true:

* **Nothing is lost.** The first correction of a record stores what the
  reader extracted (``original_extraction``) and never changes it again.
  Every write appends a row to ``contract_clause_revisions`` saying who did
  what, when, why, and the values before and after. Rows merged away are
  retired, not deleted.
* **A material correction withdraws trust.** A change to the wording, the
  number, the title, the pages, the classification or the discipline of a
  clause withdraws its verification and its authorisation for AI use, and
  takes its vector out of the search index, until a person has reviewed the
  corrected version. Verifying and authorising are separate decisions.
* **Two people cannot overwrite each other.** Every write names the revision
  it was made against; a write against an older revision is refused and
  changes nothing.
* **A re-index does not undo a person.** A corrected record is locked against
  the indexing readers (see ``ClauseStorageService.save_clause``).

Authorization is PolicyService-only, against the organisation and project the
clause record itself carries. Correcting needs the clause-create and
contract-update permissions; verifying, authorising for AI, withholding and
superseding need a Super Admin, like the document-level decisions.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence

from ...core.permissions import Permissions
from .document_structure import SectionKind
from .storage_service import ClauseStorageService

logger = logging.getLogger(__name__)

REVISIONS = "contract_clause_revisions"
CLAUSES = "contract_clauses"

#: Fields whose change alters what the drafting assistant would read or cite.
MATERIAL_FIELDS = (
    "text",
    "clause_no",
    "clause_title",
    "page_start",
    "page_end",
    "document_type",
    "contract_section",
    "special_conditions_part",
    "disciplines",
)
#: Fields a person may record without the clause needing a fresh review.
NON_MATERIAL_FIELDS = ("related_clause_nos", "section_label", "source_note")

#: What the reader extracted, kept from the first correction on.
_ORIGINAL_FIELDS = (
    "text",
    "cleaned_text",
    "clause_no",
    "clause_title",
    "page_start",
    "page_end",
    "document_type",
    "contract_section",
    "special_conditions_part",
    "section_label",
    "confidence",
    "extraction_method",
    "text_reader",
    "checksum",
)

REVIEW_DECISIONS = (
    "verify",
    "authorise",
    "verify_and_authorise",
    "require_correction",
    "withhold",
    "release",
    "supersede",
    "restore",
)

#: The states a reviewer sees. One per record, in this order of precedence.
STATE_SUPERSEDED = "superseded_or_deleted"
STATE_AWAITING_VERIFICATION = "corrected_awaiting_verification"
STATE_CORRECTION_REQUIRED = "correction_required"
STATE_WITHHELD = "withheld_from_ai"
STATE_APPROVED = "approved_for_ai"
STATE_VERIFIED = "verified"
STATE_EXTRACTED = "extracted_unverified"
REVIEW_STATES = (
    STATE_EXTRACTED,
    STATE_CORRECTION_REQUIRED,
    STATE_AWAITING_VERIFICATION,
    STATE_VERIFIED,
    STATE_APPROVED,
    STATE_WITHHELD,
    STATE_SUPERSEDED,
)


class ClauseCorrectionError(ValueError):
    """The request cannot be carried out, and says why."""


class ClauseReviewForbidden(PermissionError):
    """The decision belongs to a Super Admin, and the caller is not one."""


class ClauseCorrectionNotFound(LookupError):
    """No clause record answers to that identifier."""


class ClauseRevisionConflict(Exception):
    """The record changed after the caller read it. Nothing was written."""

    def __init__(self, clause_uid: str, current_revision: int) -> None:
        super().__init__(
            "This record was changed by someone else after you opened it. "
            "Reload it and make your change again."
        )
        self.clause_uid = clause_uid
        self.current_revision = current_revision


def review_state(row: Dict[str, Any]) -> str:
    """The one state a reviewer is shown for a clause record."""
    if row.get("is_current") is False or row.get("is_superseded"):
        return STATE_SUPERSEDED
    if row.get("correction_pending_review"):
        return STATE_AWAITING_VERIFICATION
    if row.get("correction_required") or row.get("start_needs_review"):
        return STATE_CORRECTION_REQUIRED
    if row.get("withheld_from_ai") or row.get("excluded_from_ai"):
        return STATE_WITHHELD
    if row.get("is_authorised_for_ai"):
        return STATE_APPROVED
    if row.get("verified_by"):
        return STATE_VERIFIED
    return STATE_EXTRACTED


def normalise_wording(text: Optional[str]) -> str:
    """Wording with runs of white space made one space: for comparing only."""
    return re.sub(r"\s+", " ", text or "").strip()


def _clean_list(values: Optional[Iterable[Any]], *, lower: bool = False) -> List[str]:
    out: List[str] = []
    for value in values or []:
        item = str(value or "").strip()
        if lower:
            item = item.lower()
        if item and item not in out:
            out.append(item)
    return out


def _actor_label(user: Any) -> str:
    name = " ".join(
        part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if part
    ).strip()
    return name or str(getattr(user, "username", None) or getattr(user, "email", None) or "")


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def public(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A stored record as JSON: no ``_id``, dates as text, nested values too."""
    if doc is None:
        return None

    def convert(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, dict):
            return {key: convert(item) for key, item in value.items() if key != "_id"}
        if isinstance(value, (list, tuple)):
            return [convert(item) for item in value]
        return value

    return convert(doc)


class ClauseIndexSync:
    """Keeps the clause search index in step with the clause records.

    The records in Mongo are what drafting and the clause check read; the
    vectors are a second copy for semantic search. A vector of wording that is
    no longer authorised must not stay searchable, so it is removed when the
    authorisation is withdrawn, and written again from the corrected wording
    when a person authorises the record. A failure is reported, never hidden.
    """

    NAMESPACE = "contract_clauses"

    def __init__(self, db: Any = None, embedding_client: Any = None, vector_client: Any = None) -> None:
        self.db = db
        self._embedding_client = embedding_client
        self._vector_client = vector_client
        self._resolved = embedding_client is not None or vector_client is not None

    def _resolve(self) -> None:
        if self._resolved:
            return
        self._resolved = True
        try:
            from ...retrieval.dependencies import get_embedding_client, get_vector_client

            self._embedding_client = get_embedding_client()
            self._vector_client = get_vector_client()
        except Exception as exc:  # pragma: no cover - depends on deployment
            logger.warning("clause search index unavailable: %s", exc)

    async def remove(self, clause_uids: Sequence[str]) -> str:
        """Take these records' vectors out of the index. Returns the outcome."""
        uids = [str(uid) for uid in clause_uids if uid]
        if not uids:
            return "nothing_to_remove"
        self._resolve()
        if self._vector_client is None:
            return "index_unavailable"
        try:
            from ...retrieval.point_ids import clause_point_id

            await self._vector_client.delete(uids, namespace=self.NAMESPACE, point_id_for=clause_point_id)
        except Exception as exc:
            logger.warning("clause vectors not removed for %s: %s", uids, exc)
            return "removal_failed"
        return "removed"

    async def index(self, rows: Sequence[Dict[str, Any]]) -> str:
        """Write these authorised records to the index from their current wording."""
        self._resolve()
        if self._vector_client is None or self._embedding_client is None:
            return "index_unavailable"
        from ...models.contract_clause import ContractClause
        from .embedding_service import ClauseEmbeddingService

        try:
            clauses = [ContractClause(**{k: v for k, v in row.items() if k != "_id"}) for row in rows]
            service = ClauseEmbeddingService(self.db, self._embedding_client, self._vector_client)
            result = await service.index_clauses(clauses)
        except Exception as exc:
            logger.warning("clause vectors not written: %s", exc)
            return "indexing_failed"
        return "indexed" if result.get("embedded") else "not_indexed"


class ClauseCorrectionService:
    def __init__(self, db: Any, policy_service: Any = None, index_sync: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service
        self.index_sync = index_sync if index_sync is not None else ClauseIndexSync(db)

    # ------------------------------------------------------------------ #
    # Guards
    # ------------------------------------------------------------------ #
    async def _authorize(self, current_user: Any, permission: str, org_id: str, project_id: str) -> None:
        if self.policy_service is None:
            return
        await self.policy_service.authorize(
            current_user,
            permission,
            resource_type="contract_clause",
            organization_id=org_id,
            project_id=project_id,
        )

    async def _authorize_correction(self, current_user: Any, org_id: str, project_id: str) -> None:
        for permission in (Permissions.CONTRACT_CLAUSE_CREATE, Permissions.CONTRACT_UPDATE):
            await self._authorize(current_user, permission, org_id, project_id)

    def _is_superadmin(self, current_user: Any) -> bool:
        from ..scope_service import ScopeService

        return ScopeService(self.db).is_superadmin(current_user)

    def _require_superadmin(self, current_user: Any, what: str) -> None:
        if not self._is_superadmin(current_user):
            raise ClauseReviewForbidden(f"Only a Super Admin can {what}")

    @staticmethod
    def _reason(reason: Optional[str]) -> str:
        cleaned = (reason or "").strip()
        if len(cleaned) < 10:
            raise ClauseCorrectionError("State the reason (at least 10 characters)")
        return cleaned[:500]

    async def load(self, clause_uid: str) -> Dict[str, Any]:
        row = await self.db[CLAUSES].find_one({"clause_uid": clause_uid})
        if not row:
            raise ClauseCorrectionNotFound(clause_uid)
        return row

    _indexed: set = set()

    async def ensure_indexes(self) -> None:
        """One history row per record and revision: the index is the last guard."""
        key = (id(getattr(self.db, "client", self.db)), str(getattr(self.db, "name", "")))
        if key in ClauseCorrectionService._indexed:
            return
        collection = self.db[REVISIONS]
        await collection.create_index([("resource_type", 1), ("resource_id", 1), ("revision", 1)], unique=True)
        await collection.create_index([("document_id", 1), ("at", -1)])
        ClauseCorrectionService._indexed.add(key)

    # ------------------------------------------------------------------ #
    # The one write path
    # ------------------------------------------------------------------ #
    async def _run_transaction(self, callback: Callable[[Any], Awaitable[Any]]) -> Any:
        """All rows of one decision are written together, or none is.

        A deployment without a replica set has no transactions; there the
        writes run one after another and the revision guard on each row is
        what refuses a concurrent change.
        """
        await self.ensure_indexes()
        start_session = getattr(getattr(self.db, "client", None), "start_session", None)
        if not callable(start_session):
            return await callback(None)
        try:
            session = await start_session()
        except Exception:
            return await callback(None)
        async with session:
            try:
                return await session.with_transaction(callback)
            except Exception as exc:
                unsupported = getattr(exc, "code", None) == 20 or "Transaction numbers" in str(exc)
                if not unsupported:
                    raise
        return await callback(None)

    @staticmethod
    def _revision_filter(clause_uid: str, current: int) -> Dict[str, Any]:
        if current:
            return {"clause_uid": clause_uid, "record_revision": current}
        return {"clause_uid": clause_uid, "record_revision": {"$in": [None, 0]}}

    @staticmethod
    def _invalidation(now: datetime) -> Dict[str, Any]:
        return {
            "is_authorised_for_ai": False,
            "verified_by": None,
            "verified_at": None,
            "quality_status": "needs_review",
            "human_review_required": True,
            "embedding_status": "pending",
            "qdrant_point_id": None,
            "review_invalidated_at": now,
        }

    async def _write(
        self,
        row: Dict[str, Any],
        *,
        action: str,
        reason: str,
        current_user: Any,
        updates: Dict[str, Any],
        material: bool,
        expected_revision: Optional[int],
        now: datetime,
        session: Any = None,
        related: Optional[Sequence[str]] = None,
        correction: bool = True,
    ) -> Dict[str, Any]:
        """Apply ``updates`` to one existing record and append its history row."""
        uid = str(row["clause_uid"])
        current = int(row.get("record_revision") or 0)
        if expected_revision is not None and int(expected_revision) != current:
            raise ClauseRevisionConflict(uid, current)

        changed = {key: value for key, value in updates.items() if row.get(key) != value}
        actor_id = getattr(current_user, "id", None)
        fields: Dict[str, Any] = dict(changed)
        if correction:
            fields.update(
                manually_edited=True,
                correction_locked=True,
                last_corrected_by=actor_id,
                last_corrected_at=now,
            )
            if "original_extraction" not in row:
                fields["original_extraction"] = {key: row.get(key) for key in _ORIGINAL_FIELDS}
                fields["original_extraction"]["captured_at"] = now
        if material:
            fields.update(self._invalidation(now))
            fields["correction_pending_review"] = True
            fields["content_revision"] = int(row.get("content_revision") or 0) + 1
        fields["record_revision"] = current + 1
        fields["updated_at"] = now

        kwargs = {"session": session} if session is not None else {}
        result = await self.db[CLAUSES].update_one(self._revision_filter(uid, current), {"$set": fields}, **kwargs)
        if not getattr(result, "matched_count", 0):
            latest = await self.db[CLAUSES].find_one({"clause_uid": uid}, **kwargs)
            raise ClauseRevisionConflict(uid, int((latest or {}).get("record_revision") or 0))

        after_row = {**row, **fields}
        history_keys = [key for key in fields if key not in ("updated_at", "original_extraction")]
        await self.db[REVISIONS].insert_one(
            {
                "resource_type": "clause",
                "resource_id": uid,
                "clause_uid": uid,
                "revision": current + 1,
                "content_revision": int(after_row.get("content_revision") or 0),
                "org_id": row.get("org_id"),
                "project_id": row.get("project_id"),
                "contract_id": row.get("contract_id"),
                "document_id": row.get("document_id"),
                "action": action,
                "material": bool(material),
                "reason": reason,
                "actor_id": actor_id,
                "actor_label": _actor_label(current_user),
                "at": now,
                "before": {key: row.get(key) for key in history_keys},
                "after": {key: fields[key] for key in history_keys},
                "related_clause_uids": list(related or []),
                "review_state_after": review_state(after_row),
            },
            **kwargs,
        )
        return after_row

    async def _insert(
        self,
        record: Dict[str, Any],
        *,
        action: str,
        reason: str,
        current_user: Any,
        now: datetime,
        session: Any = None,
        related: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Add a record a person created (a split part, a missing clause)."""
        kwargs = {"session": session} if session is not None else {}
        actor_id = getattr(current_user, "id", None)
        record = {
            **record,
            **self._invalidation(now),
            "record_revision": 1,
            "content_revision": 1,
            "manually_edited": True,
            "correction_locked": True,
            "correction_pending_review": True,
            "last_corrected_by": actor_id,
            "last_corrected_at": now,
            "created_at": now,
            "updated_at": now,
        }
        await self.db[CLAUSES].insert_one(dict(record), **kwargs)
        await self.db[REVISIONS].insert_one(
            {
                "resource_type": "clause",
                "resource_id": record["clause_uid"],
                "clause_uid": record["clause_uid"],
                "revision": 1,
                "content_revision": 1,
                "org_id": record.get("org_id"),
                "project_id": record.get("project_id"),
                "contract_id": record.get("contract_id"),
                "document_id": record.get("document_id"),
                "action": action,
                "material": True,
                "reason": reason,
                "actor_id": actor_id,
                "actor_label": _actor_label(current_user),
                "at": now,
                "before": {},
                "after": {
                    key: record.get(key)
                    for key in ("clause_no", "clause_title", "text", "page_start", "page_end",
                                "contract_section", "special_conditions_part", "origin")
                },
                "related_clause_uids": list(related or []),
                "review_state_after": review_state(record),
            },
            **kwargs,
        )
        return record

    async def _after_commit(self, current_user: Any, rows: Sequence[Dict[str, Any]], *, action: str,
                            reason: str, removed: Sequence[str] = (), indexed: Sequence[Dict[str, Any]] = ()
                            ) -> Dict[str, str]:
        """Search index and audit trail, once the records are written."""
        outcome: Dict[str, str] = {}
        if removed:
            state = await self.index_sync.remove(list(removed))
            outcome["search_index"] = state
            await self.db[CLAUSES].update_many(
                {"clause_uid": {"$in": list(removed)}},
                {"$set": {"search_index_state": state, "search_index_synced_at": datetime.utcnow()}},
            )
        if indexed:
            state = await self.index_sync.index(list(indexed))
            outcome["search_index"] = state
            await self.db[CLAUSES].update_many(
                {"clause_uid": {"$in": [row["clause_uid"] for row in indexed]}},
                {"$set": {
                    "search_index_state": state,
                    "search_index_synced_at": datetime.utcnow(),
                    **({} if state == "indexed" else {"embedding_status": "failed" if state == "indexing_failed" else "pending"}),
                }},
            )
        from ..audit_event_service import AuditEventService
        from .authority_graph import reconcile_after_change

        # The graph of authorised provisions follows the records: whatever was
        # corrected, withdrawn or authorised just now is what it shows next.
        outcome["authority_graph"] = await reconcile_after_change(
            self.db, list(dict.fromkeys(str(row.get("document_id")) for row in rows if row.get("document_id")))
        )

        first = rows[0]
        await AuditEventService(self.db).emit(
            action=f"contract_clause.{action}",
            actor_id=getattr(current_user, "id", None),
            resource_type="contract_clause",
            resource_id=str(first["clause_uid"]),
            organization_id=first.get("org_id"),
            project_id=first.get("project_id"),
            reason=reason,
            after={
                "document_id": first.get("document_id"),
                "clauses": [
                    {"clause_uid": row["clause_uid"], "clause_no": row.get("clause_no"),
                     "revision": row.get("record_revision"), "review_state": review_state(row)}
                    for row in rows
                ],
                **outcome,
            },
        )
        return outcome

    def _view(self, row: Dict[str, Any], outcome: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        out = public(row) or {}
        out["review_state"] = review_state(row)
        if outcome and "search_index" in outcome:
            out["search_index_state"] = outcome["search_index"]
        return out

    # ------------------------------------------------------------------ #
    # Corrections to one record
    # ------------------------------------------------------------------ #
    async def _page_count(self, document_id: str) -> int:
        last = await self.db.contract_ocr_pages.find_one(
            {"document_id": str(document_id)}, sort=[("page_number", -1)]
        )
        return int((last or {}).get("page_number") or 0)

    async def _correction_updates(self, row: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
        """Validate what a person asked to change and work out the stored values."""
        unknown = set(changes) - set(MATERIAL_FIELDS) - set(NON_MATERIAL_FIELDS)
        if unknown:
            raise ClauseCorrectionError(f"cannot correct {sorted(unknown)}")
        updates: Dict[str, Any] = {}
        if "text" in changes:
            text = str(changes["text"] or "").replace("\r\n", "\n").strip()
            if not text:
                raise ClauseCorrectionError(
                    "A clause cannot be left without wording; mark it superseded if it is not a provision"
                )
            updates.update(text=text, cleaned_text=text, checksum=ClauseStorageService.checksum(text),
                           heading_only=False)
        if "clause_no" in changes:
            number = ClauseStorageService.normalize_clause_no(changes["clause_no"])
            if number and len(number) > 60:
                raise ClauseCorrectionError("That clause number is too long")
            updates.update(
                clause_no=number,
                parent_clause_no=ClauseStorageService.parent_clause_no(number),
                clause_path=ClauseStorageService.clause_path(number),
                level=ClauseStorageService.level(number),
                duplicate_group_key=number,
            )
        if "clause_title" in changes:
            updates["clause_title"] = str(changes["clause_title"] or "").strip()[:300] or None
        if "page_start" in changes or "page_end" in changes:
            try:
                start = int(changes.get("page_start", row.get("page_start")) or 0)
                end = int(changes.get("page_end", row.get("page_end")) or start)
            except (TypeError, ValueError):
                raise ClauseCorrectionError("Pages are whole numbers") from None
            pages = await self._page_count(str(row.get("document_id")))
            if start < 1 or end < start or (pages and end > pages):
                raise ClauseCorrectionError(
                    f"Pages {start}-{end} are outside the document" + (f" (it has {pages} pages)" if pages else "")
                )
            updates.update(page_start=start, page_end=end)
        if "document_type" in changes:
            updates["document_type"] = str(changes["document_type"] or "").strip()[:80] or None
        if "contract_section" in changes or "special_conditions_part" in changes:
            kinds = {kind.value for kind in SectionKind}
            section = str(changes.get("contract_section", row.get("contract_section")) or "").strip()
            if section not in kinds:
                raise ClauseCorrectionError(f"unknown document section {section!r}")
            part = str(changes.get("special_conditions_part", row.get("special_conditions_part")) or "").strip()
            if section == SectionKind.GENERAL_CONDITIONS.value:
                part = ""
            if section == SectionKind.SPECIAL_CONDITIONS.value and "special_conditions_part" in changes and not part:
                # A file may have one, undivided Special Conditions: no part is right there.
                part = ""
            from .structure_service import NON_PROVISION_SECTIONS

            updates.update(
                contract_section=section,
                special_conditions_part=part or None,
                excluded_from_ai=section in NON_PROVISION_SECTIONS,
                classification_set_by_person=True,
            )
        if "disciplines" in changes:
            updates["disciplines"] = _clean_list(changes["disciplines"], lower=True)
        if "related_clause_nos" in changes:
            updates["related_clause_nos"] = _clean_list(changes["related_clause_nos"])
        if "section_label" in changes:
            updates["section_label"] = str(changes["section_label"] or "").strip()[:120] or None
        if "source_note" in changes:
            # A misprint in the contract itself stays as printed; it is noted, not corrected.
            updates["source_note"] = str(changes["source_note"] or "").strip()[:1000] or None
        return updates

    @staticmethod
    def _is_material(row: Dict[str, Any], updates: Dict[str, Any]) -> bool:
        for key in MATERIAL_FIELDS:
            if key not in updates or row.get(key) == updates[key]:
                continue
            if key == "text" and normalise_wording(row.get("cleaned_text") or row.get("text")) == normalise_wording(
                updates["text"]
            ):
                continue
            if key == "disciplines" and list(row.get("disciplines") or []) == list(updates[key] or []):
                continue
            return True
        return False

    async def correct(self, current_user: Any, clause_uid: str, *, changes: Dict[str, Any], reason: str,
                      expected_revision: Optional[int]) -> Dict[str, Any]:
        """Correct the wording, number, title, pages or classification of one record."""
        reason = self._reason(reason)
        row = await self.load(clause_uid)
        await self._authorize_correction(current_user, row["org_id"], row["project_id"])
        if row.get("is_current") is False:
            raise ClauseCorrectionError("This record is superseded; restore it before correcting it")
        updates = await self._correction_updates(row, changes)
        effective = {key: value for key, value in updates.items() if row.get(key) != value}
        if "text" in updates and (row.get("cleaned_text") or row.get("text") or "") == updates["text"]:
            for key in ("text", "cleaned_text", "checksum", "heading_only"):
                effective.pop(key, None)
        if not effective:
            raise ClauseCorrectionError("Nothing was changed")
        material = self._is_material(row, effective)
        now = datetime.utcnow()
        after = await self._run_transaction(
            lambda session: self._write(
                row, action="corrected", reason=reason, current_user=current_user, updates=effective,
                material=material, expected_revision=expected_revision, now=now, session=session,
            )
        )
        outcome = await self._after_commit(
            current_user, [after], action="corrected", reason=reason,
            removed=[clause_uid] if material else (),
        )
        return self._view(after, outcome)

    # ------------------------------------------------------------------ #
    # Corrections across records
    # ------------------------------------------------------------------ #
    @staticmethod
    def _same_document(rows: Sequence[Dict[str, Any]]) -> None:
        keys = {(r.get("org_id"), r.get("project_id"), r.get("contract_id"), r.get("document_id")) for r in rows}
        if len(keys) != 1:
            raise ClauseCorrectionError("The clauses must belong to the same document")
        if any(r.get("is_current") is False for r in rows):
            raise ClauseCorrectionError("A superseded record cannot take part; restore it first")

    @staticmethod
    def _text_of(row: Dict[str, Any]) -> str:
        return str(row.get("cleaned_text") or row.get("text") or "")

    @staticmethod
    def _text_fields(text: str) -> Dict[str, Any]:
        return {"text": text, "cleaned_text": text, "checksum": ClauseStorageService.checksum(text),
                "chunk_type": "clause", "chunk_part": 1, "chunk_total": 1, "heading_only": not text.strip()}

    def _new_record(self, source: Dict[str, Any], *, text: str, clause_no: Optional[str],
                    clause_title: Optional[str], origin: str, page_start: Optional[int] = None,
                    page_end: Optional[int] = None) -> Dict[str, Any]:
        number = ClauseStorageService.normalize_clause_no(clause_no)
        keep = ("org_id", "project_id", "contract_id", "document_id", "document_title", "document_type",
                "volume", "revision", "contract_section", "special_conditions_part", "section_label",
                "excluded_from_ai", "source_file_path", "source_pdf_url", "disciplines")
        record: Dict[str, Any] = {key: source.get(key) for key in keep if key in source}
        record.update(
            clause_uid=hashlib.sha1(
                f"{source.get('document_id')}|{origin}|{uuid.uuid4().hex}".encode("utf-8")
            ).hexdigest(),
            clause_no=number,
            clause_title=(clause_title or "").strip()[:300] or None,
            parent_clause_no=ClauseStorageService.parent_clause_no(number),
            clause_path=ClauseStorageService.clause_path(number),
            level=ClauseStorageService.level(number),
            duplicate_group_key=number,
            duplicate_ordinal=1,
            duplicate_status="unique",
            page_start=page_start if page_start is not None else source.get("page_start"),
            page_end=page_end if page_end is not None else source.get("page_end"),
            chunk_index=int(source.get("chunk_index") or 0),
            confidence="high",
            extraction_method="text",
            is_current=True,
            is_superseded=False,
            keywords=[],
            origin=origin,
            **self._text_fields(text),
        )
        return record

    async def split(self, current_user: Any, clause_uid: str, *, split_at: int, reason: str,
                    expected_revision: Optional[int], second_clause_no: Optional[str] = None,
                    second_clause_title: Optional[str] = None,
                    second_page_start: Optional[int] = None) -> List[Dict[str, Any]]:
        """Divide one record that holds two clauses. Both then await review."""
        reason = self._reason(reason)
        row = await self.load(clause_uid)
        await self._authorize_correction(current_user, row["org_id"], row["project_id"])
        self._same_document([row])
        text = self._text_of(row)
        if split_at <= 0 or split_at >= len(text):
            raise ClauseCorrectionError("The split point must fall inside the clause wording")
        first_text, second_text = text[:split_at].strip(), text[split_at:].strip()
        if not first_text or not second_text:
            raise ClauseCorrectionError("Both parts of a split need wording")
        now = datetime.utcnow()

        async def work(session: Any) -> List[Dict[str, Any]]:
            second = self._new_record(
                row, text=second_text, clause_no=second_clause_no or row.get("clause_no"),
                clause_title=second_clause_title, origin="split",
                page_start=second_page_start or row.get("page_end") or row.get("page_start"),
                page_end=row.get("page_end"),
            )
            second["split_from"] = clause_uid
            second["chunk_index"] = int(row.get("chunk_index") or 0) + 1
            updates = self._text_fields(first_text)
            if second_page_start and row.get("page_end") and second_page_start < int(row["page_end"]):
                updates["page_end"] = max(int(row.get("page_start") or 1), int(second_page_start))
            first_after = await self._write(
                row, action="split", reason=reason, current_user=current_user, updates=updates, material=True,
                expected_revision=expected_revision, now=now, session=session, related=[second["clause_uid"]],
            )
            second_after = await self._insert(
                second, action="created_by_split", reason=reason, current_user=current_user, now=now,
                session=session, related=[clause_uid],
            )
            return [first_after, second_after]

        parts = await self._run_transaction(work)
        outcome = await self._after_commit(current_user, parts, action="split", reason=reason, removed=[clause_uid])
        return [self._view(part, outcome) for part in parts]

    async def merge(self, current_user: Any, clause_uids: Sequence[str], *, reason: str,
                    expected_revisions: Optional[Dict[str, int]] = None, separator: str = "paragraph",
                    clause_no: Optional[str] = None, clause_title: Optional[str] = None) -> Dict[str, Any]:
        """Join fragments of one clause, in the order given, into the first.

        The others are retired with a pointer to the first; none is deleted.
        """
        reason = self._reason(reason)
        uids = list(dict.fromkeys(str(uid) for uid in clause_uids))
        if len(uids) < 2:
            raise ClauseCorrectionError("At least two clauses are needed to merge")
        joiner = {"paragraph": "\n\n", "line": "\n", "space": " "}.get(separator)
        if joiner is None:
            raise ClauseCorrectionError("separator is paragraph, line or space")
        rows = [await self.load(uid) for uid in uids]
        first = rows[0]
        await self._authorize_correction(current_user, first["org_id"], first["project_id"])
        self._same_document(rows)
        merged_text = joiner.join(self._text_of(row).strip() for row in rows if self._text_of(row).strip())
        if not merged_text:
            raise ClauseCorrectionError("The clauses have no wording to merge")
        pages = [int(p) for row in rows for p in (row.get("page_start"), row.get("page_end")) if p]
        expected = expected_revisions or {}
        now = datetime.utcnow()

        async def work(session: Any) -> List[Dict[str, Any]]:
            updates = self._text_fields(merged_text)
            if pages:
                updates.update(page_start=min(pages), page_end=max(pages))
            if clause_no is not None:
                updates.update(await self._correction_updates(first, {"clause_no": clause_no}))
            if clause_title is not None:
                updates["clause_title"] = clause_title.strip()[:300] or None
            written = [await self._write(
                first, action="merged", reason=reason, current_user=current_user, updates=updates, material=True,
                expected_revision=expected.get(uids[0]), now=now, session=session, related=uids[1:],
            )]
            for row in rows[1:]:
                written.append(await self._write(
                    row, action="merged_into_another", reason=reason, current_user=current_user,
                    updates={"is_current": False, "is_superseded": True, "merged_into": uids[0],
                             "superseded_by_clause_id": uids[0], "retired_at": now,
                             "retired_reason": "merged", **self._invalidation(now),
                             "correction_pending_review": False},
                    material=False, expected_revision=expected.get(str(row["clause_uid"])), now=now,
                    session=session, related=[uids[0]],
                ))
            return written

        written = await self._run_transaction(work)
        outcome = await self._after_commit(current_user, written, action="merged", reason=reason, removed=uids)
        return self._view(written[0], outcome)

    async def move_boundary(self, current_user: Any, *, source_uid: str, target_uid: str, take: str,
                            split_at: int, reason: str,
                            expected_revisions: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
        """Move wording across the boundary between two neighbouring clauses.

        ``take="end"``: the wording of the source from ``split_at`` on becomes
        the start of the target (the next clause began too late).
        ``take="start"``: the wording of the source up to ``split_at`` becomes
        the end of the target (the source began too early). No word is added
        or lost: the two wordings together read the same before and after.
        """
        reason = self._reason(reason)
        if take not in ("end", "start"):
            raise ClauseCorrectionError("take is 'end' or 'start'")
        if source_uid == target_uid:
            raise ClauseCorrectionError("Two different clauses are needed")
        source, target = await self.load(source_uid), await self.load(target_uid)
        await self._authorize_correction(current_user, source["org_id"], source["project_id"])
        self._same_document([source, target])
        text = self._text_of(source)
        if split_at <= 0 or split_at >= len(text):
            raise ClauseCorrectionError("The boundary must fall inside the wording of the clause that gives it up")
        head, tail = text[:split_at].strip(), text[split_at:].strip()
        if not head or not tail:
            raise ClauseCorrectionError("A clause cannot give up all of its wording; merge the two instead")
        target_text = self._text_of(target).strip()
        if take == "end":
            new_source, new_target = head, (tail + ("\n" if target_text else "") + target_text)
        else:
            new_source, new_target = tail, (target_text + ("\n" if target_text else "") + head)
        expected = expected_revisions or {}
        now = datetime.utcnow()

        async def work(session: Any) -> List[Dict[str, Any]]:
            a = await self._write(
                source, action="boundary_adjusted", reason=reason, current_user=current_user,
                updates=self._text_fields(new_source), material=True,
                expected_revision=expected.get(source_uid), now=now, session=session, related=[target_uid],
            )
            b = await self._write(
                target, action="boundary_adjusted", reason=reason, current_user=current_user,
                updates=self._text_fields(new_target), material=True,
                expected_revision=expected.get(target_uid), now=now, session=session, related=[source_uid],
            )
            return [a, b]

        written = await self._run_transaction(work)
        outcome = await self._after_commit(
            current_user, written, action="boundary_adjusted", reason=reason, removed=[source_uid, target_uid]
        )
        return [self._view(row, outcome) for row in written]

    async def add(self, current_user: Any, *, document_id: str, org_id: str, project_id: str, contract_id: str,
                  clause_no: Optional[str], clause_title: Optional[str], text: str, page_start: int,
                  page_end: Optional[int], reason: str, contract_section: Optional[str] = None,
                  special_conditions_part: Optional[str] = None, document_type: Optional[str] = None,
                  disciplines: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Record a clause the readers missed, from the page a person read it on."""
        reason = self._reason(reason)
        await self._authorize_correction(current_user, org_id, project_id)
        ClauseStorageService.validate_scope(org_id, project_id, contract_id, document_id)
        wording = str(text or "").replace("\r\n", "\n").strip()
        if not wording:
            raise ClauseCorrectionError("A clause needs its wording, as printed")
        base = {"org_id": org_id, "project_id": project_id, "contract_id": contract_id,
                "document_id": document_id, "page_start": page_start, "page_end": page_end or page_start}
        checked = await self._correction_updates(
            base, {"page_start": page_start, "page_end": page_end or page_start,
                   **({"document_type": document_type} if document_type else {})}
        )
        # Section: the person's statement, else the confirmed structure's section for that page.
        section_fields: Dict[str, Any] = {}
        if contract_section:
            section_fields = await self._correction_updates(
                base, {"contract_section": contract_section, "special_conditions_part": special_conditions_part}
            )
        else:
            from .structure_service import clause_section_fields, section_for_page

            structure = await self.db["contract_document_structures"].find_one(
                {"document_id": document_id, "status": "confirmed"}
            )
            if structure:
                section_fields = clause_section_fields(
                    section_for_page(structure.get("sections") or [], checked["page_start"])
                )
        sibling = await self.db[CLAUSES].find_one({"document_id": document_id})
        source = {**(sibling or {}), **base, **checked, **section_fields}
        for key in ("contract_section", "special_conditions_part", "section_label", "excluded_from_ai"):
            source[key] = section_fields.get(key)
        source["disciplines"] = _clean_list(disciplines, lower=True)
        record = self._new_record(source, text=wording, clause_no=clause_no, clause_title=clause_title,
                                  origin="added_by_person", page_start=checked["page_start"],
                                  page_end=checked["page_end"])
        if not record.get("clause_no") and not record.get("clause_title"):
            raise ClauseCorrectionError("Give the clause its number or its title")
        now = datetime.utcnow()
        after = await self._run_transaction(
            lambda session: self._insert(record, action="added", reason=reason, current_user=current_user,
                                         now=now, session=session)
        )
        await self._after_commit(current_user, [after], action="added", reason=reason)
        return self._view(after)

    # ------------------------------------------------------------------ #
    # Review decisions
    # ------------------------------------------------------------------ #
    async def review(self, current_user: Any, clause_uid: str, *, decision: str, reason: str,
                     expected_revision: Optional[int],
                     superseded_by_clause_id: Optional[str] = None) -> Dict[str, Any]:
        """A Super Admin's decision about one record. Verifying is not authorising."""
        if decision not in REVIEW_DECISIONS:
            raise ClauseCorrectionError(f"unknown decision {decision!r}")
        reason = self._reason(reason)
        row = await self.load(clause_uid)
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_CREATE, row["org_id"], row["project_id"])
        self._require_superadmin(current_user, "verify, authorise, withhold or supersede a clause")
        actor_id = getattr(current_user, "id", None)
        now = datetime.utcnow()
        updates: Dict[str, Any] = {}
        removed: List[str] = []
        index_after = False

        def verify() -> None:
            if row.get("is_current") is False:
                raise ClauseCorrectionError("A superseded record cannot be verified")
            if row.get("excluded_from_ai"):
                raise ClauseCorrectionError(
                    "This line is on a cover or contents page of the document; it is not a provision "
                    "and cannot be verified or authorised for AI use"
                )
            updates.update(
                verified_by=actor_id, verified_at=now, verified_label=_actor_label(current_user),
                verified_content_revision=int(row.get("content_revision") or 0),
                quality_status="validated", human_review_required=False,
                correction_pending_review=False, correction_required=False,
            )
            if row.get("start_needs_review"):
                updates.update(start_needs_review=False, start_reviewed_by=actor_id, start_reviewed_at=now)

        async def authorise(verified_now: bool) -> None:
            from ..publication_policy import blocked_document_ids

            if row.get("withheld_from_ai"):
                raise ClauseCorrectionError("This clause is withheld from AI use; release it first")
            if not verified_now:
                if row.get("correction_pending_review") or row.get("correction_required") or not row.get("verified_by"):
                    raise ClauseCorrectionError("Verify the clause as it now reads before authorising it for AI use")
                if row.get("is_current") is False or row.get("excluded_from_ai"):
                    raise ClauseCorrectionError("This record is not a current provision")
            if await blocked_document_ids(self.db, [str(row.get("document_id"))]):
                raise ClauseCorrectionError(
                    "This document is held, quarantined or deleted; its clauses cannot be authorised for AI use"
                )
            updates.update(is_authorised_for_ai=True, authorised_by=actor_id, authorised_at=now,
                           authorisation_basis="clause", authorisation_reason=reason)

        if decision == "verify":
            verify()
        elif decision == "authorise":
            await authorise(False)
            index_after = True
        elif decision == "verify_and_authorise":
            verify()
            await authorise(True)
            index_after = True
        elif decision == "require_correction":
            updates.update(correction_required=True, correction_required_note=reason,
                           **self._invalidation(now))
            removed.append(clause_uid)
        elif decision == "withhold":
            updates.update(withheld_from_ai=True, withheld_reason=reason, withheld_by=actor_id, withheld_at=now,
                           is_authorised_for_ai=False, embedding_status="pending", qdrant_point_id=None)
            removed.append(clause_uid)
        elif decision == "release":
            if not row.get("withheld_from_ai"):
                raise ClauseCorrectionError("This clause is not withheld")
            updates.update(withheld_from_ai=False, withheld_reason=None)
        elif decision == "supersede":
            updates.update(is_superseded=True, is_current=False, is_authorised_for_ai=False,
                           embedding_status="pending", qdrant_point_id=None, retired_at=now,
                           retired_reason="superseded")
            if superseded_by_clause_id:
                updates["superseded_by_clause_id"] = superseded_by_clause_id
            removed.append(clause_uid)
        elif decision == "restore":
            if row.get("merged_into"):
                raise ClauseCorrectionError("This record was merged into another; it cannot be restored by itself")
            updates.update(is_superseded=False, is_current=True, superseded_by_clause_id=None)

        after = await self._run_transaction(
            lambda session: self._write(
                row, action=f"review:{decision}", reason=reason, current_user=current_user, updates=updates,
                material=False, expected_revision=expected_revision, now=now, correction=False, session=session,
            )
        )
        outcome = await self._after_commit(
            current_user, [after], action=f"review_{decision}", reason=reason, removed=removed,
            indexed=[after] if index_after else (),
        )
        return self._view(after, outcome)

    # ------------------------------------------------------------------ #
    # Read side
    # ------------------------------------------------------------------ #
    async def history(self, current_user: Any, clause_uid: str) -> List[Dict[str, Any]]:
        row = await self.load(clause_uid)
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, row["org_id"], row["project_id"])
        return await self._history("clause", clause_uid)

    async def _history(self, resource_type: str, resource_id: str) -> List[Dict[str, Any]]:
        cursor = self.db[REVISIONS].find({"resource_type": resource_type, "resource_id": resource_id})
        rows = [public(item) async for item in cursor]
        rows.sort(key=lambda item: int((item or {}).get("revision") or 0), reverse=True)
        return [item for item in rows if item]

    async def read_pages(self, current_user: Any, *, document_id: str, org_id: str, project_id: str,
                         start: int, end: int) -> List[Dict[str, Any]]:
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, org_id, project_id)
        return await self.page_text(document_id, start, end)

    async def page_text(self, document_id: str, start: int, end: int) -> List[Dict[str, Any]]:
        start, end = max(1, int(start)), max(int(start), int(end))
        end = min(end, start + 9)
        cursor = self.db.contract_ocr_pages.find(
            {"document_id": str(document_id), "page_number": {"$gte": start, "$lte": end}}
        )
        pages: List[Dict[str, Any]] = [
            {"page_number": int(page.get("page_number") or 0),
             "text": str(page.get("cleaned_text") or page.get("raw_text") or page.get("text") or "")}
            async for page in cursor
        ]
        pages.sort(key=lambda page: page["page_number"])
        return pages

    async def summary(self, current_user: Any, *, document_id: str, org_id: str, project_id: str) -> Dict[str, Any]:
        """How many records of a document stand in each review state."""
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, org_id, project_id)
        counts = {state: 0 for state in REVIEW_STATES}
        by_section: Dict[str, Dict[str, int]] = {}
        total = 0
        async for row in self.db[CLAUSES].find({"document_id": document_id, "org_id": org_id,
                                                "project_id": project_id}):
            state = review_state(row)
            counts[state] += 1
            total += 1
            section = str(row.get("contract_section") or "not_classified")
            if row.get("special_conditions_part"):
                section = f"{section}:{row['special_conditions_part']}"
            by_section.setdefault(section, {key: 0 for key in REVIEW_STATES})[state] += 1
        return {"document_id": document_id, "total": total, "by_state": counts, "by_section": by_section}

    async def detail(self, current_user: Any, clause_uid: str) -> Dict[str, Any]:
        """Everything the review screen sets beside the PDF for one clause."""
        from .precedence import applicable_parts, effective_provisions
        from .structure_service import (
            discipline_rules_from_record,
            load_modifications,
            load_project_profile,
            modification_from_record,
        )

        row = await self.load(clause_uid)
        org_id, project_id = str(row["org_id"]), str(row["project_id"])
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, org_id, project_id)
        document_id = str(row.get("document_id"))
        start = int(row.get("page_start") or 1)
        end = int(row.get("page_end") or start)

        # Neighbours in reading order, for boundary changes and merges.
        siblings = [
            item async for item in self.db[CLAUSES].find(
                {"document_id": document_id, "is_current": {"$ne": False}},
                {"clause_uid": 1, "clause_no": 1, "clause_title": 1, "page_start": 1, "page_end": 1,
                 "chunk_index": 1, "chunk_part": 1, "record_revision": 1, "cleaned_text": 1, "text": 1,
                 "contract_section": 1, "special_conditions_part": 1},
            )
        ]
        siblings.sort(key=lambda r: (int(r.get("page_start") or 0), int(r.get("chunk_index") or 0),
                                     int(r.get("chunk_part") or 0), str(r.get("clause_no") or "")))
        position = next((i for i, item in enumerate(siblings) if item.get("clause_uid") == clause_uid), None)

        def brief(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            if item is None:
                return None
            return {"clause_uid": item.get("clause_uid"), "clause_no": item.get("clause_no"),
                    "clause_title": item.get("clause_title"), "page_start": item.get("page_start"),
                    "page_end": item.get("page_end"), "record_revision": int(item.get("record_revision") or 0),
                    "text": self._text_of(item)}

        previous = siblings[position - 1] if position is not None and position > 0 else None
        following = siblings[position + 1] if position is not None and position + 1 < len(siblings) else None

        # Amendments: what each part of the Special Conditions does to this number.
        profile_record, profile_problem = await load_project_profile(self.db, org_id, project_id)
        rules = discipline_rules_from_record(profile_record or {})
        number = str(row.get("clause_no") or "")
        amendments: List[Dict[str, Any]] = []
        effective: List[Dict[str, Any]] = []
        if number:
            found = (await load_modifications(self.db, org_id, project_id, [number])).get(number, [])
            amendments = [public(item) or {} for item in found]
            if row.get("contract_section") in (SectionKind.GENERAL_CONDITIONS.value, None, "unclassified"):
                parts, unknown = applicable_parts(rules, row.get("disciplines") or [])
                all_parts = list(parts) or sorted({str(item.get("special_conditions_part") or "")
                                                   for item in found if item.get("special_conditions_part")})
                mods = [modification_from_record(item, number) for item in found]
                for provision in effective_provisions(number, mods, all_parts):
                    items = [m for m in found if str(m.get("special_conditions_part") or "") == str(provision.part or "")]
                    effective.append({
                        "special_conditions_part": provision.part,
                        "disciplines": [r.discipline for r in rules if r.special_conditions_part == provision.part],
                        "status": provision.status.value,
                        "general_conditions_wording_applies": provision.base_text_applies,
                        "review_reasons": list(provision.review_reasons),
                        "items": [str(m.get("item_no")) for m in items],
                        # Recorded by a reviewer for this part only; never built by joining parts.
                        "effective_wording": next(
                            (m.get("effective_text") for m in items if m.get("effective_text")), None
                        ),
                    })
                if unknown:
                    effective.append({"special_conditions_part": None, "status": "needs_review",
                                      "review_reasons": [f"no rule says which part discipline {d!r} reads"
                                                         for d in unknown], "items": []})

        section_class = str(row.get("contract_section") or "")
        applies = None
        for index, entry in enumerate((profile_record or {}).get("entries") or []):
            if section_class and section_class in (entry.get("document_classes") or []):
                applies = {"rank": index + 1, "label": entry.get("label"), "name": entry.get("name")}
        document = await self.db.documents.find_one({"_id": _object_id(document_id)}) or \
            await self.db.documents.find_one({"_id": document_id}) or {}
        can_correct = True
        if self.policy_service is not None:
            try:
                await self._authorize_correction(current_user, org_id, project_id)
            except Exception:
                can_correct = False
        return {
            "clause": self._view(row),
            "review_state": review_state(row),
            "original_extraction": public(row.get("original_extraction")),
            "document": {
                "document_id": document_id,
                "title": document.get("subject") or document.get("title") or document.get("filename"),
                "filename": document.get("filename") or document.get("source_filename"),
                "page_count": await self._page_count(document_id),
            },
            "source_pages": await self.page_text(document_id, start, end),
            "previous_clause": brief(previous),
            "next_clause": brief(following),
            "amendments": amendments,
            "effective_by_part": effective,
            "precedence": {
                "profile": public(profile_record),
                "problem": profile_problem,
                "this_clause_stands_at": applies,
            },
            "discipline_rules": [
                {"discipline": r.discipline, "special_conditions_part": r.special_conditions_part,
                 "description": r.description} for r in rules
            ],
            "history": await self._history("clause", clause_uid),
            "permissions": {"can_correct": can_correct, "can_review": self._is_superadmin(current_user)},
        }


def _object_id(value: str) -> Any:
    from bson import ObjectId

    try:
        return ObjectId(value)
    except Exception:
        return value


__all__ = [
    "CLAUSES",
    "REVISIONS",
    "REVIEW_DECISIONS",
    "REVIEW_STATES",
    "ClauseCorrectionError",
    "ClauseCorrectionNotFound",
    "ClauseCorrectionService",
    "ClauseIndexSync",
    "ClauseReviewForbidden",
    "ClauseRevisionConflict",
    "normalise_wording",
    "public",
    "review_state",
]
