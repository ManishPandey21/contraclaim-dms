import asyncio
import logging
import contextlib
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from pathlib import Path
import tempfile

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError
from bson.objectid import ObjectId
from bson.errors import InvalidId

from ..core.database import get_database
from ..core.config import settings
from ..models.document import (
    Document,
    DocumentReference,
    DocumentUpdate,
    Enclosure,
    EnclosureResponse,
    ReferenceCreate,
)
from ..models.document_metadata import extracted_metadata_updates
from ..models.processing_state import ProcessingState, build_attempt_outcome
from .pipeline_routing import (
    claim_filter_for,
    pipeline_version_of,
    resolve_pipeline_version,
)
from ..utils.file_validation import sniff_mime_from_bytes
from ..utils.date_parser import format_date_ddmmyyyy, parse_date_safely
from .common import fetch_paginated, validate_pagination
from .document_processor import create_document_processor
from ..utils.exceptions import DocumentProcessingError as DocumentProcessorError
from ..graph.graph_ingestion_service import GraphIngestionService
from ..utils.notification_service import NotificationService
from ..models.notification import NotificationContext, NotificationType
from ..utils.pipeline_logging import configure_pipeline_logger
from .reference_sync_service import ReferenceSyncService, ReferenceSyncError
from .metadata_integrity import (
    assess_metadata_quality,
    keep_stored_values_on_degraded_source,
    merge_degraded_snapshot,
    merge_human_edited_fields,
    metadata_for_publication,
    protect_human_edited_fields,
)
from .duplicate_detection_service import (
    CLASSIFICATION_DUPLICATE,
    DuplicateDetectionService,
)
from .child_document_service import is_child_document, without_letter_identity
from .falkor_graph_service import normalize_letter_code
from .evidence_graph_service import EvidenceGraphService
from .reference_parser import parse_legacy_reference_text
from .source_text import full_text_updates

logger = logging.getLogger(__name__)
configure_pipeline_logger(logger)

#: ``vector_sync_status.sync_status`` values that mean a run's indexing did not
#: finish. ``disabled`` (switched off by configuration) and ``empty`` (nothing
#: to index) are outcomes, not failures. ``deferred`` counts unless the
#: document is a confirmed duplicate; ``unknown`` is an unreadable row.
_UNFINISHED_VECTOR_SYNC = frozenset({"error", "mismatch", "pending", "deferred", "unknown"})

#: Columns the Document Library may sort on, by stored field. The sort runs in
#: the query, before skip/limit, so it orders the whole filtered set rather than
#: one page. A name outside this table is refused at the route (422).
DOCUMENT_LIST_SORT_FIELDS: Dict[str, str] = {
    "date": "date",
    "createdAt": "createdAt",
    "status": "status",
    "tags": "tags",
    "letterNo": "letterNo",
    "subject": "subject",
}

_DEFAULT_DOCUMENT_LIST_SORT: List[Tuple[str, int]] = [("createdAt", -1), ("date", -1), ("_id", -1)]


def document_list_sort(sort_by: Optional[str], sort_order: Optional[str]) -> List[Tuple[str, int]]:
    """The listing's sort; ``_id`` breaks ties so pages never overlap or skip rows."""
    field = DOCUMENT_LIST_SORT_FIELDS.get(sort_by or "")
    if field is None:
        return list(_DEFAULT_DOCUMENT_LIST_SORT)
    direction = 1 if sort_order == "asc" else -1
    return [(field, direction), ("_id", direction)]


def _human_review_message(unresolved: List[int], quality: List[int]) -> str:
    """Name every page a person must look at, and why."""

    def _listed(pages: List[int]) -> str:
        return ", ".join(str(page) for page in pages)

    if not unresolved and not quality:
        # A checkpoint from before review pages were recorded. Say so rather
        # than report a count of zero for a review that did happen.
        return "Extraction needs human review; the affected pages were not recorded"
    total = len(set(unresolved) | set(quality))
    reasons = []
    if unresolved:
        reasons.append(f"could not be extracted automatically: page(s) {_listed(unresolved)}")
    if quality:
        reasons.append(f"failed the extraction quality check: page(s) {_listed(quality)}")
    return f"{total} page(s) need review ({'; '.join(reasons)})"


def _page_extraction_record(result: Any) -> Optional[Dict[str, Dict[str, Any]]]:
    """How each page of `result` was read, keyed by page number.

    `None` when the extractor kept no per-page record - the legacy path decides
    once per document, and inventing page methods for it would claim evidence
    that does not exist.
    """
    extraction = getattr(result, "extraction_result", None)
    pages = getattr(extraction, "pages", None)
    if not pages:
        return None
    record: Dict[str, Dict[str, Any]] = {}
    for page in pages:
        source = getattr(page, "source", None)
        status = getattr(page, "status", None)
        record[str(getattr(page, "number", len(record) + 1))] = {
            "source": getattr(source, "value", source),
            "status": getattr(status, "value", status),
        }
    return record


class DocumentServiceError(Exception):
    """Custom exception for document service errors"""
    pass

class DocumentNotFoundError(DocumentServiceError):
    """Exception raised when document is not found"""
    pass

class InvalidDocumentIdError(DocumentServiceError):
    """Exception raised when document ID is invalid"""
    pass

class DocumentProcessingError(Exception):
    """Custom exception for document processing errors"""
    pass


class DocumentConflictError(DocumentServiceError):
    """Raised when a stale client attempts to overwrite a newer document."""

    def __init__(self, message: str, *, current_revision: Optional[int] = None) -> None:
        super().__init__(message)
        self.current_revision = current_revision


class DocumentDependencyError(DocumentServiceError):
    """Raised when deletion would orphan active entity-document relationships."""

    def __init__(self, active_relationship_count: int) -> None:
        super().__init__(
            f"Document has {active_relationship_count} active entity relationship(s)"
        )
        self.active_relationship_count = active_relationship_count


class DocumentDeletionResult:
    """Outcome of a document deletion plus its cascading cleanup.

    Truthiness mirrors the previous bool return (True when the document was
    deleted), so existing ``if not deleted`` call sites keep working. The
    ``cascade`` summary records what was cleaned up and any step failures.
    """

    def __init__(self, deleted: bool, cascade: Optional[Dict[str, Any]] = None) -> None:
        self.deleted = deleted
        self.cascade: Dict[str, Any] = cascade or {}

    def __bool__(self) -> bool:
        return self.deleted

# ``GET /documents?view=index``: a list for screens that show only a file's name,
# type, date and size (the Folders page). These fields hold the letter's text and
# its extraction detail; a full record carries megabytes of them across a project.
INDEX_VIEW_OMITTED_FIELDS: tuple[str, ...] = (
    "ocrText",
    "full_text",
    "summary",
    "metadata",
    "processing_metadata",
    "processing_error",
    "metadata_quality",
    "key_reply_points",
    "contractual_clauses",
    "parent_provenance",
    "duplicate_review",
)


class DocumentService:
    """Async service for document CRUD operations with proper error handling"""

    def __init__(self, db: Optional[Database] = None, notification_service: Optional[NotificationService] = None):
        # Allow None for routers that do not pass DB; resolve lazily
        self.db = db
        self.notification_service = notification_service
        self.graph_ingestion = GraphIngestionService()
        self.evidence_graph = EvidenceGraphService(db)
        self.reference_sync_service = ReferenceSyncService(db)
        self.duplicate_detection = DuplicateDetectionService(db)

    async def _get_db(self) -> Database:
        if self.db is not None:
            return self.db
        # Lazy import to avoid circulars
        from ..core.database import get_database
        return await get_database()

    async def _current_publication_payload(
        self,
        document_id: str,
        extracted_payload: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Merge extracted fields with the current canonical authority axes."""
        from .publication_policy import (
            _TEXT_FIELDS,
            _TEXT_PROVENANCE_FIELDS,
            is_consumable,
            resolve_canonical_document,
        )

        db = await self._get_db()
        current = await resolve_canonical_document(db, document_id)
        if not is_consumable(current):
            logger.info(
                "[document_pipeline] Withholding derived publication for %s: "
                "current canonical source is not consumable",
                document_id,
            )
            return None

        # The extraction payload contains fields not persisted until later in
        # this method.  Keep those fields, but authority must come exclusively
        # from the full current Mongo row rather than the earlier Pydantic dump.
        payload = dict(current)
        payload.update(extracted_payload)
        # The body and its provenance come from the row as written, too: the
        # extracted payload starts from a Document dumped BEFORE processing,
        # whose stale `ocrText`/markers would otherwise hide the source text
        # this run stored and hand Item 25 to evidence derivation.
        for field in (*_TEXT_FIELDS, *_TEXT_PROVENANCE_FIELDS):
            if field in current:
                payload[field] = current[field]
        for field in ("processing_status", "duplicate_status", "lifecycle_state"):
            if field in current:
                payload[field] = current[field]
            else:
                payload.pop(field, None)
        return payload

    async def _generate_grounded_summary(self, db: Any, document_id: str) -> None:
        """Release 1.2: summarise the evidence this run published.

        Derivative and last: the service holds it for a document that may not
        be consumed, and records - never raises - its own failure, so a summary
        can never fail or delay the extraction it describes.
        """
        try:
            from .grounded_summary.service import GroundedSummaryService

            await GroundedSummaryService(db).generate(str(document_id), trigger="pipeline")
        except Exception:
            logger.warning(
                "[document_pipeline] Grounded summary skipped for %s", document_id, exc_info=True
            )

    @staticmethod
    async def _identify_contractual_parties(db: Any, document_id: Any) -> None:
        """Never raises: who wrote a letter is reviewable later, a failed upload is not."""
        try:
            from .contractual_parties.service import ContractualPartyService

            await ContractualPartyService(db).identify_document(document_id)
        except Exception:
            logger.warning("[document_pipeline] Party identification skipped for %s", document_id, exc_info=True)

    async def _publish_graph_and_evidence_from_current(
        self,
        *,
        document_id: str,
        extracted_payload: Dict[str, Any],
        metadata: Any,
        metadata_source: Optional[str],
        upload_type: Optional[str],
    ) -> bool:
        """Publish only while each independent store has current authority."""
        graph_payload = await self._current_publication_payload(
            document_id, extracted_payload
        )
        if graph_payload is None:
            return False

        try:
            await self.graph_ingestion.ingest_document(
                document_id=document_id,
                document_data=graph_payload,
                metadata=metadata,
                metadata_source=metadata_source,
                upload_type=upload_type,
            )
        except Exception:
            logger.debug("Graph ingestion failed for %s", document_id, exc_info=True)

        # Falkor and Mongo evidence are sequential, independent stores.  A
        # decision made before the first write cannot authorize the second.
        evidence_payload = await self._current_publication_payload(
            document_id, extracted_payload
        )
        if evidence_payload is None:
            return False

        try:
            await self.evidence_graph.ingest_document_metadata(
                document_id=document_id,
                document_data=evidence_payload,
                metadata=metadata,
                metadata_source=metadata_source,
                upload_type=upload_type,
            )
        except Exception:
            logger.debug(
                "Evidence graph extraction failed for %s", document_id, exc_info=True
            )

        # A letter that reads like an Engineer's determination is put to an
        # administrator as a proposal. It classifies nothing by itself.
        proposal_payload = await self._current_publication_payload(
            document_id, extracted_payload
        )
        try:
            if proposal_payload is not None:
                from .decision_proposals import propose_from_processing

                await propose_from_processing(
                    await self._get_db(),
                    document_id=document_id,
                    document_data=proposal_payload,
                    metadata=metadata,
                )
        except Exception:
            logger.warning(
                "[document_pipeline] Determination proposal skipped for %s", document_id, exc_info=True
            )

        # Master Contractual Event Register: queue a run for this revision.
        # Does nothing unless the register is switched on for the project, and
        # only queues; the work is done by the register worker.
        if proposal_payload is not None:
            from .event_register.triggers import queue_run_for_document

            await queue_run_for_document(await self._get_db(), str(document_id), trigger="upload")
        return True

    async def _sync_current_document_to_falkor(
        self,
        document_id: str,
        *,
        metadata: Any = None,
        upload_type: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> None:
        """Refresh the derived FalkorDB graph from the latest Mongo document."""
        try:
            current = await self.get_document(document_id)
            if not current:
                if raise_on_error:
                    raise DocumentNotFoundError("Document not found while refreshing reference graph")
                return
            payload = current.model_dump(by_alias=True)

            # G31/G33: a writer-side eligibility guard belongs here, but it
            # cannot use the current publication policy yet. See G33: the
            # real processing_status vocabulary includes metadata_extracted,
            # retrying and skipped, none of which ProcessingState defines, so
            # the policy's unknown-fails-closed rule refuses legitimate
            # in-flight syncs. Guarding here before that is reconciled blocks
            # normal publication - verified by 4 regressions.
            self.graph_ingestion.sync_document_to_falkor(
                document_id=current.id,
                document=payload,
                metadata=metadata,
                upload_type=upload_type or current.uploadType,
                raise_on_error=raise_on_error,
            )
        except Exception as exc:
            logger.debug("FalkorDB refresh failed for %s", document_id, exc_info=True)
            if raise_on_error:
                raise DocumentServiceError(
                    "References were linked, but the reference graph could not be updated. "
                    "Please try syncing again."
                ) from exc

    async def sync_reference_graph(self, document_id: str) -> None:
        """Refresh the reference graph and surface failures to interactive callers."""
        await self._sync_current_document_to_falkor(
            document_id,
            raise_on_error=True,
        )

    def _validate_document_id(self, document_id: str) -> ObjectId:
        """
        Validate and convert document ID to ObjectId.

        Args:
            document_id: Document ID string to validate

        Returns:
            ObjectId instance

        Raises:
            InvalidDocumentIdError: If ID format is invalid
        """
        if not document_id or not isinstance(document_id, str):
            raise InvalidDocumentIdError(f"Invalid document ID: {document_id}")

        try:
            return ObjectId(document_id)
        except InvalidId as e:
            raise InvalidDocumentIdError(f"Invalid ObjectId format: {document_id}") from e

    def _coerce_reference_entry(self, value: Any) -> Optional[Dict[str, Any]]:
        """Normalize raw reference payloads into a consistent dictionary."""
        if value is None:
            return None

        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            parsed = parse_legacy_reference_text(raw)
            if parsed:
                return parsed
            return {"raw": raw, "text": raw}

        if hasattr(value, "model_dump"):
            try:
                data = value.model_dump(by_alias=True, exclude_none=True)  # type: ignore[attr-defined]
            except TypeError:
                data = dict(value)  # type: ignore[arg-type]
        elif hasattr(value, "dict"):
            data = value.dict()
        elif isinstance(value, dict):
            data = {k: v for k, v in value.items() if v not in (None, "", [], {})}
        else:
            raw = str(value).strip()
            return {"raw": raw} if raw else None

        def _clean(val: Any) -> str:
            if val is None:
                return ""
            if isinstance(val, str):
                return val.strip()
            return str(val).strip()

        letter = _clean(data.get("letterNo") or data.get("letter_no"))
        date = _clean(data.get("date"))
        text_value = _clean(data.get("text"))
        raw = _clean(data.get("raw") or letter or text_value)

        parsed_from_text = None
        if not letter and not date:
            parsed_from_text = parse_legacy_reference_text(raw or text_value)
        if parsed_from_text:
            letter = parsed_from_text["letterNo"]
            date = parsed_from_text["date"]
            raw = parsed_from_text["raw"]

        entry: Dict[str, Any] = {}
        if raw:
            entry["raw"] = raw
        if letter:
            entry["letterNo"] = letter
            if data.get("letter_no") or data.get("raw") or parsed_from_text:
                entry["letter_no"] = letter
        if date:
            entry["date"] = date
        if text_value and text_value != letter and not parsed_from_text:
            entry["text"] = text_value

        return entry if entry else None

    def _normalize_metadata_references(self, references: Any) -> List[Dict[str, Any]]:
        normalized: List[Dict[str, Any]] = []
        if not references:
            return normalized

        seen: Set[Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]] = set()
        for ref in references:
            entry = self._coerce_reference_entry(ref)
            if not entry:
                continue

            date_value = entry.get("date")
            if date_value:
                try:
                    formatted = format_date_ddmmyyyy(date_value)
                    if formatted:
                        entry = dict(entry)
                        entry["date"] = formatted
                except Exception:
                    pass

            key = (
                entry.get("letterNo"),
                entry.get("date"),
                entry.get("text"),
                entry.get("raw"),
            )
            if key in seen:
                continue
            seen.add(key)

            has_structured_fields = any(
                entry.get(field) for field in ("letterNo", "letter_no", "date", "text")
            )
            if "raw" in entry and not has_structured_fields:
                entry = dict(entry)
                entry.pop("raw", None)
                if not entry:
                    continue

            normalized.append(entry)

        return normalized
    async def get_documents(self, skip: int = 0, limit: int = 50) -> List[Optional[Document]]:
        """
        Retrieve multiple documents with pagination.

        Args:
            skip: Number of documents to skip (default: 0)
            limit: Maximum number of documents to return (default: 50)

        Returns:
            List of Document instances

        Raises:
            DocumentServiceError: If retrieval fails
        """
        try:
            skip, limit = validate_pagination(skip, limit)

            logger.info(f"Retrieving documents: skip={skip}, limit={limit}")

            db = await self._get_db()
            raw_documents, _ = await fetch_paginated(
                db.documents,
                skip=skip,
                limit=limit,
            )
            documents: List[Optional[Document]] = []

            for doc_data in raw_documents:
                try:
                    document = Document(**doc_data) if doc_data else None
                    documents.append(document)
                except Exception as e:
                    logger.warning(
                        "Failed to parse document %s: %s",
                        doc_data.get("_id", "unknown") if isinstance(doc_data, dict) else "unknown",
                        e,
                    )
                    documents.append(None)  # Keep position but mark as failed

            logger.info(f"Retrieved {len(documents)} documents")
            return documents

        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Failed to retrieve documents: {e}")
            raise DocumentServiceError(f"Document retrieval failed: {str(e)}")

    async def get_document(self, document_id: str) -> Optional[Document]:
        """
        Retrieve a single document by ID.

        Supports both Mongo ObjectId and string/UUID style IDs, since legacy data
        may store _id as a string. Tries ObjectId first, then falls back to raw string.
        """
        try:
            logger.debug(f"Retrieving document: {document_id}")
            db = await self._get_db()

            doc_data = None
            # Try as ObjectId
            try:
                oid = ObjectId(document_id)
                doc_data = await db.documents.find_one({"_id": oid})
            except Exception:
                # Fallback to string id
                doc_data = await db.documents.find_one({"_id": document_id})

            if not doc_data:
                logger.info(f"Document not found: {document_id}")
                return None
            if doc_data.get("lifecycle_state") == "deleted":
                logger.info(f"Document is soft-deleted: {document_id}")
                return None

            document = Document(**doc_data)
            logger.info(f"Retrieved document: {document_id}")
            return document

        except Exception as e:
            logger.error(f"Failed to retrieve document {document_id}: {e}")
            raise DocumentServiceError(f"Document retrieval failed: {str(e)}")

    def _resolve_upload_notification_context(self, document: Document) -> NotificationContext:
        project_id = getattr(document, "project_id", None)
        if project_id and str(project_id).strip():
            return NotificationContext.PROJECT
        return NotificationContext.ORGANIZATION

    def _build_upload_notification_data(self, document: Document, document_id: str) -> Dict[str, Any]:
        upload_type = str(getattr(document, "uploadType", "") or "document").strip().lower()
        upload_label = upload_type.title() if upload_type else "Document"
        document_label = getattr(document, "letterNo", None) or getattr(document, "filename", None) or "Document"
        subject = (getattr(document, "subject", None) or "").strip()

        message = f"{upload_label} document {document_label} uploaded"
        if subject:
            message = f"{message}. Subject: {subject}"

        return {
            "title": "New document uploaded",
            "message": message,
            "document_id": document_id,
            "letter_no": getattr(document, "letterNo", None),
            "subject": subject or None,
            "filename": getattr(document, "filename", None),
            "upload_type": getattr(document, "uploadType", None),
            "organization_id": getattr(document, "organization_id", None),
            "project_id": getattr(document, "project_id", None),
        }

    async def create_document(
        self,
        document: Optional[Document] = None,
        emit_upload_notification: bool = True,
        **kwargs,
    ) -> Document:
        """
        Create a new document.
        Accepts either a Document instance or keyword fields from routers.
        """
        try:
            generated_id: Optional[ObjectId] = None
            if document is None:
                # Build Document from kwargs expected by routers
                required = ["filename", "organization_id", "project_id", "upload_type", "letter_no", "date", "current_user"]
                for r in required:
                    if r not in kwargs:
                        raise ValueError(f"Missing required field: {r}")

                file_path = kwargs.get("file_path") or kwargs.get("filepath_local") or kwargs.get("filepath_s3")
                if not file_path:
                    raise ValueError("Missing required field: file_path")
                filename = kwargs["filename"]
                organization_id = kwargs["organization_id"]
                project_id = kwargs["project_id"]
                upload_type = kwargs["upload_type"]
                letter_no = kwargs["letter_no"]
                date = kwargs["date"]
                current_user = kwargs["current_user"]
                pathStructure = kwargs.get("pathStructure")
                pathStructure1 = kwargs.get("pathStructure1")
                filepath_s3 = kwargs.get("filepath_s3", "")

                file_bytes = None
                # Size will be computed only if provided
                filesize = 0
                if file_path and not str(file_path).startswith("s3://"):
                    try:
                        from pathlib import Path
                        p = Path(file_path)
                        if p.exists():
                            filesize = p.stat().st_size
                    except Exception:
                        pass

                # Determine mime
                try:
                    if file_bytes is None and file_path and not str(file_path).startswith("s3://"):
                        with open(file_path, "rb") as f:
                            file_bytes = f.read(5120)
                    mime = sniff_mime_from_bytes(file_bytes or b"")
                except Exception:
                    mime = "application/octet-stream"

                # Honor caller-provided status; default by direction only when omitted.
                status = kwargs.get("status")
                if not status:
                    status = "draft"
                    if upload_type and upload_type.lower() == "incoming":
                        status = "Received"
                    elif upload_type and upload_type.lower() == "outgoing":
                        status = "Sent"

                generated_id = ObjectId()
                document = Document(
                    _id=str(generated_id),
                    organization_id=organization_id,
                    project_id=project_id,
                    filename=filename,
                    filepath_local=file_path,
                    filepath_s3=filepath_s3,
                    pathStructure=pathStructure,
                    pathStructure1=pathStructure1,
                    filetype=mime,
                    filesize=filesize,
                    uploadType=upload_type,
                    letterNo=letter_no,
                    date=date,
                    subject=kwargs.get("subject") or "",
                    from_=kwargs.get("from_"),
                    to=kwargs.get("to"),
                    tags=kwargs.get("tags") or [],
                    subTags=kwargs.get("sub_tags") or [],
                    status=status,
                    ocrEnabled=kwargs.get("ocr_enabled", True),
                    compressionEnabled=kwargs.get("compression_enabled", False),
                    createdBy=getattr(current_user, "id", None) or getattr(current_user, "email", "system"),
                )

            if not isinstance(document, Document):
                raise ValueError("document must be a Document instance")

            logger.info("Creating new document")
            logger.info(
                "[document_pipeline] Upload received for %s (path=%s, upload_type=%s)",
                document.filename,
                getattr(document, "filepath_local", None),
                getattr(document, "uploadType", None),
            )

            # Convert document to dict and insert
            document_dict = document.model_dump(by_alias=True, exclude_unset=True)
            if "_id" in document_dict:
                doc_id_value = document_dict["_id"]
                if isinstance(doc_id_value, ObjectId):
                    document_dict["_id"] = doc_id_value
                elif isinstance(doc_id_value, str):
                    try:
                        document_dict["_id"] = ObjectId(doc_id_value)
                    except InvalidId as exc:
                        if generated_id is not None:
                            document_dict["_id"] = generated_id
                        else:
                            raise DocumentServiceError(f"Invalid document ID format: {doc_id_value}") from exc
                else:
                    document_dict["_id"] = ObjectId(str(doc_id_value))
            elif generated_id is not None:
                document_dict["_id"] = generated_id
            # Remove _id if present to let MongoDB generate it
            document_dict.pop("_id", None)

            if document_dict.get("letterNo"):
                document_dict["letterNoNormalized"] = normalize_letter_code(str(document_dict.get("letterNo")))
            else:
                document_dict["letterNoNormalized"] = None
            document_dict.setdefault("lifecycle_state", "active")
            document_dict.setdefault("_revision", 1)

            db = await self._get_db()
            result = await db.documents.insert_one(document_dict)

            if not result.inserted_id:
                raise DocumentServiceError("Failed to insert document - no ID returned")

            actor = kwargs.get("current_user")
            actor_id = (
                getattr(actor, "id", None)
                or getattr(actor, "email", None)
                or getattr(document, "createdBy", None)
            )

            # Emit notification for new upload
            if self.notification_service and emit_upload_notification:
                try:
                    doc_id = str(result.inserted_id)
                    await self.notification_service.emit(
                        NotificationType.NEW_UPLOAD,
                        doc_id,
                        "document",
                        context=self._resolve_upload_notification_context(document),
                        actor_id=actor_id,
                        data=self._build_upload_notification_data(document, doc_id),
                        actions=[
                            {
                                "key": "view_document",
                                "label": "View Document",
                                "method": "navigate",
                                "href": f"/documentviewer/{doc_id}",
                            }
                        ],
                        resource_link=f"/documentviewer/{doc_id}",
                        dedupe_key=f"document:new_upload:{doc_id}",
                    )
                    logger.info(f"Emitted NEW_UPLOAD notification for document {doc_id}")
                except Exception as e:
                    logger.error(f"Failed to emit NEW_UPLOAD for {result.inserted_id}: {e}")

            # Retrieve the created document
            created_doc_data = await db.documents.find_one({"_id": result.inserted_id})
            if not created_doc_data:
                raise DocumentServiceError("Failed to retrieve created document")
            created_document = Document(**created_doc_data)
            logger.info(f"Created document: {str(result.inserted_id)}")
            logger.info(
                "[document_pipeline] Document %s stored and ready for OCR queue",
                str(result.inserted_id),
            )
            return created_document

        except ValueError:
            raise
        except DocumentServiceError:
            raise
        except Exception as e:
            logger.error(f"Failed to create document: {e}")
            raise DocumentServiceError(f"Document creation failed: {str(e)}")


    async def get_document_by_id(self, document_id: str) -> Optional[Document]:
        return await self.get_document(document_id)

    async def enrich_document(self, document: Document) -> Document:
        """
        Enrich document for read operations:
         - Resolve project_name from project_id
         - Resolve Tag/Sub-Tag names from their IDs when possible
        This enrichment only affects read responses and does not modify data at rest.
        """
        try:
            db = await self._get_db()

            # Resolve project name
            project_name = None
            try:
                qid = ObjectId(document.project_id) if isinstance(document.project_id, str) and len(document.project_id) == 24 else document.project_id
                proj = await db.projects.find_one({"_id": qid})
                if proj:
                    project_name = proj.get("name") or proj.get("title")
            except Exception:
                project_name = None

            # Resolve tag names (keep original order; if already name, keep as is)
            tag_names: list[str] = []
            try:
                original_tags = list(document.tags or [])
                obj_ids = []
                name_map: Dict[str, str] = {}
                for t in original_tags:
                    if isinstance(t, str) and len(t) == 24:
                        try:
                            obj_ids.append(ObjectId(t))
                        except Exception:
                            # Not a valid ObjectId, treat as name
                            name_map[str(t)] = str(t)
                    else:
                        name_map[str(t)] = str(t)

                if obj_ids:
                    async for tag_doc in db.tags.find({"_id": {"$in": obj_ids}}):
                        _id = str(tag_doc.get("_id"))
                        name_map[_id] = str(tag_doc.get("name") or _id)

                for t in original_tags:
                    tag_names.append(name_map.get(str(t), str(t)))
            except Exception:
                tag_names = list(document.tags or [])

            # Resolve sub-tag names (keep original order; if already name, keep as is)
            subtag_names: list[str] = []
            try:
                original_subtags = list(document.subTags or [])
                obj_ids = []
                name_map = {}
                for st in original_subtags:
                    if isinstance(st, str) and len(st) == 24:
                        try:
                            obj_ids.append(ObjectId(st))
                        except Exception:
                            name_map[str(st)] = str(st)
                    else:
                        name_map[str(st)] = str(st)

                if obj_ids:
                    async for st_doc in db.subtags.find({"_id": {"$in": obj_ids}}):
                        _id = str(st_doc.get("_id"))
                        name_map[_id] = str(st_doc.get("name") or _id)

                for st in original_subtags:
                    subtag_names.append(name_map.get(str(st), str(st)))
            except Exception:
                subtag_names = list(document.subTags or [])

            # Return enriched copy
            return document.model_copy(
                update={
                    "project_name": project_name,
                    "tags": tag_names or document.tags,
                    "subTags": subtag_names or document.subTags,
                }
            )
        except Exception:
            # On any enrichment failure, return the original document
            return document

    async def validate_update(self, update_data: DocumentUpdate, current_user: Any = None) -> DocumentUpdate:
        if isinstance(update_data, DocumentUpdate):
            return update_data
        try:
            return DocumentUpdate(**(update_data or {}))
        except Exception:
            # Fall back to empty update
            return DocumentUpdate()

    async def list_documents(
        self,
        query: Dict[str, Any],
        pagination: Dict[str, Any],
        *,
        include_contract_uploads: bool = False,
        index_only: bool = False,
    ) -> tuple[list[Document], int]:
        """List Documents of the general Document Library.

        ``index_only`` leaves each letter's text and extraction detail in the
        database (``INDEX_VIEW_OMITTED_FIELDS``); the rows and ``total`` are the
        same.

        Contract uploads are not listed here: they belong to the contract
        library (``ContractService.list_uploads``). ``include_contract_uploads``
        is for the link picker alone, which offers every linkable Document,
        contract volumes included, as evidence for a register entry.
        """
        db = await self._get_db()
        skip = int(pagination.get("skip", 0) or 0)
        limit = int(pagination.get("limit", 50) or 50)
        skip, limit = validate_pagination(skip, limit)
        query = dict(query or {})
        # Deleted documents never list; documents held for duplicate review and
        # confirmed duplicates are unpublished until/unless they are released.
        query.setdefault(
            "lifecycle_state",
            {"$nin": ["deleted", "duplicate_review", "duplicate"]},
        )
        # Phase 8: child documents (enclosures, annexures, attachments) are
        # reached through their parent, not listed beside it.
        from .child_document_service import top_level_only

        query = top_level_only(query)
        if not include_contract_uploads:
            from .contract_source import general_library_only

            query = general_library_only(query)
        raw_items, page = await fetch_paginated(
            db.documents,
            filter=query,
            projection={field: 0 for field in INDEX_VIEW_OMITTED_FIELDS} if index_only else None,
            sort=document_list_sort(pagination.get("sort_by"), pagination.get("sort_order")),
            skip=skip,
            limit=limit,
            count_total=True,
        )
        items: list[Document] = []
        for raw_doc in raw_items:
            try:
                doc_data = dict(raw_doc)

                if not doc_data.get("createdAt"):
                    for key in ("created_at", "uploadedAt", "uploaded_at", "created_on", "createdOn"):
                        value = doc_data.get(key)
                        if value:
                            doc_data["createdAt"] = value
                            break

                if not doc_data.get("createdAt"):
                    object_id = doc_data.get("_id")
                    if isinstance(object_id, ObjectId):
                        generated = object_id.generation_time
                        doc_data["createdAt"] = generated
                        try:
                            await db.documents.update_one(
                                {"_id": object_id},
                                {"$set": {"createdAt": generated}},
                            )
                        except Exception:
                            logger.debug("Unable to persist inferred createdAt for %s", object_id, exc_info=True)

                if "updatedAt" not in doc_data:
                    for key in ("updated_at", "updated_on", "updatedOn"):
                        value = doc_data.get(key)
                        if value:
                            doc_data["updatedAt"] = value
                            break

                items.append(Document(**doc_data))
            except Exception:
                continue
        total = page.total if page.total is not None else len(items)
        return items, total

    async def add_enclosure(
        self,
        document_id: str,
        content: bytes,
        filename: str,
        current_user: Any = None,
        *,
        filepath_local: Optional[str] = None,
        filepath_s3: Optional[str] = None,
        storage_key: Optional[str] = None,
        file_object_id: Optional[str] = None,
        storage_locations: Optional[List[Dict[str, Any]]] = None,
        filetype: Optional[str] = None,
        filesize: Optional[int] = None,
    ) -> EnclosureResponse:
        db = await self._get_db()
        doc_oid = self._validate_document_id(document_id)
        enc = Enclosure(
            id=str(ObjectId()),
            filename=filename,
            filepath_local=filepath_local,
            filepath_s3=filepath_s3,
            presigned_url=None,
            filetype=filetype or sniff_mime_from_bytes(content, filename),
            filesize=int(filesize if filesize is not None else len(content or b"")),
            uploadedBy=(getattr(current_user, "id", None) or getattr(current_user, "email", "system")),
        )
        enc_doc = enc.model_dump(by_alias=True)
        if storage_key:
            enc_doc["storage_key"] = storage_key
        if file_object_id:
            enc_doc["file_object_id"] = file_object_id
        if storage_locations:
            enc_doc["storage_locations"] = storage_locations
        await db.documents.update_one({"_id": doc_oid}, {"$push": {"enclosures": enc_doc}})
        return EnclosureResponse(enclosure=enc, message="Enclosure added successfully")

    async def queue_document_processing(
        self,
        document: Document,
        file_path: str,
        *,
        requested_by: Optional[str] = None,
        force: bool = False,
        job_id: Optional[str] = None,
    ) -> str:
        """Create a durable processing job for an uploaded document.

        With ``job_id`` the job is inserted under that ``_id`` at most once: a
        repeat after the job settled, or a concurrent duplicate, returns the
        existing job instead of queueing the document again.
        """

        db = await self._get_db()
        if job_id is not None and await db.document_processing_jobs.find_one(
            {"_id": job_id}, {"_id": 1}
        ):
            return job_id
        now = datetime.utcnow()
        active_statuses = ["queued", "processing", "retrying"]
        if not force:
            existing = await db.document_processing_jobs.find_one(
                {
                    "document_id": document.id,
                    "status": {"$in": active_statuses},
                },
                sort=[("created_at", -1)],
            )
            if existing:
                job_id = str(existing["_id"])
                await db.documents.update_one(
                    {"_id": self._validate_document_id(document.id)},
                    {
                        "$set": {
                            "processing_status": existing.get("status", "queued"),
                            "processing_job_id": job_id,
                            "updatedAt": now,
                        }
                    },
                )
                return job_id

        requested_job_id = job_id
        job_id = job_id or str(ObjectId())
        job: Dict[str, Any] = {
            "_id": job_id,
            "document_id": document.id,
            "file_path": file_path,
            "sha256": getattr(document, "sha256", None),
            "organization_id": document.organization_id,
            "project_id": document.project_id,
            "upload_type": document.uploadType,
            # The validated MIME from intake, carried so the worker dispatches
            # on what the bytes actually are rather than re-sniffing them
            # without the filename context intake had.
            "source_mime": getattr(document, "filetype", None),
            # Decided once, here, and honoured by every reader. Changing the
            # flag or allowlist later affects only new work, never this job.
            "pipeline_version": resolve_pipeline_version(
                organization_id=document.organization_id,
                enabled=bool(settings.UNIFIED_EXTRACTION_ENABLED),
                canary_org_ids=settings.canary_org_id_set(),
            ),
            "status": "queued",
            "stage": "queued",
            "attempts": 0,
            "max_attempts": 3,
            "requested_by": requested_by,
            "created_at": now,
            "queued_at": now,
            "updated_at": now,
            # Page-level resumability checkpoint. Populated after each
            # extraction attempt so a resumed job knows exactly which pages it
            # still owes instead of re-running the whole document.
            "processing_state": ProcessingState.QUEUED.value,
            "expected_page_numbers": [],
            "resolved_page_numbers": [],
            "remaining_page_numbers": [],
            "review_page_numbers": [],
            "page_attempts": {},
            "resume_count": 0,
        }
        try:
            await db.document_processing_jobs.insert_one(job)
        except DuplicateKeyError:
            if requested_job_id is None:
                raise
            # A concurrent duplicate queued it first; that job is this job.
            return job_id
        await db.documents.update_one(
            {"_id": self._validate_document_id(document.id)},
            {
                "$set": {
                    "processing_status": "queued",
                    "processing_job_id": job_id,
                    "processing_error": None,
                    "updatedAt": now,
                }
            },
        )
        logger.info(
            "[document_pipeline] Durable processing job queued document_id=%s job_id=%s file=%s",
            document.id,
            job_id,
            file_path,
        )
        return job_id

    async def get_processing_status(self, document_id: str) -> Optional[Dict[str, Any]]:
        db = await self._get_db()
        document = await self.get_document(document_id)
        if not document:
            return None
        job = None
        if getattr(document, "processing_job_id", None):
            job = await db.document_processing_jobs.find_one({"_id": document.processing_job_id})
        if not job:
            job = await db.document_processing_jobs.find_one(
                {"document_id": document_id},
                sort=[("created_at", -1)],
            )
        if not job:
            return {
                "_id": "",
                "document_id": document_id,
                "status": getattr(document, "processing_status", None) or "not_queued",
                "stage": None,
                "attempts": 0,
                "max_attempts": 0,
                "error": getattr(document, "processing_error", None),
                "metadata": getattr(document, "processing_metadata", None),
                "created_at": getattr(document, "createdAt", None) or datetime.utcnow(),
                "updated_at": getattr(document, "updatedAt", None) or datetime.utcnow(),
            }
        return job

    async def process_next_processing_jobs(
        self, *, limit: int = 3, pipeline_versions: Optional[Set[str]] = None
    ) -> int:
        """Claim and process queued durable jobs. Intended for worker/background loops."""

        await self.recover_stale_processing_jobs(limit=max(1, limit))
        processed = 0
        for _ in range(max(1, limit)):
            job = await self._claim_next_processing_job(
                pipeline_versions=pipeline_versions
            )
            if not job:
                break
            await self.process_document_job(str(job["_id"]), claimed_job=job)
            processed += 1
        return processed

    async def _claim_next_processing_job(
        self, *, pipeline_versions: Optional[Set[str]] = None
    ) -> Optional[Dict[str, Any]]:
        db = await self._get_db()
        now = datetime.utcnow()
        # A restricted worker physically cannot claim the other pipeline's
        # jobs. This is what makes a per-tenant canary real rather than a
        # label: without it, one worker drains every tenant's queue.
        query: Dict[str, Any] = {
            "status": {"$in": ["queued", "retrying"]},
            "$or": [
                {"run_after": {"$exists": False}},
                {"run_after": {"$lte": now}},
            ],
        }
        restriction = claim_filter_for(pipeline_versions)
        if restriction:
            # Only wrap when actually restricting, so the unrestricted claim
            # keeps exactly the shape it had before pipeline versioning.
            query = {"$and": [query, restriction]}

        return await db.document_processing_jobs.find_one_and_update(
            query,
            {
                "$set": {
                    "status": "processing",
                    "stage": "claimed",
                    "started_at": now,
                    "heartbeat_at": now,
                    "updated_at": now,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("created_at", 1)],
            return_document=ReturnDocument.AFTER,
        )

    async def recover_stale_processing_jobs(self, *, limit: int = 25) -> int:
        """Move crashed/stuck Mongo-backed document jobs back to retrying.

        The document pipeline touches local/S3 storage, OCR, Mongo metadata,
        Qdrant vectors, and FalkorDB graph sync. If a worker dies while a job is
        marked ``processing``, that document can remain stuck forever. Recovery
        is heartbeat-based so a slow but healthy OCR/vector job is not duplicated.
        """

        db = await self._get_db()
        recovered = 0
        now = datetime.utcnow()
        stale_after_seconds = max(300, int(settings.DOCUMENT_PROCESSING_STALE_AFTER_SECONDS))
        stale_before = now - timedelta(seconds=stale_after_seconds)
        for _ in range(max(1, limit)):
            job = await db.document_processing_jobs.find_one_and_update(
                {
                    "status": "processing",
                    "$or": [
                        {"heartbeat_at": {"$exists": True, "$lte": stale_before}},
                        {"heartbeat_at": {"$exists": False}, "updated_at": {"$lte": stale_before}},
                    ],
                },
                {
                    "$set": {
                        "status": "retrying",
                        "stage": "recovered_stale",
                        "run_after": now,
                        "recovered_at": now,
                        "updated_at": now,
                        "error": {
                            "message": f"Recovered stale processing job after {stale_after_seconds} seconds without heartbeat",
                            "timestamp": now,
                            "terminal": False,
                        },
                    }
                },
                sort=[("updated_at", 1)],
                return_document=ReturnDocument.AFTER,
            )
            if not job:
                break
            recovered += 1
            document_id = str(job.get("document_id") or "")
            try:
                await db.documents.update_one(
                    {"_id": self._validate_document_id(document_id)},
                    {
                        "$set": {
                            "processing_status": "retrying",
                            "processing_error": job.get("error"),
                            "updatedAt": now,
                        }
                    },
                )
            except Exception:
                logger.debug(
                    "Unable to update document status while recovering stale processing job document_id=%s job_id=%s",
                    document_id,
                    job.get("_id"),
                    exc_info=True,
                )
            logger.warning(
                "Recovered stale document processing job document_id=%s job_id=%s stale_after_seconds=%s",
                document_id,
                job.get("_id"),
                stale_after_seconds,
            )
        return recovered

    async def _heartbeat_processing_job(self, job_id: str) -> None:
        interval = max(
            5,
            min(
                int(settings.DOCUMENT_PROCESSING_HEARTBEAT_SECONDS),
                max(5, int(settings.DOCUMENT_PROCESSING_STALE_AFTER_SECONDS) // 2),
            ),
        )
        while True:
            await asyncio.sleep(interval)
            db = await self._get_db()
            now = datetime.utcnow()
            await db.document_processing_jobs.update_one(
                {"_id": job_id, "status": "processing"},
                {"$set": {"heartbeat_at": now, "updated_at": now}},
            )

    async def process_document_job(
        self,
        job_id: str,
        *,
        claimed_job: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Run a durable document-processing job and update terminal state."""

        db = await self._get_db()
        job = claimed_job or await db.document_processing_jobs.find_one({"_id": job_id})
        if not job:
            logger.warning("Document processing job %s not found", job_id)
            return False

        if job.get("status") in {"completed", "dead_lettered"}:
            return job.get("status") == "completed"

        if job.get("status") != "processing":
            job = await db.document_processing_jobs.find_one_and_update(
                {"_id": job_id, "status": {"$in": ["queued", "retrying"]}},
                {
                    "$set": {
                        "status": "processing",
                        "stage": "started",
                        "started_at": datetime.utcnow(),
                        "updated_at": datetime.utcnow(),
                    },
                    "$inc": {"attempts": 1},
                },
                return_document=ReturnDocument.AFTER,
            )
            if not job:
                return False

        document_id = str(job["document_id"])
        now = datetime.utcnow()
        from .contract_source import is_contract_source
        from .publication_policy import resolve_canonical_document

        entry_document = await resolve_canonical_document(db, document_id)
        if await is_contract_source(db, document_id, entry_document):
            # Refused before anything is written: marking the document
            # `processing` would make the projection builder see an ingest in
            # flight, and a retried refusal would walk the job to dead-letter
            # while holding it there. Closed once, terminally; the contract
            # reindex is the path that re-reads a contract, promoted or not.
            message = (
                "Document is a contract source (a contract upload, or governed by a "
                "Contract Master instrument); reprocess it through the contract reindex"
            )
            logger.warning("Document %s: %s", document_id, message)
            await db.document_processing_jobs.update_one(
                {"_id": job_id},
                {
                    "$set": {
                        "status": "dead_lettered",
                        "stage": "skipped_governed_contract",
                        "error": {"message": message, "timestamp": now, "terminal": True},
                        "updated_at": now,
                    }
                },
            )
            return False
        # What this run is about to overwrite, so a run that turns out to be
        # on a contract source can hand the document back as it found it.
        await db.document_processing_jobs.update_one(
            {"_id": job_id},
            {"$set": {"previous_processing_status": (entry_document or {}).get("processing_status")}},
        )
        await db.documents.update_one(
            {"_id": self._validate_document_id(document_id)},
            {
                "$set": {
                    "processing_status": "processing",
                    "processing_job_id": job_id,
                    "processing_error": None,
                    "updatedAt": now,
                }
            },
        )
        heartbeat_task = asyncio.create_task(self._heartbeat_processing_job(job_id))
        failure: Optional[str] = None
        try:
            ok = await self.process_document_async(
                document_id=document_id,
                file_path=str(job.get("file_path") or ""),
                organization_id=job.get("organization_id"),
                project_id=job.get("project_id"),
                upload_type=job.get("upload_type"),
                job_id=job_id,
            )
        except Exception as exc:
            logger.exception("Document processing job failed document_id=%s job_id=%s", document_id, job_id)
            ok = False
            failure = str(exc)
        finally:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await heartbeat_task

        # Every status this run writes from here on - completed, retrying,
        # failed, resumed, stored-only, human review - is decided by a check
        # made minutes ago. The document may have become a contract source
        # since (promotion, an upload-type edit); its status then belongs to
        # the contract writers, and a contract extraction hold must not be
        # lifted by this run's verdict.
        if await self._release_run_for_contract_source(db, job_id, document_id):
            return False
        if failure is not None:
            await self._mark_processing_failure(job, failure)

        if ok:
            # A successful processor return may still carry deferred, failed,
            # or unrenderable pages. Trust the durable checkpoint over the
            # boolean: marking such a document `completed` is exactly the
            # silent-success failure this pipeline must not repeat.
            checkpoint = await db.document_processing_jobs.find_one({"_id": job_id}) or {}
            checkpoint_state = checkpoint.get("processing_state")
            if checkpoint_state == ProcessingState.PARTIALLY_PROCESSED.value:
                if not list(checkpoint.get("remaining_page_numbers") or []):
                    # Partial with nothing outstanding means the quality gate,
                    # not an unextracted page, held this document back. A
                    # resume would re-extract every page of the run to reach
                    # the same verdict - and a resumed attempt with no retry
                    # set rewrites every row of the run to do it. That is the
                    # page-loss path this pipeline must not have, so it goes to
                    # the person the gate was asking for.
                    await self._mark_human_review(job_id, document_id, checkpoint)
                    return False
                await self._schedule_page_resume(job_id, document_id, checkpoint)
                return False
            if checkpoint_state == ProcessingState.HUMAN_REVIEW_REQUIRED.value:
                await self._mark_human_review(job_id, document_id, checkpoint)
                return False
            if checkpoint_state == ProcessingState.STORED_ONLY.value:
                await self._mark_stored_only(job_id, document_id)
                return False
            # Extraction finished, but `completed` also claims the indexing
            # this run attempted finished. Embedding failures are recorded as
            # partial failures and swallowed so the extracted text survives;
            # reading only the checkpoint reported such a run `completed`.
            unfinished = await self._unfinished_indexing(db, checkpoint, document_id)
            if unfinished:
                await self._mark_indexing_incomplete(job_id, document_id, unfinished)
                return False

            completed_at = datetime.utcnow()
            await db.document_processing_jobs.update_one(
                {"_id": job_id},
                {
                    "$set": {
                        "status": "completed",
                        "stage": "completed",
                        "completed_at": completed_at,
                        "updated_at": completed_at,
                        "error": None,
                    }
                },
            )
            await db.documents.update_one(
                {"_id": self._validate_document_id(document_id)},
                {
                    "$set": {
                        "processing_status": "completed",
                        "processing_job_id": job_id,
                        "processed_at": completed_at,
                        "processing_error": None,
                        "updatedAt": completed_at,
                    }
                },
            )
            try:
                from .document_audit_service import DocumentAuditService
                from .observability import observability_registry

                document = await self.get_document(document_id)
                await DocumentAuditService().emit(
                    resource_type="document",
                    resource_id=document_id,
                    event_type="document.processing_completed",
                    organization_id=getattr(document, "organization_id", None),
                    project_id=getattr(document, "project_id", None),
                    metadata={"job_id": job_id},
                )
                await observability_registry.record_domain_event(
                    resource_type="document",
                    event_type="processing_completed",
                )
            except Exception:
                logger.debug("Failed to emit processing completion audit for %s", document_id, exc_info=True)
            return True

        latest = await db.document_processing_jobs.find_one({"_id": job_id})
        if (
            latest
            and latest.get("processing_state")
            == ProcessingState.HUMAN_REVIEW_REQUIRED.value
        ):
            # The attempt failed in a way no retry can heal - an extraction run
            # whose page evidence and checkpoint disagree. Retrying would burn
            # the remaining attempts re-deriving the same answer, so this goes
            # straight to the terminal state a person can act on.
            await self._mark_human_review(job_id, document_id, latest)
            return False
        if latest and latest.get("status") not in {"failed", "retrying", "dead_lettered"}:
            failure_message = "Document processing failed"
            latest_error = latest.get("error")
            if isinstance(latest_error, dict) and latest_error.get("message"):
                failure_message = str(latest_error["message"])
            else:
                failed_document = await db.documents.find_one(
                    {"_id": self._validate_document_id(document_id)},
                    {"processing_error": 1},
                )
                document_error = (failed_document or {}).get("processing_error")
                if isinstance(document_error, dict) and document_error.get("message"):
                    failure_message = str(document_error["message"])
            await self._mark_processing_failure(latest, failure_message)
        return False

    async def _release_run_for_contract_source(
        self, db: Any, job_id: str, document_id: str
    ) -> bool:
        """End a run whose document became a contract source while it worked.

        Asks ``services.contract_source`` with the document read now. If it is
        a contract source, the job is closed the way the entry check closes it
        and the document gets back the status this run found - only while it
        still carries this run's own ``processing`` marker, so a status a
        contract writer set meanwhile (an extraction hold, a reindex) is never
        overwritten. Returns whether the run was ended. Raises like the entry
        check if governance cannot be read: nothing is written then.
        """
        from .contract_source import is_contract_source
        from .publication_policy import resolve_canonical_document

        document = await resolve_canonical_document(db, document_id)
        if not await is_contract_source(db, document_id, document):
            return False
        now = datetime.utcnow()
        job = await db.document_processing_jobs.find_one({"_id": job_id}) or {}
        await db.document_processing_jobs.update_one(
            {"_id": job_id},
            {
                "$set": {
                    "status": "dead_lettered",
                    "stage": "skipped_governed_contract",
                    "error": {
                        "message": (
                            "Document became a contract source (a contract upload, or "
                            "governed by a Contract Master instrument) during processing; "
                            "reprocess it through the contract reindex"
                        ),
                        "timestamp": now,
                        "terminal": True,
                    },
                    "updated_at": now,
                }
            },
        )
        if document is not None:
            # "processing" is what the contract projection reads as an ingest
            # in flight; left behind by a dead-lettered run it would block the
            # projection with nothing ever clearing it.
            await db.documents.update_one(
                {
                    "_id": document["_id"],
                    "processing_status": "processing",
                    "processing_job_id": job_id,
                },
                {
                    "$set": {
                        "processing_status": job.get("previous_processing_status") or "queued",
                        "updatedAt": now,
                    }
                },
            )
        logger.warning(
            "[document_pipeline] Document %s became a contract source during "
            "processing; the run was closed without writing its verdict",
            document_id,
        )
        return True

    async def _verdict_withheld_for_contract_source(
        self,
        db: Any,
        document_id: str,
        doc_oid: Any,
        job_id: Optional[str],
        run_marker_job_id: Optional[str],
        status_before_run: Optional[str],
    ) -> bool:
        """Should process_document_async write no verdict onto this document?

        Asked immediately before its terminal document write: the run's entry
        check is minutes old, and a document that became a contract source
        since (promotion, an upload-type edit) has its status and error owned
        by the contract writers - a contract extraction hold must survive.
        True means nothing was written; on the no-job path the document gets
        back the status this run found, only while it still carries this
        run's "processing" marker. A job's own end-of-run step
        (``_release_run_for_contract_source``) does that for the job path.
        """
        from .contract_source import is_contract_source
        from .publication_policy import resolve_canonical_document

        document = await resolve_canonical_document(db, document_id)
        if not await is_contract_source(db, document_id, document):
            return False
        logger.warning(
            "[document_pipeline] Document %s became a contract source during "
            "processing; its verdict was not written",
            document_id,
        )
        if not job_id:
            marker = {"_id": doc_oid, "processing_status": "processing"}
            marker["processing_job_id"] = run_marker_job_id
            await db.documents.update_one(
                marker,
                {
                    "$set": {
                        "processing_status": status_before_run or "completed",
                        "updatedAt": datetime.utcnow(),
                    }
                },
            )
        return True

    async def _schedule_page_resume(
        self, job_id: str, document_id: str, checkpoint: Dict[str, Any]
    ) -> None:
        """Requeue a job that resolved some pages but still owes others."""
        db = await self._get_db()
        now = datetime.utcnow()
        remaining = list(checkpoint.get("remaining_page_numbers") or [])
        await db.document_processing_jobs.update_one(
            {"_id": job_id},
            {
                "$set": {
                    "status": "retrying",
                    "stage": "awaiting_page_resume",
                    "run_after": now + timedelta(seconds=5),
                    "updated_at": now,
                    "error": None,
                },
                "$inc": {"resume_count": 1},
            },
        )
        # `partially_processed` is a consumable status, so it must never be
        # written over a block the quality gate just decided: between resume
        # attempts the document's text would otherwise be served to retrieval
        # and drafting while a page was still failing review.
        await db.documents.update_one(
            {
                "_id": self._validate_document_id(document_id),
                "processing_status": {
                    "$ne": ProcessingState.HUMAN_REVIEW_REQUIRED.value
                },
            },
            {
                "$set": {
                    "processing_status": ProcessingState.PARTIALLY_PROCESSED.value,
                    "processing_job_id": job_id,
                    "updatedAt": now,
                }
            },
        )
        logger.info(
            "[document_pipeline] Document %s partially processed; %s page(s) remaining %s",
            document_id,
            len(remaining),
            remaining,
        )

    async def _invalidate_stale_publication(self, document_id: str) -> None:
        """Purge artifacts an EARLIER successful run published for this document.

        Defence-in-depth, deliberately not the primary containment. The
        publication policy already denies a blocked document at every read
        boundary - retrieval, drafting, planning, arbitration - so a stale point
        that survives this purge is still unusable. That ordering matters: if
        containment depended on a remote delete succeeding, a Qdrant outage
        would silently reopen the hole this closes.

        Best effort by design. A failure here is logged and swallowed rather
        than raised, because raising would abort the transition into
        human_review_required and leave the document in a worse state - still
        blocked in fact, but not marked as such.
        """
        try:
            db = await self._get_db()
            raw_doc = await db.documents.find_one(
                {"_id": self._validate_document_id(document_id)}
            )
            if not raw_doc:
                return
            from .contract_source import is_contract_source

            if await is_contract_source(db, str(document_id), raw_doc):
                # Asked again here, not trusted from the run's start: the
                # document became a contract (or was promoted) while this run
                # extracted, and its points and clause rows are the contract
                # writers' - never this pipeline's to purge. An unreadable
                # instrument collection raises, and the except below then
                # leaves everything in place too.
                logger.warning(
                    "[document_pipeline] Not purging %s: it is a contract source",
                    document_id,
                )
                return
            await self._delete_qdrant_vectors(raw_doc, str(document_id))
            await db.document_vectors.delete_many({"document_id": str(document_id)})
            logger.info(
                "[document_pipeline] Purged stale published vectors for %s "
                "after a blocking extraction result",
                document_id,
            )
            await self._invalidate_graph_contribution(db, raw_doc, str(document_id))
        except Exception as exc:
            # Logical containment still holds; this is hygiene.
            logger.warning(
                "[document_pipeline] Could not purge stale vectors for %s: %s. "
                "The document remains logically non-consumable.",
                document_id,
                exc,
            )

    async def _invalidate_graph_contribution(
        self, db: Any, raw_doc: Dict[str, Any], document_id: str
    ) -> None:
        """Remove this document's graph node only if nothing else supports it.

        The node is merged on ``normCode`` alone and carries no ``document_id``,
        so a `DETACH DELETE` keyed on the code would take every other
        document's contribution with it - including other organisations',
        because the key is global. Verified against a real FalkorDB in
        `tests/integration/test_graph_invalidation_falkor.py`: deleting a shared
        node destroyed the peer document's REPLIES_TO edge.

        So deletion is conditional on there being no consumable supporter left.
        This is the existing letter-deletion rule ("still owned by another live
        record") plus publication state.

        Logical denial is the primary containment and does not depend on this
        succeeding: graph results are filtered by the same supporter rule at
        read time, so a node that survives here is still not consumable.
        """
        from .falkor_graph_service import FalkorGraphService, normalize_letter_code
        from .publication_policy import has_consumable_supporter

        letter_no = (
            raw_doc.get("letterNoNormalized")
            or raw_doc.get("letterNo")
            or raw_doc.get("letter_no")
        )
        norm_code = normalize_letter_code(str(letter_no or ""))
        if not norm_code:
            return

        if await has_consumable_supporter(db, norm_code):
            logger.info(
                "[document_pipeline] Keeping graph node %s after blocking %s: "
                "another consumable document still supports it",
                norm_code,
                document_id,
            )
            return

        FalkorGraphService().delete_letter(norm_code)
        logger.info(
            "[document_pipeline] Removed graph node %s: its last consumable "
            "supporter (%s) is now blocked",
            norm_code,
            document_id,
        )

    async def _mark_human_review(
        self, job_id: str, document_id: str, checkpoint: Dict[str, Any]
    ) -> None:
        """Terminal, non-success state: automated recovery cannot finish this."""
        db = await self._get_db()
        now = datetime.utcnow()
        if await self._release_run_for_contract_source(db, job_id, document_id):
            # Its status and evidence belong to the contract writers: not
            # marked for review, not purged.
            return
        # Two reasons a page reaches a person, recorded separately: extraction
        # still owes it (remaining), or the quality gate failed what extraction
        # produced (review). A gate-failed page is never in `remaining`, so a
        # message built from that list alone reported "0 page(s)" for a review
        # the gate raised.
        unresolved = sorted({int(n) for n in checkpoint.get("remaining_page_numbers") or []})
        quality = sorted({int(n) for n in checkpoint.get("review_page_numbers") or []})
        pages = sorted(set(unresolved) | set(quality))
        await db.document_processing_jobs.update_one(
            {"_id": job_id},
            {
                "$set": {
                    "status": ProcessingState.HUMAN_REVIEW_REQUIRED.value,
                    "stage": ProcessingState.HUMAN_REVIEW_REQUIRED.value,
                    "updated_at": now,
                    "completed_at": now,
                }
            },
        )
        await db.documents.update_one(
            {"_id": self._validate_document_id(document_id)},
            {
                "$set": {
                    "processing_status": ProcessingState.HUMAN_REVIEW_REQUIRED.value,
                    "processing_job_id": job_id,
                    "updatedAt": now,
                    "processing_error": {
                        "message": _human_review_message(unresolved, quality),
                        "pages": pages,
                        "unresolved_pages": unresolved,
                        "quality_review_pages": quality,
                        "timestamp": now,
                        "terminal": True,
                    },
                }
            },
        )
        logger.warning(
            "[document_pipeline] Document %s needs human review; pages %s "
            "(unresolved %s, quality review %s)",
            document_id,
            pages,
            unresolved,
            quality,
        )

        # Only after the blocking state is durably persisted. If this ran first
        # and then crashed, the document would be physically unpublished but
        # still marked consumable - stale-safe, but wrong in the other
        # direction. Persisting the block first means every intermediate state
        # is non-consumable.
        await self._invalidate_stale_publication(document_id)
        try:
            from .document_audit_service import DocumentAuditService

            document = await self.get_document(document_id)
            await DocumentAuditService(db).emit(
                resource_type="document",
                resource_id=document_id,
                event_type="document.extraction_review_required",
                organization_id=getattr(document, "organization_id", None),
                project_id=getattr(document, "project_id", None),
                # Page numbers only: never page text.
                metadata={
                    "job_id": job_id,
                    "unresolved_pages": unresolved,
                    "quality_review_pages": quality,
                },
            )
        except Exception:
            logger.debug("Failed to emit review-required audit for %s", document_id, exc_info=True)

    async def _mark_stored_only(self, job_id: str, document_id: str) -> None:
        """Terminal, non-success: stored deliberately, never extracted."""
        db = await self._get_db()
        now = datetime.utcnow()
        await db.document_processing_jobs.update_one(
            {"_id": job_id},
            {
                "$set": {
                    "status": ProcessingState.STORED_ONLY.value,
                    "stage": ProcessingState.STORED_ONLY.value,
                    "completed_at": now,
                    "updated_at": now,
                    "error": None,
                }
            },
        )
        await db.documents.update_one(
            {"_id": self._validate_document_id(document_id)},
            {
                "$set": {
                    "processing_status": ProcessingState.STORED_ONLY.value,
                    "processing_job_id": job_id,
                    "processing_error": None,
                    "updatedAt": now,
                }
            },
        )
        logger.info(
            "[document_pipeline] Document %s stored without extraction", document_id
        )

    async def _unfinished_indexing(
        self, db: Any, job: Dict[str, Any], document_id: str
    ) -> Dict[str, str]:
        """The downstream stages this run recorded as not finished.

        Read from what the run itself wrote: the embedding failure kept in the
        job's ``metadata.partial_failures``, and the document's
        ``vector_sync_status`` row. Empty means indexing finished, or was not
        required (switched off, nothing to index, a confirmed duplicate).
        """
        stages: Dict[str, str] = {}
        partial = (job.get("metadata") or {}).get("partial_failures") or {}
        if isinstance(partial, dict) and partial.get("embeddings"):
            stages["embeddings"] = "failed"

        collection = getattr(db, "vector_sync_status", None)
        if collection is None:
            return stages
        try:
            row = await collection.find_one({"document_id": str(document_id)})
            sync_status = str((row or {}).get("sync_status") or "")
            if sync_status == "deferred":
                stored = await db.documents.find_one(
                    {"_id": self._validate_document_id(document_id)},
                    {"duplicate_status": 1},
                )
                # A confirmed duplicate is never indexed: deferred is final.
                if (stored or {}).get("duplicate_status") == CLASSIFICATION_DUPLICATE:
                    sync_status = ""
        except Exception:
            logger.warning(
                "[document_pipeline] Could not read the vector sync outcome for %s",
                document_id,
                exc_info=True,
            )
            sync_status = "unknown"
        if sync_status in _UNFINISHED_VECTOR_SYNC:
            stages["vector_sync"] = sync_status
        return stages

    async def _mark_indexing_incomplete(
        self, job_id: str, document_id: str, stages: Dict[str, str]
    ) -> None:
        """Terminal, non-success: text extracted, indexing did not finish.

        ``partially_processed`` is the existing state for "usable extraction,
        required processing incomplete". It is deliberately not human review:
        nothing was judged wrong with the content, so the document stays
        consumable and no earlier publication is retracted. The job is not
        retried, because a retry would re-run the whole extraction.
        """
        db = await self._get_db()
        now = datetime.utcnow()
        detail = "; ".join(f"{stage}: {outcome}" for stage, outcome in sorted(stages.items()))
        error = {
            "message": (
                f"Text was extracted, but indexing did not finish ({detail}). "
                "Reprocess the document once the cause is fixed."
            ),
            "stages": dict(stages),
            "timestamp": now,
            "terminal": True,
        }
        await db.document_processing_jobs.update_one(
            {"_id": job_id},
            {
                "$set": {
                    "status": ProcessingState.PARTIALLY_PROCESSED.value,
                    "stage": "indexing_incomplete",
                    "completed_at": now,
                    "updated_at": now,
                    "error": error,
                }
            },
        )
        await db.documents.update_one(
            {"_id": self._validate_document_id(document_id)},
            {
                "$set": {
                    "processing_status": ProcessingState.PARTIALLY_PROCESSED.value,
                    "processing_job_id": job_id,
                    "processing_error": error,
                    "updatedAt": now,
                }
            },
        )
        logger.warning(
            "[document_pipeline] Document %s extracted but indexing incomplete: %s",
            document_id,
            detail,
        )

    async def _checkpoint_extraction_attempt(
        self,
        db: Any,
        job_id: Optional[str],
        job_record: Dict[str, Any],
        result: Any,
    ) -> None:
        """Persist what this extraction attempt resolved and what it still owes.

        Written before the job's terminal status is decided, so a crash between
        the two leaves the checkpoint authoritative and the job reclaimable -
        the resumed attempt re-runs only the remaining pages into the same
        extraction run.
        """
        if not job_id or db is None:
            return

        # An archive is stored deliberately without extraction. Record that as
        # its own terminal state so nothing later reads it as a completion.
        if getattr(result, "processing_state", None) == ProcessingState.STORED_ONLY.value:
            try:
                await db.document_processing_jobs.update_one(
                    {"_id": job_id},
                    {
                        "$set": {
                            "processing_state": ProcessingState.STORED_ONLY.value,
                            "updated_at": datetime.utcnow(),
                        }
                    },
                )
            except Exception:
                logger.exception(
                    "Unable to persist stored-only state for job %s", job_id
                )
            return

        # A processor-declared terminal review state, such as an extraction run
        # whose page evidence contradicts this job's checkpoint. Recorded with
        # the pages it could not account for, and deliberately not retried:
        # every further attempt would reach the same contradiction.
        if (
            getattr(result, "processing_state", None)
            == ProcessingState.HUMAN_REVIEW_REQUIRED.value
        ):
            try:
                await db.document_processing_jobs.update_one(
                    {"_id": job_id},
                    {
                        "$set": {
                            "processing_state": (
                                ProcessingState.HUMAN_REVIEW_REQUIRED.value
                            ),
                            "remaining_page_numbers": list(
                                getattr(result, "pages_human_review", []) or []
                            ),
                            "updated_at": datetime.utcnow(),
                        }
                    },
                )
            except Exception:
                logger.exception(
                    "Unable to persist human-review state for job %s", job_id
                )
            return

        extraction = getattr(result, "extraction_result", None)
        if extraction is None:
            return

        attempts = int(job_record.get("attempts") or 0)
        max_attempts = int(job_record.get("max_attempts") or 3)
        outcome = build_attempt_outcome(
            extraction,
            prior_page_attempts=job_record.get("page_attempts") or {},
            attempts_exhausted=attempts >= max_attempts,
        )

        checkpoint = outcome.to_checkpoint()
        checkpoint["updated_at"] = datetime.utcnow()
        try:
            await db.document_processing_jobs.update_one(
                {"_id": job_id}, {"$set": checkpoint}
            )
        except Exception:
            logger.exception(
                "Unable to persist extraction checkpoint for job %s", job_id
            )

    async def _mark_processing_failure(self, job: Dict[str, Any], message: str) -> None:
        db = await self._get_db()
        now = datetime.utcnow()
        attempts = int(job.get("attempts") or 0)
        max_attempts = int(job.get("max_attempts") or 3)
        terminal = attempts >= max_attempts
        status_value = "dead_lettered" if terminal else "retrying"
        error = {
            "message": message,
            "timestamp": now,
            "attempts": attempts,
            "terminal": terminal,
        }
        update: Dict[str, Any] = {
            "$set": {
                "status": status_value,
                "stage": "failed",
                "error": error,
                "updated_at": now,
            }
        }
        if not terminal:
            update["$set"]["run_after"] = (now + timedelta(seconds=min(300, 30 * max(1, attempts)))).replace(microsecond=0)
        await db.document_processing_jobs.update_one({"_id": job["_id"]}, update)
        await db.documents.update_one(
            {"_id": self._validate_document_id(str(job["document_id"]))},
            {
                "$set": {
                    "processing_status": "failed" if terminal else "retrying",
                    "processing_error": error,
                    "updatedAt": now,
                }
            },
        )
        try:
            from .document_audit_service import DocumentAuditService
            from .observability import observability_registry

            await DocumentAuditService().emit(
                resource_type="document",
                resource_id=str(job["document_id"]),
                event_type="document.processing_failed",
                organization_id=job.get("organization_id"),
                project_id=job.get("project_id"),
                metadata={"job_id": job.get("_id"), "terminal": terminal, "message": message},
            )
            await observability_registry.record_domain_event(
                resource_type="document",
                event_type="processing_failed" if terminal else "processing_retrying",
            )
        except Exception:
            logger.debug("Failed to emit processing failure audit for %s", job.get("document_id"), exc_info=True)

    async def is_governed_contract(self, document_id: str) -> bool:
        """True for a contract source: a contract upload, or a document a
        Contract Master instrument names (``services.contract_source``)."""
        from .contract_source import is_contract_source
        from .publication_policy import resolve_canonical_document

        db = await self._get_db()
        document = await resolve_canonical_document(db, document_id)
        return await is_contract_source(db, document_id, document)

    async def process_document_async(
        self,
        document_id: str,
        file_path: str,
        *,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
        upload_type: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> bool:
        """Background worker entrypoint for OCR/metadata processing."""

        logger.info("Processing document %s asynchronously", document_id)
        logger.info(
            "[document_pipeline] Starting asynchronous pipeline for %s (file=%s)",
            document_id,
            file_path,
        )
        metadata = None
        metadata_source: Optional[str] = None
        metadata_references: List[Dict[str, Any]] = []
        references_authoritative = False
        # The extraction result as published to graph/evidence stores: the
        # parsed metadata with human-edited and kept stored values put back.
        publication_metadata: Any = None
        derived_publication_authorized = False
        initial_publication_source: Optional[Dict[str, Any]] = None
        initial_publication_authorized = False
        db: Optional[Database] = None
        doc_oid: Optional[ObjectId] = None
        status_before_run: Optional[str] = None
        run_marker_job_id: Optional[str] = None
        try:
            db = await self._get_db()
            doc_oid = self._validate_document_id(document_id)
            stored = await db.documents.find_one({"_id": doc_oid})
            if not stored:
                logger.warning("Document %s not found for processing", document_id)
                return False
            from .publication_policy import held_by_contract_extraction

            if held_by_contract_extraction(stored):
                # The general pipeline would write `processing` and then a
                # settled state over the hold, making a contract with unread
                # pages consumable. Only the contract path's own extraction may
                # lift that hold. Nothing is written here, deliberately.
                logger.warning(
                    "Document %s is held by contract extraction; the general "
                    "pipeline will not reprocess it",
                    document_id,
                )
                return False
            from .contract_source import is_contract_source

            if await is_contract_source(db, document_id, stored):
                # The general pipeline would replace the clause rows evidence
                # reads with token chunks - while the instrument stays CURRENT
                # (evidence answering empty from a "current" projection), or,
                # before promotion, deleting the clause points and their page
                # provenance. A contract is re-read by the contract reindex,
                # whose completion re-opens the reprojection.
                logger.warning(
                    "Document %s is a contract source; the general pipeline will "
                    "not reprocess it",
                    document_id,
                )
                return False
            if stored.get("lifecycle_state") == "deleted":
                now = datetime.utcnow()
                message = "Document is soft-deleted; skipping processing"
                logger.info("%s: %s", message, document_id)
                if job_id:
                    await db.document_processing_jobs.update_one(
                        {"_id": job_id},
                        {
                            "$set": {
                                "status": "dead_lettered",
                                "stage": "skipped_deleted_document",
                                "error": {
                                    "message": message,
                                    "timestamp": now,
                                    "terminal": True,
                                },
                                "updated_at": now,
                            }
                        },
                    )
                await db.documents.update_one(
                    {"_id": doc_oid},
                    {
                        "$set": {
                            "processing_status": "skipped",
                            "processing_error": {
                                "message": message,
                                "timestamp": now,
                                "terminal": True,
                            },
                            "updatedAt": now,
                        }
                    },
                )
                return False

            from .publication_policy import is_consumable

            initial_publication_source = stored
            initial_publication_authorized = is_consumable(stored)

            document = Document(**stored)
            org_id = organization_id or document.organization_id
            proj_id = project_id or document.project_id
            upload = upload_type or document.uploadType
            # Stage-1 flagged this upload as a possible duplicate (same letter
            # number, different file). OCR/metadata extraction proceeds, but
            # vectors, reference links, graph nodes, and publication are all
            # deferred until the stage-2 classification below clears it.
            duplicate_pending = (stored.get("duplicate_status") == "pending")
            logger.info(
                "[document_pipeline] Loaded document metadata for %s (org=%s, project=%s, upload_type=%s)",
                document_id,
                org_id,
                proj_id,
                upload,
            )
            now = datetime.utcnow()
            # Handed back if the document turns out to be a contract source by
            # the time this run would write its verdict (no-job path only; a
            # job hands back what it recorded at claim).
            status_before_run = getattr(document, "processing_status", None)
            run_marker_job_id = job_id or getattr(document, "processing_job_id", None)
            await db.documents.update_one(
                {"_id": doc_oid},
                {
                    "$set": {
                        "processing_status": "processing",
                        "processing_job_id": run_marker_job_id,
                        "updatedAt": now,
                    }
                },
            )
            if job_id:
                await db.document_processing_jobs.update_one(
                    {"_id": job_id},
                    {"$set": {"stage": "materializing", "updated_at": now}},
                )

            local_path = Path(file_path)
            if not local_path.exists():
                s3_key = getattr(document, "filepath_s3", None) or file_path
                if s3_key:
                    try:
                        from .s3_service import S3Service

                        s3 = S3Service()
                        data = await s3.download_bytes(s3_key)
                        temp_dir = Path(tempfile.gettempdir()) / "document_processing"
                        temp_dir.mkdir(parents=True, exist_ok=True)
                        fallback_name = document.filename or Path(s3_key).name or f"{document_id}.bin"
                        local_path = temp_dir / fallback_name
                        local_path.write_bytes(data)
                        file_path = str(local_path)
                    except Exception as exc:
                        logger.error("Failed to download document %s from S3: %s", document_id, exc)
                        raise DocumentProcessorError(f"File unavailable for processing: {exc}") from exc
            else:
                file_path = str(local_path)

            processor = create_document_processor()
            try:
                if job_id:
                    await db.document_processing_jobs.update_one(
                        {"_id": job_id},
                        {"$set": {"stage": "extracting", "updated_at": datetime.utcnow()}},
                    )
                logger.info(
                    "[document_pipeline] Submitting document %s to processor (path_structure=%s)",
                    document_id,
                    f"{org_id}/{proj_id}",
                )
                job_record = (
                    await db.document_processing_jobs.find_one({"_id": job_id})
                    if job_id
                    else None
                ) or {}
                # Only re-run the pages this job still owes. On the first
                # attempt this is empty, meaning "decide per page as usual".
                remaining_pages = list(job_record.get("remaining_page_numbers") or [])

                result = await processor.process_document(
                    pdf_path=file_path,
                    path_structure=f"{org_id}/{proj_id}",
                    upload_type=upload,
                    document_id=document_id,
                    skip_embeddings=duplicate_pending,
                    organization_id=org_id,
                    project_id=proj_id,
                    # Stable across retries of the same job, so a resumed
                    # attempt upserts into the same extraction run rather than
                    # starting a fresh one and orphaning the earlier pages.
                    extraction_run_id=str(job_id) if job_id else None,
                    retry_pages=remaining_pages or None,
                    source_mime=(
                        job_record.get("source_mime")
                        or getattr(document, "filetype", None)
                    ),
                    # Routing boundary: the job's persisted version decides the
                    # extractor, never current configuration.
                    pipeline_version=pipeline_version_of(job_record),
                )
                await self._checkpoint_extraction_attempt(
                    db, job_id, job_record, result
                )
            except DocumentProcessorError as exc:
                logger.error("Document processor failed for %s: %s", document_id, exc)
                result = None

            update_fields: Dict[str, Any] = {"updatedAt": datetime.utcnow()}

            if not result:
                update_fields["processing_error"] = {
                    "message": "Document processing failed",
                    "timestamp": datetime.utcnow(),
                }
            elif getattr(result, "success", False):
                metadata_source = getattr(result, "metadata_source", None) or "legacy_regex"
                logger.info(
                    "Document %s metadata extracted using %s parser",
                    document_id,
                    metadata_source,
                )
                logger.info(
                    "[document_pipeline] Metadata extraction finished for %s using %s parser",
                    document_id,
                    metadata_source,
                )
                metadata = getattr(result, "metadata", None)
                processing_child = is_child_document(stored)
                if processing_child:
                    # Phase 8 P0: a child is never a letter. Strip the extracted
                    # letter number before anything below can persist or publish
                    # it, and reset any identity a row picked up earlier.
                    metadata = without_letter_identity(metadata)
                    update_fields["letterNo"] = None
                    update_fields["letterNoNormalized"] = None
                update_fields["ocrEnabled"] = True
                # `success` means extraction ran; `publishable` means the gate
                # raised no unresolved blocking finding. Writing the settled
                # state on `success` alone marked a blocked document
                # `metadata_extracted` - a consumable state - and, on the
                # no-job path below, nothing ever corrected it.
                #
                # That path is reachable: POST /documents/{id}/process and the
                # internal variant call process_document_async without a
                # job_id, and _checkpoint_extraction_attempt returns early
                # without one, so _mark_human_review never runs. The document
                # stayed draftable forever.
                if getattr(result, "publishable", True):
                    update_fields["processing_status"] = "metadata_extracted"
                else:
                    update_fields["processing_status"] = (
                        ProcessingState.HUMAN_REVIEW_REQUIRED.value
                    )
                    update_fields["processing_error"] = {
                        "message": (
                            f"{len(getattr(result, 'pages_human_review', []) or [])} "
                            "page(s) need review; publication withheld"
                        ),
                        "pages": list(getattr(result, "pages_human_review", []) or []),
                        "timestamp": datetime.utcnow(),
                        "terminal": True,
                    }
                    logger.warning(
                        "[document_pipeline] %s extracted but not publishable; "
                        "marking human_review_required",
                        document_id,
                    )
                update_fields["metadata_source"] = metadata_source
                update_fields["processing_metadata"] = {
                    "processed_at": datetime.utcnow(),
                    "processing_time": getattr(result, "processing_time", None),
                    "chunks_created": getattr(result, "chunks_created", None),
                    "metadata_source": metadata_source,
                    # Which pipeline produced this text, and how each page was
                    # read. A canary is audited from these; without them an OCR
                    # failure and a native page look the same on the record.
                    "pipeline_version": getattr(result, "pipeline_version", None),
                    "page_extraction": _page_extraction_record(result),
                }
                partial_failures = getattr(result, "partial_failures", None) or {}
                if partial_failures:
                    update_fields["processing_metadata"]["partial_failures"] = partial_failures

            if metadata:
                metadata_quality = assess_metadata_quality(
                    metadata,
                    metadata_source=metadata_source,
                    partial_failures=getattr(result, "partial_failures", None),
                )
                references_authoritative = metadata_quality["references_authoritative"]
                update_fields["metadata_quality"] = metadata_quality
                if metadata_quality["degraded"]:
                    logger.warning(
                        "[document_pipeline] Metadata for %s is degraded (%s); "
                        "existing reference links are kept unless references were authoritative",
                        document_id,
                        ", ".join(metadata_quality["warnings"]),
                    )
                    processing_metadata = update_fields.get("processing_metadata")
                    if isinstance(processing_metadata, dict):
                        processing_metadata.setdefault("partial_failures", {})["metadata_parse"] = {
                            "status": metadata_quality["status"],
                            "warnings": metadata_quality["warnings"],
                            "field_failures": metadata_quality["field_failures"],
                        }
                if getattr(metadata, "summary", None):
                    update_fields["summary"] = metadata.summary
                if getattr(metadata, "keywords", None):
                    update_fields["keywords"] = metadata.keywords
                if getattr(metadata, "contractual_clauses", None):
                    update_fields["contractual_clauses"] = metadata.contractual_clauses
                metadata_reference_values = getattr(metadata, "references", None)
                if metadata_reference_values is not None:
                    normalized_refs = self._normalize_metadata_references(
                        metadata_reference_values
                    )
                    # A degraded extraction's references are "unknown", not
                    # "cites nothing": the stored list and links stay as-is.
                    if references_authoritative:
                        update_fields["reference"] = normalized_refs
                        metadata_references = normalized_refs
                # Source text when it was complete, the report's Item 25 only
                # as the fallback - one rule shared with DatabaseService.
                update_fields.update(full_text_updates(metadata))
                if getattr(metadata, "subject", None):
                    update_fields["subject"] = metadata.subject
                if getattr(metadata, "letter_no", None) and not processing_child:
                    update_fields["letterNo"] = metadata.letter_no
                    update_fields["letterNoNormalized"] = normalize_letter_code(str(metadata.letter_no))
                if getattr(metadata, "from_company", None):
                    update_fields["from"] = metadata.from_company
                if getattr(metadata, "to_company", None):
                    update_fields["to"] = metadata.to_company
                if getattr(metadata, "date", None):
                    try:
                        update_fields["date"] = parse_date_safely(metadata.date)
                    except Exception:
                        logger.debug("Unable to parse metadata date for %s", document_id)
                update_fields.update(extracted_metadata_updates(metadata))
                # Re-read: OCR and LLM work takes minutes, and a person may have
                # edited the document meanwhile. Protection must see that edit.
                current_stored = await db.documents.find_one({"_id": doc_oid}) or stored
                kept_keys: List[str] = []
                merge_degraded_snapshot(update_fields, current_stored, metadata_quality)
                kept_human_fields = protect_human_edited_fields(
                    update_fields, current_stored, dropped_keys=kept_keys
                )
                kept_on_degraded = keep_stored_values_on_degraded_source(
                    update_fields, current_stored, metadata_quality, dropped_keys=kept_keys
                )
                publication_metadata = metadata_for_publication(
                    metadata, current_stored, kept_keys
                )
                if kept_human_fields or kept_on_degraded:
                    logger.info(
                        "[document_pipeline] Kept stored values for %s: human-edited=%s, "
                        "degraded-source=%s",
                        document_id,
                        ", ".join(kept_human_fields) or "-",
                        ", ".join(kept_on_degraded) or "-",
                    )

                graph_document_payload = document.model_dump(by_alias=True)
                graph_document_payload.update(update_fields)
                # The second publication boundary. The processor already
                # decided publishability from the quality outcome; this honours
                # the same decision rather than re-deriving it, so a page the
                # gate failed cannot be graph-published while its review flag
                # is still being written.
                publishable = getattr(result, "publishable", True)
                if not publishable:
                    logger.warning(
                        "[document_pipeline] Withholding graph publication for %s: "
                        "unresolved extraction-quality findings",
                        document_id,
                    )
                if (
                    not duplicate_pending
                    and publishable
                    and initial_publication_authorized
                ):
                    derived_publication_authorized = (
                        await self._publish_graph_and_evidence_from_current(
                            document_id=document_id,
                            extracted_payload=graph_document_payload,
                            metadata=publication_metadata or metadata,
                            metadata_source=metadata_source,
                            upload_type=upload,
                        )
                    )

                if getattr(result, "processed_path", None):
                    update_fields["processed_path"] = result.processed_path
                update_fields["processing_error"] = None
            else:
                update_fields["processing_error"] = {
                    "message": getattr(result, "error", "Document processing failed"),
                    "timestamp": datetime.utcnow(),
                    "pipeline_version": getattr(result, "pipeline_version", None),
                }

            if metadata is not None and publishable and not derived_publication_authorized:
                # A terminal authority decision may have arrived after the
                # extractor's earlier snapshot.  Do not overwrite that current
                # decision with the stale successful-run status, or the later
                # reference/Falkor refresh would re-authorize the blocked source.
                from .publication_policy import is_consumable, resolve_canonical_document

                current = await resolve_canonical_document(db, document_id)
                authority_source = (
                    current
                    if current is not None and not is_consumable(current)
                    else initial_publication_source
                    if initial_publication_source is not None
                    and not initial_publication_authorized
                    else None
                )
                if authority_source is not None:
                    for field in (
                        "processing_status",
                        "duplicate_status",
                        "lifecycle_state",
                        "processing_error",
                    ):
                        if field in authority_source:
                            update_fields[field] = authority_source[field]
                        else:
                            update_fields.pop(field, None)

            if await self._verdict_withheld_for_contract_source(
                db, document_id, doc_oid, job_id, run_marker_job_id, status_before_run
            ):
                return False
            await db.documents.update_one({"_id": doc_oid}, {"$set": update_fields})
            logger.info("[document_pipeline] Database record updated for %s", document_id)
            # The sender and recipient just read are matched to the project's
            # contractual parties. The text stays as read; the match is stored
            # beside it. Does nothing for a project with no registered party.
            await self._identify_contractual_parties(db, document_id)
            if job_id:
                await db.document_processing_jobs.update_one(
                    {"_id": job_id},
                    {
                        "$set": {
                            "stage": "metadata_updated" if metadata else "failed",
                            "metadata": {
                                "metadata_source": metadata_source,
                                "chunks_created": getattr(result, "chunks_created", None) if result else None,
                                "partial_failures": getattr(result, "partial_failures", None) if result else None,
                            },
                            "updated_at": datetime.utcnow(),
                        }
                    },
                )

            if metadata is not None and duplicate_pending:
                # STAGE 2: compare the extracted metadata/content with the
                # existing candidate and classify duplicate/revision/separate.
                if job_id:
                    await db.document_processing_jobs.update_one(
                        {"_id": job_id},
                        {"$set": {"stage": "duplicate_classification", "updated_at": datetime.utcnow()}},
                    )
                review = await self.duplicate_detection.classify_pending_document(document_id)
                if review.get("classification") == CLASSIFICATION_DUPLICATE:
                    # Confirmed duplicate: quarantined (not published) with no
                    # vectors, reference links, backlinks, or graph nodes. The
                    # classification itself emitted the audit record.
                    logger.info(
                        "Document %s classified as duplicate of %s; downstream artifacts skipped",
                        document_id,
                        review.get("existing_document_id"),
                    )
                    if job_id:
                        await db.document_processing_jobs.update_one(
                            {"_id": job_id},
                            {"$set": {"stage": "duplicate_detected", "updated_at": datetime.utcnow()}},
                        )
                    return bool(result and getattr(result, "success", False) and metadata)

                # Revision or separate document: released. Create everything
                # that was deferred while the duplicate check was pending.
                try:
                    await processor.database_service.create_embeddings_for_document(document_id)
                except Exception:
                    logger.exception("Deferred embedding creation failed for %s", document_id)
                if metadata:
                    derived_publication_authorized = (
                        await self._publish_graph_and_evidence_from_current(
                            document_id=document_id,
                            extracted_payload=graph_document_payload,
                            metadata=publication_metadata or metadata,
                            metadata_source=metadata_source,
                            upload_type=upload,
                        )
                    )

            if metadata is not None and derived_publication_authorized:
                try:
                    if job_id:
                        await db.document_processing_jobs.update_one(
                            {"_id": job_id},
                            {"$set": {"stage": "syncing_references", "updated_at": datetime.utcnow()}},
                        )
                    if references_authoritative:
                        # Bucket-replace: only an authoritative result may
                        # remove or clear existing parser links.
                        await self.reference_sync_service.sync_bidirectional(
                            document_id=document_id,
                            references=metadata_references,
                            source="parser",
                            default_link_type="indirect",
                            clear_existing=True,
                        )
                    else:
                        logger.warning(
                            "[document_pipeline] Reference extraction for %s was not "
                            "authoritative; existing reference links kept",
                            document_id,
                        )
                except ReferenceSyncError as exc:
                    raise DocumentProcessingError(
                        "Metadata was saved, but the extracted references could not be linked. "
                        "Please retry document processing."
                    ) from exc
                except Exception as exc:
                    logger.exception(
                        "Unexpected error while synchronising references for %s",
                        document_id,
                    )
                    raise DocumentProcessingError(
                        "Metadata was saved, but reference linking failed unexpectedly. "
                        "Please retry document processing."
                    ) from exc

                if job_id:
                    await db.document_processing_jobs.update_one(
                        {"_id": job_id},
                        {"$set": {"stage": "syncing_falkor", "updated_at": datetime.utcnow()}},
                    )
                await self._sync_current_document_to_falkor(
                    document_id,
                    metadata=publication_metadata or metadata,
                    upload_type=upload,
                    raise_on_error=True,
                )
            if metadata is not None:
                await self._generate_grounded_summary(db, document_id)
            return bool(result and getattr(result, "success", False) and metadata)
        except Exception as exc:
            logger.exception("Unexpected error while processing document %s", document_id)
            error = {
                "message": str(exc) or "Document processing failed",
                "timestamp": datetime.utcnow(),
            }
            try:
                if (
                    db is not None
                    and doc_oid is not None
                    and not await self._verdict_withheld_for_contract_source(
                        db,
                        document_id,
                        doc_oid,
                        job_id,
                        run_marker_job_id,
                        status_before_run,
                    )
                ):
                    await db.documents.update_one(
                        {"_id": doc_oid},
                        {
                            "$set": {
                                "processing_status": "failed",
                                "processing_error": error,
                                "updatedAt": datetime.utcnow(),
                            }
                        },
                    )
                if job_id and db is not None:
                    await db.document_processing_jobs.update_one(
                        {"_id": job_id},
                        {
                            "$set": {
                                "stage": "failed",
                                "error": error,
                                "updated_at": datetime.utcnow(),
                            }
                        },
                    )
            except Exception:
                logger.exception(
                    "Unable to persist processing failure for document %s",
                    document_id,
                )
            return False

    async def list_enclosures(self, document_id: str) -> List[Enclosure]:
        document = await self.get_document(document_id)
        if not document:
            raise DocumentNotFoundError("Document not found")
        return list(document.enclosures or [])

    async def remove_enclosure(self, document_id: str, enclosure_id: str) -> bool:
        db = await self._get_db()
        document = await self.get_document(document_id)
        if not document:
            raise DocumentNotFoundError("Document not found")

        if not any(enc.id == enclosure_id for enc in document.enclosures or []):
            raise DocumentServiceError("Enclosure not found")

        # Edit the raw array in place. `Enclosure` omits the storage fields
        # (`file_object_id`, `storage_key`, `storage_locations`), so rewriting
        # the array from model dumps stripped them from every other entry.
        await db.documents.update_one(
            {"_id": self._validate_document_id(document_id)},
            {
                "$pull": {"enclosures": {"id": enclosure_id}},
                "$set": {"updatedAt": datetime.utcnow()},
            },
        )
        return True

    async def list_references(
        self,
        document_id: str,
    ) -> Dict[str, Any]:
        document = await self.get_document(document_id)
        if not document:
            raise DocumentNotFoundError("Document not found")

        db = await self._get_db()
        parsed_references: List[Dict[str, Any]] = []
        raw_parsed = getattr(document, "reference", None)
        seen_parsed: Set[Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]] = set()

        try:
            if isinstance(raw_parsed, list):
                items = list(raw_parsed)
            elif isinstance(raw_parsed, str):
                items = [p.strip() for p in raw_parsed.splitlines() if p and p.strip()]
            else:
                items = []

            for item in items:
                entry = self._coerce_reference_entry(item)
                if not entry:
                    continue
                key = (
                    entry.get("letterNo"),
                    entry.get("date"),
                    entry.get("text"),
                    entry.get("raw"),
                )
                if key in seen_parsed:
                    continue
                seen_parsed.add(key)
                parsed_references.append(entry)
        except Exception:
            parsed_references = []

        linked: List[Dict[str, Any]] = []
        seen_linked_ids: Set[str] = set()

        for ref in document.references or []:
            ref_key = str(ref.documentId or "")
            if ref_key and ref_key in seen_linked_ids:
                continue
            if ref_key:
                seen_linked_ids.add(ref_key)
            target_data: Optional[Dict[str, Any]] = None
            try:
                target_oid = self._validate_document_id(ref.documentId)
                target_data = await db.documents.find_one({"_id": target_oid})
            except InvalidDocumentIdError:
                target_data = await db.documents.find_one({"_id": ref.documentId})

            entry = {
                "id": ref.documentId,
                "documentId": ref.documentId,
                "linkType": ref.linkType,
                "description": ref.description,
                "linkedAt": ref.linkedAt.isoformat() if ref.linkedAt else None,
            }

            if target_data:
                try:
                    target_doc = Document(**target_data)
                    entry.update(
                        {
                            "letterNo": target_doc.letterNo,
                            "title": target_doc.subject,
                            "date": target_doc.date.isoformat() if target_doc.date else None,
                        }
                    )
                except Exception:
                    entry.update(
                        {
                            "letterNo": target_data.get("letterNo"),
                            "title": target_data.get("subject"),
                            "date": target_data.get("date"),
                        }
                    )

            linked.append(entry)

        return {"parsed": parsed_references, "linked": linked}

    async def add_reference(
        self,
        document_id: str,
        payload: ReferenceCreate,
        current_user: Any = None,
    ) -> Document:
        document = await self.get_document(document_id)
        if not document:
            raise DocumentNotFoundError("Document not found")

        target = await self.get_document(payload.referenced_document_id)
        if not target:
            raise DocumentNotFoundError("Referenced document not found")

        if document.id == target.id:
            raise DocumentServiceError("Document cannot reference itself")

        linked_by = getattr(current_user, "id", None) or getattr(
            current_user, "email", "system"
        )
        linked_at = datetime.utcnow()

        reference_payload = {
            "documentId": target.id,
            "letterNo": target.letterNo,
            "linkType": payload.link_type,
            "description": payload.description,
            "linkedAt": linked_at,
            "linkedBy": linked_by,
            "source": "manual",
        }

        manual_payloads: List[Dict[str, Any]] = []
        for ref in document.references or []:
            source_label = (ref.source or "").lower()
            if source_label not in ("", "manual"):
                continue
            if ref.documentId == target.id:
                continue
            manual_payloads.append(ref.model_dump(by_alias=True, exclude_none=True))
        manual_payloads.append(reference_payload)

        try:
            await self.reference_sync_service.sync_bidirectional(
                document_id=document_id,
                references=manual_payloads,
                source="manual",
                default_link_type=payload.link_type or "direct",
            )
        except ReferenceSyncError as exc:
            logger.error(
                "Reference sync failed for manual link %s -> %s: %s",
                document_id,
                payload.referenced_document_id,
                exc,
            )
            raise DocumentServiceError(str(exc)) from exc
        except Exception as exc:
            logger.exception(
                "Unexpected error while syncing manual reference %s -> %s",
                document_id,
                payload.referenced_document_id,
            )
            raise DocumentServiceError(
                f"Manual reference addition failed: {exc}"
            ) from exc

        updated = await self.get_document(document_id)
        if not updated or not any(ref.documentId == target.id for ref in updated.references or []):
            raise DocumentServiceError("Unable to resolve referenced document")

        await self._sync_current_document_to_falkor(document_id)
        return updated

    async def remove_reference(
        self,
        document_id: str,
        reference_document_id: str,
    ) -> Document:
        db = await self._get_db()
        document = await self.get_document(document_id)
        if not document:
            raise DocumentNotFoundError("Document not found")

        references = [
            ref
            for ref in document.references or []
            if not (
                ref.documentId == reference_document_id
                and (ref.source or "").lower() in ("", "manual")
            )
        ]
        if len(references) == len(document.references or []):
            raise DocumentServiceError("Reference not found")

        await db.documents.update_one(
            {"_id": self._validate_document_id(document_id)},
            {
                "$set": {
                    "references": [ref.model_dump(by_alias=True) for ref in references],
                    "updatedAt": datetime.utcnow(),
                }
            },
        )

        target = await self.get_document(reference_document_id)
        if target:
            remaining = [
                ref
                for ref in target.referencedBy or []
                if not (
                    ref.documentId == document.id
                    and (ref.source or "").lower() in ("", "manual")
                )
            ]
            await db.documents.update_one(
                {"_id": self._validate_document_id(target.id)},
                {
                    "$set": {
                        "referencedBy": [
                            ref.model_dump(by_alias=True) for ref in remaining
                        ],
                        "updatedAt": datetime.utcnow(),
                    }
                },
            )

        updated = await self.get_document(document_id)
        await self._sync_current_document_to_falkor(document_id)
        return updated

    async def list_linked_documents(self, document_id: str) -> List[Dict[str, Any]]:
        references = await self.list_references(document_id)
        return list(references.get("linked", []))

    def _id_match_query(self, document_ids: List[str]) -> Optional[Dict[str, Any]]:
        """Build the `_id` clause for a list of identifiers, or None if empty.

        Mongo stores document ids in two shapes here, so both are matched. Kept
        as one helper because the scoped and unscoped readers must agree on
        which rows an id list means; two copies would drift.
        """
        normalized_ids: List[ObjectId] = []
        string_ids: List[str] = []
        for raw_id in document_ids or []:
            if not raw_id:
                continue
            try:
                normalized_ids.append(self._validate_document_id(str(raw_id)))
            except InvalidDocumentIdError:
                string_ids.append(str(raw_id))

        filters: List[Dict[str, Any]] = []
        if normalized_ids:
            filters.append({"_id": {"$in": normalized_ids}})
        if string_ids:
            filters.append({"_id": {"$in": string_ids}})

        if not filters:
            return None
        return {"$or": filters} if len(filters) > 1 else filters[0]

    def _actor_scope_filter(
        self,
        current_user: Any,
        *,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Canonical row visibility for `documents`, or None meaning deny all.

        Authority comes from the ACTOR's entitlement through
        `core.security.build_scope_query`, the single row-visibility primitive.
        `organization_id` / `project_id` are narrowing INSIDE that entitlement -
        a value outside it denies every row - and are never the authority
        source. No role name is read here.
        """
        if current_user is None:
            return None

        from ..core.security import build_scope_query

        return build_scope_query(
            current_user,
            organization_id=organization_id,
            project_id=project_id,
        )

    async def _authorized_documents(
        self,
        match: Dict[str, Any],
        current_user: Any,
        *,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
        sort_field: Optional[str] = None,
        sort_direction: int = -1,
        limit: Optional[int] = None,
    ) -> List[Document]:
        """Rows matching `match` that the actor may see AND may consume.

        Two INDEPENDENT gates, neither a substitute for the other:

        * scope - canonical entitlement, applied in the query itself;
        * publication authority - canonical `is_consumable`, applied to the raw
          Mongo row before anything is parsed or serialized.

        `is_consumable` reads the CANONICAL `documents` row here, so it is the
        correct positive primitive; `resolve_document_authority` exists for
        derived records that carry only a `document_id` and would otherwise
        make the guard vacuous.

        Filtering happens before serialization, deliberately. Stripping fields
        from an unauthorised row still discloses its id, filename and
        existence.
        """
        from .publication_policy import is_consumable

        scope = self._actor_scope_filter(
            current_user,
            organization_id=organization_id,
            project_id=project_id,
        )
        if scope is None:
            return []

        query: Dict[str, Any] = {"$and": [match, scope]} if scope else dict(match)

        db = await self._get_db()
        cursor = db.documents.find(query)
        if sort_field:
            cursor = cursor.sort(sort_field, sort_direction)
        # Over-fetch: the publication gate runs after the query, so a blocked
        # row must not consume one of the caller's slots.
        fetch = None if limit is None else max(limit * 4, limit)
        if fetch is not None:
            cursor = cursor.limit(fetch)
        raw_documents = await cursor.to_list(length=fetch)

        documents: List[Document] = []
        for raw in raw_documents:
            if not is_consumable(raw):
                continue
            try:
                documents.append(Document(**raw))
            except Exception:
                continue
            if limit is not None and len(documents) >= limit:
                break
        return documents

    async def get_documents_by_ids_in_scope(
        self,
        document_ids: List[str],
        current_user: Any,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> List[Document]:
        """`get_documents_by_ids` bounded by actor scope and publication authority.

        A curated id list is not authority: whoever stored it is not
        necessarily the caller reading it, and a document's publication state
        can turn adverse after it was curated. Ids that resolve to no
        authorised row simply vanish - fail closed, no placeholder.
        """
        if not document_ids:
            return []

        id_query = self._id_match_query(document_ids)
        if id_query is None:
            return []

        documents = await self._authorized_documents(
            id_query,
            current_user,
            organization_id=organization_id,
            project_id=project_id,
        )

        by_id: Dict[str, Document] = {str(doc.id): doc for doc in documents}
        ordered: List[Document] = []
        for identifier in document_ids:
            doc = by_id.get(str(identifier))
            if doc:
                ordered.append(doc)
        return ordered

    async def get_documents_by_ids(self, document_ids: List[str]) -> List[Document]:
        """Fetch documents for the provided identifiers preserving the requested order.

        NOT scope-bounded. Callers that serve the result to a human must use
        `get_documents_by_ids_in_scope` instead.
        """
        if not document_ids:
            return []

        db = await self._get_db()
        id_query = self._id_match_query(document_ids)
        if id_query is None:
            return []

        # Exclude soft-deleted rows, for parity with `get_document`. Without
        # this, a stored `context_document_ids` list kept resurrecting deleted
        # documents into downstream consumers long after the deletion cascade
        # purged them.
        query = {"$and": [id_query, {"lifecycle_state": {"$ne": "deleted"}}]}
        cursor = db.documents.find(query)
        raw_documents = await cursor.to_list(length=None)

        by_id: Dict[str, Document] = {}
        for doc_raw in raw_documents:
            try:
                parsed = Document(**doc_raw)
                by_id[str(parsed.id)] = parsed
            except Exception:
                continue

        ordered: List[Document] = []
        for identifier in document_ids:
            doc = by_id.get(str(identifier))
            if doc:
                ordered.append(doc)
        return ordered

    async def list_documents_by_letter_no(
        self,
        letter_no: str,
        current_user: Any,
        limit: int = 10,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> List[Document]:
        """Recent AUTHORISED documents that share the given letter number.

        `letterNo` is a global string. It collides across projects and across
        organisations, so matching it is an association, never tenant
        authority: this used to be `db.documents.find({"letterNo": letter_no})`
        with no actor at all, and a caller authorised for one letter received
        every colliding document in every tenant, summaries included.

        `current_user` therefore carries NO DEFAULT. A generic reader over a
        global key must fail closed by construction rather than by each caller
        remembering to pass a filter.
        """
        if not letter_no:
            return []

        return await self._authorized_documents(
            {"letterNo": letter_no},
            current_user,
            organization_id=organization_id,
            project_id=project_id,
            sort_field="createdAt",
            sort_direction=-1,
            limit=limit,
        )

    # ---------------------------------------------
    # Comments support for documents (used by FE)
    # ---------------------------------------------
    async def get_comments(self, document_id: str) -> List[Dict[str, Any]]:
        """
        Return comments for the given document as a list of dicts:
        [{ id, text, author, createdAt }, ...]
        """
        db = await self._get_db()
        # Validate document exists (raises or returns None)
        doc = await self.get_document(document_id)
        if not doc:
            raise DocumentNotFoundError("Document not found")

        out: List[Dict[str, Any]] = []
        async for c in db.document_comments.find(
            {"document_id": str(document_id)}
        ).sort("createdAt", 1):
            out.append(self._serialize_comment(c))
        return out

    async def add_comment(self, document_id: str, text: str, current_user: Any = None) -> Dict[str, Any]:
        """
        Add a comment to a document. Stores in 'document_comments' collection.
        Returns the inserted comment document.
        """
        if not text or not text.strip():
            raise DocumentServiceError("Comment text is required")

        db = await self._get_db()
        doc = await self.get_document(document_id)
        if not doc:
            raise DocumentNotFoundError("Document not found")

        author_id = getattr(current_user, "id", None) or getattr(current_user, "_id", None)
        author_email = getattr(current_user, "email", None)
        author_name = (
            getattr(current_user, "full_name", None)
            or getattr(current_user, "username", None)
            or getattr(current_user, "name", None)
            or author_email
            or author_id
            or "system"
        )
        roles_raw = getattr(current_user, "roles", None)
        author_roles = [str(role) for role in roles_raw] if isinstance(roles_raw, (list, tuple, set)) else []

        created_at = datetime.now(timezone.utc)

        payload = {
            "document_id": str(document_id),
            "text": text.strip(),
            "author": author_name,
            "author_id": author_id,
            "author_name": author_name,
            "author_email": author_email,
            "author_roles": author_roles,
            "createdAt": created_at,
        }
        result = await db.document_comments.insert_one(payload)
        payload["_id"] = result.inserted_id
        return self._serialize_comment(payload)

    def _serialize_comment(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Normalise raw Mongo records into API response dictionaries."""
        created_at = record.get("createdAt") or record.get("created_at")
        if isinstance(created_at, datetime):
            created_iso = created_at.astimezone(timezone.utc).isoformat()
        elif isinstance(created_at, str):
            created_iso = created_at
        else:
            created_iso = None

        author_name = (
            record.get("author_name")
            or record.get("authorName")
            or record.get("author")
        )
        author_email = record.get("author_email") or record.get("authorEmail")
        author_id = record.get("author_id") or record.get("authorId")
        author_roles = record.get("author_roles") or record.get("authorRoles") or []
        if isinstance(author_roles, tuple):
            author_roles = list(author_roles)
        elif not isinstance(author_roles, list):
            author_roles = [author_roles] if author_roles else []

        return {
            "id": str(record.get("_id", "")),
            "text": record.get("text", ""),
            "author": record.get("author") or author_name or author_email or author_id,
            "authorName": author_name,
            "authorEmail": author_email,
            "authorId": author_id,
            "authorRoles": author_roles,
            "createdAt": created_iso,
        }

    async def link_documents(
        self,
        source_document_id: str,
        target_document_id: str,
        link_type: str,
        description: Optional[str] = None,
        current_user: Any = None,
    ) -> Dict[str, Any]:
        if source_document_id == target_document_id:
            raise DocumentServiceError("Cannot link a document to itself")

        updated = await self.add_reference(
            source_document_id,
            ReferenceCreate(
                referenced_document_id=target_document_id,
                link_type=link_type,
                description=description,
            ),
            current_user=current_user,
        )

        linked_documents = [ref.documentId for ref in updated.references or []]
        return {
            "message": "Documents linked successfully",
            "linked_documents": linked_documents,
        }

    async def get_document_revision(self, document_id: str) -> Optional[int]:
        db = await self._get_db()
        try:
            doc_oid = self._validate_document_id(document_id)
            raw = await db.documents.find_one({"_id": doc_oid}, {"_revision": 1})
        except InvalidDocumentIdError:
            raw = await db.documents.find_one({"_id": document_id}, {"_revision": 1})
        if not raw:
            return None
        try:
            return int(raw.get("_revision") or 1)
        except Exception:
            return 1

    async def update_document(
        self,
        document_id: str,
        updated_document: Document,
        *,
        expected_revision: Optional[int] = None,
    ) -> Optional[Document]:
        """
        Update an existing document.

        Args:
            document_id: Document ID string
            updated_document: Document with updated data

        Returns:
            Updated document if successful, None if document not found

        Raises:
            DocumentServiceError: If update fails
            InvalidDocumentIdError: If document ID is invalid
        """
        try:
            doc_oid = self._validate_document_id(document_id)

            if not isinstance(updated_document, Document):
                raise ValueError("updated_document must be a Document instance")

            logger.info(f"Updating document: {document_id}")

            # Convert to dict and exclude unset values
            update_dict = updated_document.model_dump(
                by_alias=True,
                exclude_unset=True,
                # `_id` is immutable. `enclosures` belongs to the dedicated
                # enclosure operations: the model omits the storage fields
                # (`file_object_id`, `storage_key`, `storage_locations`), so
                # writing it back from a loaded model stripped them from every
                # entry on any unrelated metadata edit.
                exclude={"_id", "enclosures"},
            )

            # Hardening: make absolutely sure immutable identifiers never reach Mongo
            update_dict.pop("_id", None)
            update_dict.pop("id", None)

            if "letterNo" in update_dict:
                letter_value = update_dict.get("letterNo")
                update_dict["letterNoNormalized"] = (
                    normalize_letter_code(str(letter_value)) if letter_value else None
                )

            if not update_dict:
                logger.warning(f"No fields to update for document: {document_id}")
                return await self.get_document(document_id)

            db = await self._get_db()
            update_dict["updatedAt"] = datetime.utcnow()
            query: Dict[str, Any] = {"_id": doc_oid, "lifecycle_state": {"$ne": "deleted"}}
            if expected_revision is not None:
                query["_revision"] = int(expected_revision)
            result = await db.documents.update_one(
                query,
                {"$set": update_dict, "$inc": {"_revision": 1}}
            )

            if result.matched_count == 0:
                if expected_revision is not None:
                    current_revision = await self.get_document_revision(document_id)
                    if current_revision is not None:
                        raise DocumentConflictError(
                            "Document was modified by another user",
                            current_revision=current_revision,
                        )
                logger.info(f"Document not found for update: {document_id}")
                return None

            if result.modified_count == 0:
                logger.info(f"Document not modified (no changes): {document_id}")
            else:
                logger.info(f"Updated document: {document_id}")
                # A corrected letter date reaches the event register as a
                # queued run (no-op unless the register is on for the project).
                if "date" in update_dict:
                    from .event_register.triggers import queue_run_for_document

                    await queue_run_for_document(db, str(document_id), trigger="metadata_correction")
                # A corrected sender, recipient or date is matched again. A person's
                # earlier answer stands only for the text it was given on.
                if {"from", "to", "date"} & set(update_dict):
                    await self._identify_contractual_parties(db, document_id)

            # Return the updated document
            return await self.get_document(document_id)

        except InvalidDocumentIdError:
            raise
        except ValueError:
            raise
        except DocumentServiceError:
            raise
        except Exception as e:
            logger.error(f"Failed to update document {document_id}: {e}")
            raise DocumentServiceError(f"Document update failed: {str(e)}")

    async def update_summary_metadata(
        self,
        document_id: str,
        update_fields: Dict[str, Any],
        *,
        updated_by: Optional[str] = None,
    ) -> Optional[Document]:
        """Persist manually edited summary metadata without reprocessing content."""
        if not update_fields:
            return await self.get_document(document_id)

        try:
            candidates: list[Any] = [document_id]
            try:
                candidates.append(ObjectId(document_id))
            except Exception:
                pass

            db = await self._get_db()
            existing: Dict[str, Any] = {}
            for candidate in candidates:
                found = await db.documents.find_one({"_id": candidate})
                if found:
                    existing = found
                    break

            now = datetime.utcnow()
            set_payload: Dict[str, Any] = {
                **update_fields,
                "updatedAt": now,
                "updated_at": now,
                "summary_metadata_updated_at": now,
                "manual_summary_metadata_override": True,
                # Per-field marker: reprocessing keeps exactly these fields.
                "human_edited_fields": merge_human_edited_fields(
                    existing, update_fields.keys()
                ),
            }
            if updated_by:
                set_payload["updated_by"] = updated_by
                set_payload["summary_metadata_updated_by"] = updated_by

            result = await db.documents.update_one(
                {"_id": {"$in": candidates}, "lifecycle_state": {"$ne": "deleted"}},
                {"$set": set_payload, "$inc": {"_revision": 1}},
            )
            if result.matched_count == 0:
                return None
            return await self.get_document(document_id)
        except Exception as e:
            logger.error("Failed to update summary metadata for document %s: %s", document_id, e)
            raise DocumentServiceError(f"Document summary metadata update failed: {str(e)}")

    async def delete_document(
        self,
        document_id: str,
        *,
        expected_revision: Optional[int] = None,
    ) -> DocumentDeletionResult:
        """
        Delete a document by ID and cascade-clean everything linked to it.

        After a successful soft delete, removes every reference and backlink
        pointing at the document from other documents, purges its pending
        reference-sync queue entries, deletes its Letter node (and all edges)
        from FalkorDB, and removes its vector records.

        Args:
            document_id: Document ID string

        Returns:
            DocumentDeletionResult — truthy if the document was deleted;
            ``.cascade`` holds the cleanup summary (including any step errors)

        Raises:
            DocumentServiceError: If deletion fails
            InvalidDocumentIdError: If document ID is invalid
        """
        try:
            doc_oid = self._validate_document_id(document_id)

            logger.info(f"Deleting document: {document_id}")

            db = await self._get_db()
            from .child_document_service import active_child_ids
            from .entity_adapter_registry import EntityAdapterRegistry
            from .publication_policy import is_consumable, resolve_canonical_document

            async def relationship_count(
                current_document: Optional[Dict[str, Any]],
                *,
                session: Any = None,
            ) -> int:
                session_kwargs = {"session": session} if session is not None else {}
                count = await db.entity_document_links.count_documents(
                    {"document_id": str(doc_oid), "removed_at": None},
                    **session_kwargs,
                )
                # A parent's delete cascades to its children (Phase 8), so a
                # child's active links block it exactly as the parent's own do.
                child_ids = await active_child_ids(db, str(doc_oid), session=session)
                if child_ids:
                    count += await db.entity_document_links.count_documents(
                        {"document_id": {"$in": child_ids}, "removed_at": None},
                        **session_kwargs,
                    )
                if count:
                    return count
                organization_id = str((current_document or {}).get("organization_id") or "")
                project_id = str((current_document or {}).get("project_id") or "")
                if (
                    current_document
                    and is_consumable(current_document)
                    and organization_id
                    and project_id
                ):
                    for adapter in EntityAdapterRegistry().adapters():
                        if not adapter.legacy_blocks_document_deletion:
                            continue
                        count += len(
                            await adapter.legacy_targets_for_document(
                                db,
                                document_id=str(doc_oid),
                                organization_id=organization_id,
                                project_id=project_id,
                                session=session,
                            )
                        )
                return count

            current_document = await resolve_canonical_document(db, str(doc_oid))
            active_relationship_count = await relationship_count(current_document)
            if active_relationship_count:
                raise DocumentDependencyError(active_relationship_count)

            cascaded_children: List[str] = []

            async def persist_delete(session: Any) -> bool:
                session_kwargs = {"session": session} if session is not None else {}
                cascaded_children.clear()  # with_transaction may retry this callback
                transactional_document = await resolve_canonical_document(
                    db,
                    str(doc_oid),
                    session=session,
                )
                if not transactional_document:
                    return False
                query: Dict[str, Any] = {
                    "_id": doc_oid,
                    "lifecycle_state": {"$ne": "deleted"},
                }
                if expected_revision is not None:
                    query["_revision"] = int(expected_revision)
                now = datetime.utcnow()
                result = await db.documents.update_one(
                    query,
                    {
                        "$set": {
                            "lifecycle_state": "deleted",
                            "deletedAt": now,
                            "updatedAt": now,
                        },
                        "$inc": {"_revision": 1},
                    },
                    **session_kwargs,
                )
                if not result.matched_count:
                    return False
                active_count = await relationship_count(
                    transactional_document,
                    session=session,
                )
                if active_count:
                    raise DocumentDependencyError(active_count)
                # Cascade to the live children, marked so a later restore of
                # the parent can tell them from children deleted on their own.
                cascaded_children.extend(
                    await active_child_ids(db, str(doc_oid), session=session)
                )
                if cascaded_children:
                    await db.documents.update_many(
                        {
                            "_id": {"$in": [ObjectId(child) for child in cascaded_children]},
                            "lifecycle_state": {"$ne": "deleted"},
                        },
                        {
                            "$set": {
                                "lifecycle_state": "deleted",
                                "deletedAt": now,
                                "updatedAt": now,
                                "lifecycle_cascade_parent_id": str(doc_oid),
                            },
                            "$inc": {"_revision": 1},
                        },
                        **session_kwargs,
                    )
                return True

            client = getattr(db, "client", None)
            start_session = getattr(client, "start_session", None)
            if callable(start_session):
                session = await start_session()
                async with session:
                    with_transaction = getattr(session, "with_transaction", None)
                    if callable(with_transaction):
                        success = await with_transaction(persist_delete)
                    else:
                        async with session.start_transaction():
                            success = await persist_delete(session)
            else:
                success = await persist_delete(None)

            if not success and expected_revision is not None:
                current_revision = await self.get_document_revision(document_id)
                if current_revision is not None:
                    raise DocumentConflictError(
                        "Document was modified by another user",
                        current_revision=current_revision,
                    )
            cascade: Dict[str, Any] = {}
            if success:
                logger.info(f"Deleted document: {document_id}")
                cascade = await self.cascade_delete_cleanup(document_id)
                cascade["children_deleted"] = list(cascaded_children)
                for child_id in cascaded_children:
                    cascade.setdefault("children_cleanup", {})[child_id] = (
                        await self.cascade_delete_cleanup(child_id)
                    )
            else:
                logger.info(f"Document not found for deletion: {document_id}")

            return DocumentDeletionResult(success, cascade)

        except InvalidDocumentIdError:
            raise
        except DocumentConflictError:
            raise
        except DocumentDependencyError:
            raise
        except Exception as e:
            logger.error(f"Failed to delete document {document_id}: {e}")
            raise DocumentServiceError(f"Document deletion failed: {str(e)}")

    async def cascade_delete_cleanup(self, document_id: str) -> Dict[str, Any]:
        """
        Remove every reference, backlink, queue entry, graph node and vector
        record connected to a deleted document.

        Idempotent and safe to re-run (e.g. as a repair pass after a partial
        failure). Every step is individually guarded: a failing step is
        recorded in the summary's ``errors`` list and logged at WARNING, and
        the remaining steps still run — cleanup must not silently stop
        halfway, and its failures must not mask the deletion itself.
        """
        doc_oid = self._validate_document_id(document_id)
        doc_id = str(doc_oid)
        now = datetime.utcnow()
        db = await self._get_db()

        summary: Dict[str, Any] = {
            "inbound_references_removed": 0,
            "backlinks_removed": 0,
            "own_links_cleared": False,
            "sync_queue_removed": 0,
            "falkor_node_deleted": False,
            "vector_chunks_removed": 0,
            "qdrant_vectors_deleted": False,
            "errors": [],
        }

        def _record_failure(step: str, exc: Exception) -> None:
            summary["errors"].append(f"{step}: {exc}")
            logger.warning(
                "Cascade cleanup step %r failed for document %s: %s",
                step,
                doc_id,
                exc,
            )

        raw_doc: Dict[str, Any] = {}
        try:
            raw_doc = await db.documents.find_one({"_id": doc_oid}) or {}
        except Exception as exc:
            _record_failure("load_document", exc)

        # 1. Forward references on other documents that point at the deleted one
        #    (these render as broken "Unknown Document" entries in the viewer).
        try:
            result = await db.documents.update_many(
                {"_id": {"$ne": doc_oid}, "references.documentId": doc_id},
                {
                    "$pull": {"references": {"documentId": doc_id}},
                    "$set": {"updatedAt": now},
                },
            )
            summary["inbound_references_removed"] = result.modified_count
        except Exception as exc:
            _record_failure("inbound_references", exc)

        # 2. Backlinks the deleted document left on its targets.
        try:
            result = await db.documents.update_many(
                {"_id": {"$ne": doc_oid}, "referencedBy.documentId": doc_id},
                {
                    "$pull": {"referencedBy": {"documentId": doc_id}},
                    "$set": {"updatedAt": now},
                },
            )
            summary["backlinks_removed"] = result.modified_count
        except Exception as exc:
            _record_failure("target_backlinks", exc)

        # 3. The deleted document's own link arrays (relationship records must
        #    not survive deletion, even on a soft-deleted record).
        try:
            if raw_doc.get("references") or raw_doc.get("referencedBy"):
                await db.documents.update_one(
                    {"_id": doc_oid},
                    {
                        "$set": {
                            "references": [],
                            "referencedBy": [],
                            "updatedAt": now,
                        }
                    },
                )
                summary["own_links_cleared"] = True
        except Exception as exc:
            _record_failure("own_links", exc)

        # 4. Pending reference-sync queue entries: ones the deleted document
        #    enqueued, and ones that can only ever resolve to it by id.
        try:
            result = await db.reference_sync_queue.delete_many(
                {
                    "$or": [
                        {"document_id": doc_id},
                        {"reference_key": f"document:{doc_id}"},
                    ]
                }
            )
            summary["sync_queue_removed"] = result.deleted_count
        except Exception as exc:
            _record_failure("reference_sync_queue", exc)

        # 5. FalkorDB: the Letter node and every edge attached to it. Falkor
        #    nodes are keyed solely by normCode, so a node can be shared by
        #    another live document with the same letter number (re-uploads,
        #    cross-project duplicates). Only delete the node when this
        #    document was its sole owner; otherwise record the skip visibly.
        try:
            if raw_doc:
                letter_code = (
                    raw_doc.get("letterNo")
                    or raw_doc.get("letter_no")
                    or raw_doc.get("code")
                    or doc_id
                )
                norm_code = normalize_letter_code(str(letter_code))
                shared_owner = None
                if norm_code:
                    shared_owner = await db.documents.find_one(
                        {
                            "_id": {"$ne": doc_oid},
                            "letterNoNormalized": norm_code,
                            "lifecycle_state": {"$ne": "deleted"},
                        },
                        {"_id": 1},
                    )
                if shared_owner is not None:
                    summary["falkor_node_deleted"] = "skipped_shared_code"
                    logger.info(
                        "Skipping Falkor node deletion for %s: normCode %s is "
                        "still owned by live document %s",
                        doc_id,
                        norm_code,
                        shared_owner.get("_id"),
                    )
                else:
                    summary["falkor_node_deleted"] = (
                        self.graph_ingestion.remove_document_from_falkor(
                            doc_id,
                            raw_doc,
                            raise_on_error=True,
                        )
                    )
        except Exception as exc:
            _record_failure("falkor_graph", exc)

        # 6. Vector records: Mongo chunk store, then Qdrant points.
        try:
            result = await db.document_vectors.delete_many({"document_id": doc_id})
            summary["vector_chunks_removed"] = result.deleted_count
        except Exception as exc:
            _record_failure("document_vectors", exc)

        try:
            summary["qdrant_vectors_deleted"] = await self._delete_qdrant_vectors(raw_doc, doc_id)
        except Exception as exc:
            _record_failure("qdrant_vectors", exc)

        if summary["errors"]:
            logger.warning(
                "Cascade cleanup for document %s completed with errors: %s",
                doc_id,
                summary,
            )
        else:
            logger.info("Cascade cleanup for document %s: %s", doc_id, summary)
        return summary

    async def _delete_qdrant_vectors(self, raw_doc: Dict[str, Any], doc_id: str) -> bool:
        """Delete the document's Qdrant points. Disabled Qdrant is a no-op."""
        # Lazy import: vector deps are optional and must not break service import.
        from ..config.document_processing_config import DocumentProcessingConfig
        from .langchain_vector_service import LangChainVectorService

        config = DocumentProcessingConfig()
        if not config.qdrant_enabled:
            return False
        vector_service = LangChainVectorService(config)
        if not vector_service.enabled:
            raise DocumentServiceError(
                "Qdrant is enabled but the vector service failed to initialize"
            )
        organization_id = raw_doc.get("organization_id") or raw_doc.get("organizationId")
        project_id = raw_doc.get("project_id") or raw_doc.get("projectId")
        return await vector_service.delete_document(
            doc_id,
            organization_id=str(organization_id) if organization_id else None,
            project_id=str(project_id) if project_id else None,
        )

    async def document_exists(self, document_id: str) -> bool:
        """
        Check if a document exists.

        Args:
            document_id: Document ID string

        Returns:
            True if document exists, False otherwise

        Raises:
            DocumentServiceError: If check fails
            InvalidDocumentIdError: If document ID is invalid
        """
        try:
            doc_oid = self._validate_document_id(document_id)

            db = await self._get_db()
            count = await db.documents.count_documents({"_id": doc_oid}, limit=1)
            return count > 0

        except InvalidDocumentIdError:
            raise
        except Exception as e:
            logger.error(f"Failed to check document existence {document_id}: {e}")
            raise DocumentServiceError(f"Document existence check failed: {str(e)}")

    async def get_documents_count(self, filter_dict: Optional[Dict[str, Any]] = None) -> int:
        """
        Get count of documents matching filter.

        Args:
            filter_dict: Optional filter dictionary

        Returns:
            Number of matching documents

        Raises:
            DocumentServiceError: If count fails
        """
        try:
            filter_dict = filter_dict or {}
            db = await self._get_db()
            count = await db.documents.count_documents(filter_dict)
            logger.debug(f"Document count: {count}")
            return count

        except Exception as e:
            logger.error(f"Failed to count documents: {e}")
            raise DocumentServiceError(f"Document count failed: {str(e)}")

    async def search_documents(self, query: Dict[str, Any], skip: int = 0, limit: int = 50) -> List[Optional[Document]]:
        """
        Search documents with a query.

        Args:
            query: MongoDB query dictionary
            skip: Number of documents to skip
            limit: Maximum number of documents to return

        Returns:
            List of matching Document instances

        Raises:
            DocumentServiceError: If search fails
        """
        try:
            skip, limit = validate_pagination(skip, limit)

            if not isinstance(query, dict):
                raise ValueError("Query must be a dictionary")

            logger.info(f"Searching documents with query: skip={skip}, limit={limit}")

            db = await self._get_db()
            raw_documents, _ = await fetch_paginated(
                db.documents,
                filter=query,
                skip=skip,
                limit=limit,
            )
            documents: List[Optional[Document]] = []

            for doc_data in raw_documents:
                try:
                    document = Document(**doc_data) if doc_data else None
                    documents.append(document)
                except Exception as e:
                    logger.warning(
                        "Failed to parse document %s: %s",
                        doc_data.get("_id", "unknown") if isinstance(doc_data, dict) else "unknown",
                        e,
                    )
                    documents.append(None)

            logger.info(f"Found {len(documents)} documents")
            return documents

        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Failed to search documents: {e}")
            raise DocumentServiceError(f"Document search failed: {str(e)}")

# Factory function
def create_document_service(db: Database) -> DocumentService:
    """Create document service instance"""
    return DocumentService(db)


async def governed_by_contract_master(db: Any, document_id: Any, stored_id: Any = None) -> bool:
    """Whether a Contract Master instrument names this document.

    Such a document's derived rows and vectors have one writer: the
    contract-worker's reprojection (fed by the contract ingest). Any other
    pipeline that rewrites them leaves a CURRENT projection describing rows that
    no longer exist.
    """
    from .contract_document_store import CONTRACT_DOCUMENTS_COLLECTION
    from .publication_policy import _collection

    ids = sorted({str(value) for value in (document_id, stored_id) if value is not None})
    if not ids:
        return False
    instruments = _collection(db, CONTRACT_DOCUMENTS_COLLECTION)
    if instruments is None:
        # Unknown is not "ungoverned": answering False here would hand a
        # governed contract to a pipeline that rewrites its evidence.
        raise RuntimeError("Contract Master instruments are not readable; governance unknown")
    return (
        await instruments.find_one({"document_id": {"$in": ids}}, {"_id": 1})
        is not None
    )
