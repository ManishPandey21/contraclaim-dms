"""The queue of register runs: one run per revision of a document per extractor version.

A run is a row, not a message. A worker takes one by writing a lease on it;
if the worker dies the lease runs out and another worker takes the run again.
Everything a run writes is written under deterministic identifiers, so a run
carried out twice, or by two workers at once, leaves one set of rows.

Nothing here runs inside a web request: a request only queues.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional

from ...models.event_register import RunStatus
from . import identifiers
from .store import RUNS, RegisterError

__all__ = ["RunQueue", "TRIGGERS"]

TRIGGERS = frozenset({"upload", "revision", "metadata_correction", "manual", "historical"})
_OPEN = [RunStatus.QUEUED.value, RunStatus.RUNNING.value]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RunQueue:
    def __init__(self, db: Any, *, lease_seconds: int = 300, max_attempts: int = 3) -> None:
        self.db = db
        self.lease_seconds = max(int(lease_seconds), 5)
        self.max_attempts = max(int(max_attempts), 1)

    async def enqueue(self, key: Mapping[str, str], *, document_id: str, canonical_revision: int,
                      extractor: str, trigger: str, dry_run: bool = False) -> Dict[str, Any]:
        """Queue the run for this revision. Asking twice gives the same run.

        A run that already finished is queued again only for a metadata
        correction or a manual or historical request; its rows are then
        brought up to date, never duplicated. Runs still open for an earlier
        revision of the same document are closed as superseded.
        """
        if trigger not in TRIGGERS:
            raise RegisterError(f"Unknown trigger '{trigger}'")
        if not document_id or canonical_revision is None:
            raise RegisterError("A run names a document and the revision of its text")
        now = _now()
        identifier = identifiers.run_id(document_id, int(canonical_revision), extractor)
        fresh: Dict[str, Any] = {
            **key, "run_id": identifier, "document_id": str(document_id),
            "canonical_revision": int(canonical_revision), "extractor": extractor, "trigger": trigger,
            "status": RunStatus.QUEUED.value, "attempts": 0, "lease_owner": None, "lease_expires_at": None,
            "counts": {}, "error": None, "dry_run": bool(dry_run), "created_at": now, "updated_at": now,
        }
        result = await self.db[RUNS].update_one({"run_id": identifier}, {"$setOnInsert": fresh}, upsert=True)
        if result.upserted_id is None and trigger != "upload":
            # Done or failed before: take it up again. An open run is left as it is.
            await self.db[RUNS].update_one(
                {"run_id": identifier, "status": {"$in": [RunStatus.COMPLETED.value, RunStatus.FAILED.value]}},
                {"$set": {"status": RunStatus.QUEUED.value, "trigger": trigger, "attempts": 0, "error": None,
                          "lease_owner": None, "lease_expires_at": None, "dry_run": bool(dry_run),
                          "updated_at": now}},
            )
        await self.db[RUNS].update_many(
            {**key, "document_id": str(document_id), "extractor": extractor,
             "canonical_revision": {"$lt": int(canonical_revision)}, "status": {"$in": _OPEN}},
            {"$set": {"status": RunStatus.SUPERSEDED.value, "lease_owner": None, "lease_expires_at": None,
                      "updated_at": now}},
        )
        return await self.db[RUNS].find_one({"run_id": identifier})

    async def claim(self, worker_id: str) -> Optional[Dict[str, Any]]:
        """Take the oldest run that is waiting, or whose worker stopped answering. ``None`` when there is none."""
        from pymongo import ReturnDocument

        now = _now()
        # A run that has used all its attempts and lost its lease is failed, visibly.
        await self.db[RUNS].update_many(
            {"status": RunStatus.RUNNING.value, "lease_expires_at": {"$lt": now},
             "attempts": {"$gte": self.max_attempts}},
            {"$set": {"status": RunStatus.FAILED.value, "lease_owner": None, "lease_expires_at": None,
                      "error": "The worker stopped answering and the run has no attempts left",
                      "updated_at": now}},
        )
        return await self.db[RUNS].find_one_and_update(
            {"attempts": {"$lt": self.max_attempts},
             "$or": [{"status": RunStatus.QUEUED.value},
                     {"status": RunStatus.RUNNING.value, "lease_expires_at": {"$lt": now}}]},
            {"$set": {"status": RunStatus.RUNNING.value, "lease_owner": worker_id,
                      "lease_expires_at": now + timedelta(seconds=self.lease_seconds), "updated_at": now},
             "$inc": {"attempts": 1}},
            sort=[("created_at", 1)],
            return_document=ReturnDocument.AFTER,
        )

    async def heartbeat(self, run_id: str, worker_id: str) -> bool:
        """Extend the lease. ``False`` when the run is no longer this worker's: it must stop writing."""
        now = _now()
        result = await self.db[RUNS].update_one(
            {"run_id": run_id, "status": RunStatus.RUNNING.value, "lease_owner": worker_id},
            {"$set": {"lease_expires_at": now + timedelta(seconds=self.lease_seconds), "updated_at": now}},
        )
        return bool(result.matched_count)

    async def complete(self, run_id: str, worker_id: str, counts: Mapping[str, int]) -> bool:
        result = await self.db[RUNS].update_one(
            {"run_id": run_id, "status": RunStatus.RUNNING.value, "lease_owner": worker_id},
            {"$set": {"status": RunStatus.COMPLETED.value, "counts": {k: int(v) for k, v in counts.items()},
                      "error": None, "lease_owner": None, "lease_expires_at": None, "updated_at": _now()}},
        )
        return bool(result.modified_count)

    async def fail(self, run_id: str, worker_id: str, error: str) -> str:
        """Record the error. The run waits for another attempt, or is failed when none is left."""
        row = await self.db[RUNS].find_one({"run_id": run_id, "lease_owner": worker_id}) or {}
        final = int(row.get("attempts") or 0) >= self.max_attempts
        status = RunStatus.FAILED.value if final else RunStatus.QUEUED.value
        await self.db[RUNS].update_one(
            {"run_id": run_id, "status": RunStatus.RUNNING.value, "lease_owner": worker_id},
            {"$set": {"status": status, "error": str(error)[:2000], "lease_owner": None,
                      "lease_expires_at": None, "updated_at": _now()}},
        )
        return status
