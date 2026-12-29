"""Operator tooling for a first, bounded run of the register over a project's existing letters.

Four steps, each a separate decision of the person running it:

``survey``    reads only. Says which of the project's letters could be
              processed, and why each of the others cannot.
``queue``     queues runs for a bounded number of those letters, or for the
              letters named, as one named batch. With ``dry_run`` the runs decide and write nothing.
``status``    what the batch's runs did, and what the register now holds.
``withdraw``  the way back for a batch: closes its open runs and takes what
              they placed out of every reading. Nothing is deleted. ``restore``
              reverses a withdrawal.

What this never does: it does not switch the register on (a project not on the
pilot list is refused), does not start workers, deletes nothing, and does not
touch a contract volume. What a person reviewed is left in place by a
withdrawal unless they are named explicitly.

Limits, stated so nobody reads more into a result than it holds: a dry run
places the statements already on record for a letter and does not extract new
ones, so for a letter never extracted it reports no statements. Statements are
the per-letter record; a withdrawal leaves them on record and they then appear
in no reading of the register. A letter whose batch was withdrawn is processed
again by restoring the batch, not by queueing it a second time.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ...models.event_register import Origin, RecordState, ReviewState, RunStatus
from . import register_graph, scope, triggers
from .extraction import DEFAULT_EXTRACTOR
from .store import ASSERTIONS, DEVELOPMENTS, EVENTS, RUNS, RegisterConflict, RegisterError, RegisterStore

__all__ = ["PilotRuns", "MAX_BATCH"]

MAX_BATCH = 500
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
_OPEN = [RunStatus.QUEUED.value, RunStatus.RUNNING.value]
_HELD = [RecordState.ACTIVE.value, RecordState.STALE.value]

#: Why a letter is not offered for processing, in the survey's words.
REASONS = {
    "ready": "Can be processed",
    "contract_volume": "A contract volume: contract records are not made from the register's side",
    "no_page_text": "No published page-wise text, so a statement could not be cited to a page",
    "run_open": "A run is already waiting or running",
    "processed": "Already processed at its current revision",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PilotRuns:
    def __init__(self, db: Any, *, settings: Optional[Any] = None, audit: Optional[Any] = None) -> None:
        self.db = db
        self.store = RegisterStore(db)
        self.settings = settings
        self._audit = audit

    # ------------------------------------------------------------------ #
    def _require_listed(self, key: Mapping[str, str]) -> None:
        if not scope.processing_allowed(key["organization_id"], key["project_id"], self.settings):
            raise RegisterError("The register is not switched on for this project; nothing was done")

    @staticmethod
    def _label(batch: Any) -> str:
        text = str(batch or "").strip()
        if not _LABEL.match(text):
            raise RegisterError("A batch is named with 3 to 64 letters, digits, dots, dashes or underscores")
        return text

    async def _record(self, action: str, key: Mapping[str, str], actor_id: str, reason: str,
                      metadata: Mapping[str, Any]) -> None:
        if self._audit is None:
            return
        await self._audit.emit(
            action=action, actor_id=actor_id, resource_type="event_register", resource_id=key["project_id"],
            organization_id=key["organization_id"], project_id=key["project_id"], reason=reason,
            metadata=dict(metadata),
        )

    # ------------------------------------------------------------------ #
    async def survey(self, key: Mapping[str, str]) -> Dict[str, Any]:
        """Which letters of the project could be processed. Reads only."""
        listed = scope.processing_allowed(key["organization_id"], key["project_id"], self.settings)
        rows: List[Dict[str, Any]] = []
        async for document in self.db.documents.find(
                {"organization_id": key["organization_id"], "project_id": key["project_id"]}):
            if document.get("lifecycle_state") == "deleted":
                continue
            document_id = str(document["_id"])
            revision: Optional[int] = None
            if str(document.get("uploadType") or "").lower() == "contract":
                outcome = "contract_volume"
            else:
                revision = await triggers._canonical_revision(self.db, document)
                if revision is None:
                    outcome = "no_page_text"
                else:
                    runs = [r async for r in self.db[RUNS].find(
                        {**key, "document_id": document_id, "canonical_revision": revision,
                         "extractor": DEFAULT_EXTRACTOR})]
                    if any(r.get("status") in _OPEN for r in runs):
                        outcome = "run_open"
                    elif any(r.get("status") == RunStatus.COMPLETED.value and not r.get("dry_run") for r in runs):
                        outcome = "processed"
                    else:
                        outcome = "ready"
            rows.append({"document_id": document_id, "date": str(document.get("date") or ""),
                         "canonical_revision": revision, "outcome": outcome})
        rows.sort(key=lambda r: (r["date"], r["document_id"]))
        counts: Dict[str, int] = {name: 0 for name in REASONS}
        for row in rows:
            counts[row["outcome"]] += 1
        return {
            "register_switched_on_for_project": listed, "letters": len(rows), "counts": counts,
            "what_each_means": dict(REASONS),
            "ready": [r["document_id"] for r in rows if r["outcome"] == "ready"],
            "not_ready": [r for r in rows if r["outcome"] not in {"ready", "processed"}],
        }

    # ------------------------------------------------------------------ #
    async def queue(self, key: Mapping[str, str], *, batch: str, actor_id: str, reason: str,
                    limit: Optional[int] = None, document_ids: Optional[Sequence[str]] = None,
                    dry_run: bool = True) -> Dict[str, Any]:
        """Queue runs for ``limit`` of the letters the survey calls ready, oldest first, or for the letters named.

        Named letters are queued together or not at all: one that cannot be processed refuses the batch.
        """
        label = self._label(batch)
        actor, why = self.store._person(actor_id, reason, "A batch")
        self._require_listed(key)
        if (limit is None) == (document_ids is None):
            raise RegisterError("A batch is either a number of letters or the letters named, not both")
        named = list(dict.fromkeys(str(d).strip() for d in document_ids or [] if str(d).strip()))
        if not 1 <= (len(named) if limit is None else int(limit)) <= MAX_BATCH:
            raise RegisterError(f"A batch holds between 1 and {MAX_BATCH} letters")
        ready = (await self.survey(key))["ready"]
        if limit is None:
            unfit = sorted(set(named) - set(ready))
            if unfit:
                raise RegisterError("Nothing was queued: these are not letters of this project that are ready to be "
                                    "processed (the survey says why): " + ", ".join(unfit))
            ready = named
        else:
            ready = ready[: int(limit)]
        queued: List[str] = []
        not_queued: List[str] = []
        left_as_requested_earlier: List[str] = []
        for document_id in ready:
            run_id = await triggers.queue_run_for_document(
                self.db, document_id, trigger="historical", settings=self.settings, dry_run=dry_run)
            if not run_id:
                not_queued.append(document_id)
                continue
            row = await self.db[RUNS].find_one({"run_id": run_id}) or {}
            if bool(row.get("dry_run")) != bool(dry_run):
                # An open run asked for earlier is left exactly as it was asked for.
                left_as_requested_earlier.append(document_id)
                continue
            await self.db[RUNS].update_one(
                {"run_id": run_id, **key},
                {"$set": {"pilot_batch": label, "requested_by": actor, "request_reason": why},
                 "$addToSet": {"pilot_batches": label}})
            queued.append(run_id)
        result = {"batch": label, "dry_run": bool(dry_run), "queued": len(queued), "run_ids": queued,
                  "not_queued": not_queued, "left_as_requested_earlier": left_as_requested_earlier,
                  "workers_started_here": False,
                  "note": "Runs wait for a worker. This command starts none."}
        await self._record("event_register.pilot_batch_queued", key, actor, why,
                           {"batch": label, "dry_run": bool(dry_run), "queued": len(queued)})
        return result

    # ------------------------------------------------------------------ #
    async def status(self, key: Mapping[str, str], *, batch: Optional[str] = None) -> Dict[str, Any]:
        """What the runs did and what the register holds. Reads only."""
        query: Dict[str, Any] = dict(key)
        if batch:
            query["pilot_batches"] = self._label(batch)
        by_status: Dict[str, int] = {}
        decided: Dict[str, int] = {}
        written: Dict[str, int] = {}
        failed: List[Dict[str, Any]] = []
        async for run in self.db[RUNS].find(query):
            status = str(run.get("status"))
            by_status[status] = by_status.get(status, 0) + 1
            if status == RunStatus.COMPLETED.value:
                totals = decided if run.get("dry_run") else written
                for name, value in (run.get("counts") or {}).items():
                    totals[name] = totals.get(name, 0) + int(value or 0)
            if run.get("error"):
                failed.append({"run_id": run.get("run_id"), "document_id": run.get("document_id"),
                               "status": status, "attempts": run.get("attempts"), "error": run.get("error")})

        async def grouped(collection: str, field: str) -> Dict[str, int]:
            out: Dict[str, int] = {}
            async for row in self.db[collection].aggregate(
                    [{"$match": dict(key)}, {"$group": {"_id": f"${field}", "n": {"$sum": 1}}}]):
                out[str(row["_id"])] = int(row["n"])
            return dict(sorted(out.items()))

        return {
            "batch": batch, "runs": dict(sorted(by_status.items())),
            "dry_runs_decided": dict(sorted(decided.items())), "runs_wrote": dict(sorted(written.items())),
            "runs_with_an_error": failed,
            "register_holds": {
                "statements": await self.db[ASSERTIONS].count_documents(dict(key)),
                "events_by_state": await grouped(EVENTS, "state"),
                "developments_by_state": await grouped(DEVELOPMENTS, "state"),
                "developments_by_review": await grouped(DEVELOPMENTS, "review_state"),
            },
        }

    # ------------------------------------------------------------------ #
    async def withdraw(self, key: Mapping[str, str], *, batch: str, actor_id: str, reason: str,
                       include_reviewed: bool = False, confirm: bool = False) -> Dict[str, Any]:
        """Take what a batch placed out of every reading. Without ``confirm`` it only says what it would do."""
        label = self._label(batch)
        actor, why = self.store._person(actor_id, reason, "A withdrawal")
        run_ids = [str(r["run_id"]) async for r in self.db[RUNS].find({**key, "pilot_batches": label}, {"run_id": 1})]
        if not run_ids:
            raise RegisterError("No run of this project carries that batch name")
        open_runs = await self.db[RUNS].count_documents({**key, "run_id": {"$in": run_ids}, "status": {"$in": _OPEN}})
        placed = [d async for d in self.db[DEVELOPMENTS].find({**key, "run_id": {"$in": run_ids}})]
        take: List[Dict[str, Any]] = []
        kept_reviewed: List[str] = []
        left_stale: List[str] = []
        for development in placed:
            state = development.get("state")
            if state == RecordState.STALE.value:
                left_stale.append(development["development_id"])
            elif state != RecordState.ACTIVE.value or development.get("origin") == Origin.PERSON.value:
                continue
            elif (development.get("review_state") not in (None, ReviewState.UNREVIEWED.value)
                  or development.get("human_edited_fields")) and not include_reviewed:
                kept_reviewed.append(development["development_id"])
            else:
                take.append(development)
        plan = {"batch": label, "confirmed": bool(confirm), "open_runs_to_close": open_runs,
                "developments_to_withdraw": len(take), "kept_because_a_person_reviewed_them": kept_reviewed,
                "left_stale_for_review": left_stale}
        if not confirm:
            return {**plan, "note": "Nothing was changed. Repeat with confirm to carry it out."}

        now = _now()
        closed = await self.db[RUNS].update_many(
            {**key, "run_id": {"$in": run_ids}, "status": {"$in": _OPEN}},
            {"$set": {"status": RunStatus.SUPERSEDED.value, "lease_owner": None, "lease_expires_at": None,
                      "error": f"Closed when batch {label} was withdrawn", "updated_at": now}})
        withdrawn, touched = 0, []
        for development in take:
            try:
                await self.store.withdraw_development(
                    key, development_id=development["development_id"], actor_id=actor, reason=why)
            except RegisterConflict:
                continue  # changed by someone in the meantime: left as they made it
            await self.db[DEVELOPMENTS].update_one(
                {**key, "development_id": development["development_id"]}, {"$set": {"withdrawn_in_batch": label}})
            withdrawn += 1
            touched.append(str(development.get("event_uuid")))
        events_withdrawn = 0
        for event_uuid in dict.fromkeys(touched):
            event = await self.db[EVENTS].find_one({**key, "event_uuid": event_uuid})
            if (not event or event.get("state") != RecordState.ACTIVE.value
                    or event.get("origin") == Origin.PERSON.value
                    or await self.db[DEVELOPMENTS].count_documents(
                        {**key, "event_uuid": event_uuid, "state": {"$in": _HELD}})):
                continue
            try:
                await self.store.withdraw_empty_event(key, event_uuid=event_uuid, actor_id=actor, reason=why)
            except RegisterConflict:
                continue
            await self.db[EVENTS].update_one({**key, "event_uuid": event_uuid}, {"$set": {"withdrawn_in_batch": label}})
            events_withdrawn += 1
        await register_graph.after_change(self.db, key, touched)
        result = {**plan, "runs_closed": int(closed.modified_count), "developments_withdrawn": withdrawn,
                  "events_withdrawn": events_withdrawn, "deleted": 0}
        await self._record("event_register.pilot_batch_withdrawn", key, actor, why,
                           {k: v for k, v in result.items() if isinstance(v, (int, str, bool))})
        return result

    async def restore(self, key: Mapping[str, str], *, batch: str, actor_id: str, reason: str) -> Dict[str, Any]:
        """Reverse a withdrawal: its events and developments return, unreviewed."""
        label = self._label(batch)
        actor, why = self.store._person(actor_id, reason, "A restoration")
        self._require_listed(key)
        events = [e["event_uuid"] async for e in self.db[EVENTS].find(
            {**key, "withdrawn_in_batch": label, "state": RecordState.WITHDRAWN.value}, {"event_uuid": 1})]
        for event_uuid in events:
            await self.store.restore_event(key, event_uuid=event_uuid, actor_id=actor, reason=why)
        restored, not_restored, touched = 0, [], list(events)
        async for development in self.db[DEVELOPMENTS].find(
                {**key, "withdrawn_in_batch": label, "state": RecordState.WITHDRAWN.value}):
            try:
                await self.store.restore_development(
                    key, development_id=development["development_id"], actor_id=actor, reason=why)
            except RegisterConflict:
                not_restored.append(development["development_id"])  # its event was merged or withdrawn by a person
                continue
            restored += 1
            touched.append(str(development.get("event_uuid")))
        await register_graph.after_change(self.db, key, touched)
        result = {"batch": label, "events_restored": len(events), "developments_restored": restored,
                  "not_restored": not_restored}
        await self._record("event_register.pilot_batch_restored", key, actor, why,
                           {"batch": label, "events_restored": len(events), "developments_restored": restored})
        return result
