"""When a document changes, queue a register run. Nothing else happens in the request.

Called after a document's text is published (upload or new revision) and after
its letter metadata is corrected. For a project the register is not switched
on for, this does nothing at all: no read beyond the document row, no write.
A failure here never fails the upload or the correction; it is logged.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from . import scope
from .extraction import DEFAULT_EXTRACTOR
from .runs import RunQueue
from .store import RegisterStore

__all__ = ["queue_run_for_document"]

logger = logging.getLogger(__name__)


async def _canonical_revision(db: Any, document: Mapping[str, Any]) -> Optional[int]:
    """The revision of the document's published page text, or ``None`` when it has none."""
    from ..canonical_evidence_service import _read_canonical_evidence

    try:
        evidence = await _read_canonical_evidence(db, dict(document))
    except Exception:
        return None
    revision = getattr(evidence, "canonical_revision", None)
    return int(revision) if revision is not None else None


async def queue_run_for_document(db: Any, document_id: str, *, trigger: str,
                                 settings: Optional[Any] = None, dry_run: bool = False) -> Optional[str]:
    """Queue the run for the document's current revision. Returns the run's identifier, or ``None``."""
    try:
        from ..canonical_evidence_service import _find_document

        document = await _find_document(db, str(document_id))
        if not document or document.get("lifecycle_state") == "deleted":
            return None
        organization_id, project_id = document.get("organization_id"), document.get("project_id")
        if not scope.processing_allowed(organization_id, project_id, settings):
            return None
        if str(document.get("uploadType") or "").lower() == "contract":
            return None
        revision = await _canonical_revision(db, document)
        if revision is None:
            # No page-wise text: there is nothing to cite a statement to.
            logger.info("[event_register] %s has no published page text; no run queued", document_id)
            return None
        if trigger == "upload" and revision > 1:
            trigger = "revision"
        config = settings
        if config is None:
            from ...core.config import settings as config  # type: ignore[no-redef]
        queue = RunQueue(db, lease_seconds=getattr(config, "EVENT_REGISTER_RUN_LEASE_SECONDS", 300),
                         max_attempts=getattr(config, "EVENT_REGISTER_RUN_MAX_ATTEMPTS", 3))
        run = await queue.enqueue(
            RegisterStore.key(str(organization_id), str(project_id)), document_id=str(document.get("_id")),
            canonical_revision=revision, extractor=DEFAULT_EXTRACTOR, trigger=trigger, dry_run=dry_run,
        )
        return str(run["run_id"]) if run else None
    except Exception:
        logger.warning("[event_register] could not queue a run for %s", document_id, exc_info=True)
        return None
