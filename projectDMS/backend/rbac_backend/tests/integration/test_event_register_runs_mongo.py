"""Register runs on a real database: the queue, the placement of statements and what a later run may change.

What it pins:

* a run is queued once per revision; a newer revision closes the open run of
  an older one; a run whose worker stops answering is taken up again, and one
  that keeps failing ends failed with its error, never marked done;
* nothing is written for a project the register is not switched on for, and
  nothing for a contract volume;
* each statement is placed on its own content. Two statements of one letter
  open two events. A letter that cites another letter does not inherit its
  events: only the statement that concerns the same matter is attached;
* a statement that fits two events about equally is attached to neither: it
  opens its own event flagged as a possible duplicate, and no event is merged;
* carrying a run out twice, or by two workers at once, leaves one set of rows;
* in a new revision a statement on an unchanged page keeps its place and its
  review, and one whose page changed goes stale with its development;
* a corrected letter date moves an automatic, unreviewed development and does
  not overwrite one a person has reviewed, which is marked stale instead;
* a verified provision gets an occurrence from a statement that names its
  clause, and the later notice is noted as the answer;
* a dry run writes nothing.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
Every test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Optional

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, PROJECT, SIBLING = "org-runs-a", "proj-runs-a1", "proj-runs-a2"
KEY = {"organization_id": ORG, "project_id": PROJECT}
CONTRACT = "contract-vol2"
EXTRACTOR = "test.statements.v1"
ON = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES=f"{ORG}:{PROJECT}",
                     EVENT_REGISTER_RUN_LEASE_SECONDS=60, EVENT_REGISTER_RUN_MAX_ATTEMPTS=2)


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


class Env:
    def __init__(self, db: Any) -> None:
        from rbac_backend.services.event_register.processor import RunProcessor
        from rbac_backend.services.event_register.runs import RunQueue
        from rbac_backend.services.event_register.store import RegisterStore

        self.db, self.store = db, RegisterStore(db)
        self.queue = RunQueue(db, lease_seconds=60, max_attempts=2)
        self.processor = RunProcessor(db, settings=ON)

    async def letter(self, document_id: str, date: str = "2026-03-05", project: str = PROJECT, **extra: Any) -> None:
        await self.db.documents.insert_one(
            {"_id": document_id, "organization_id": ORG, "project_id": project, "date": date, **extra})

    async def statement(self, document_id: str, page: int, proposition: str, *, revision: int = 1, kind: str = "position",
                        event_type: str = "notice", page_sha: Optional[str] = None, **fields: Any) -> str:
        from rbac_backend.services.event_register import identifiers

        assertion_id = identifiers.assertion_id(document_id, revision, EXTRACTOR, page, 10, 90, kind, event_type)
        await self.store.record_assertion(KEY, {
            "assertion_id": assertion_id, "kind": kind, "event_type": event_type, "proposition": proposition,
            "origin": "rule", "asserted_by": {"party_role": "contractor"},
            "citation": {"document_id": document_id, "canonical_revision": revision, "page_number": page,
                         "start": 10, "end": 90, "page_content_sha256": page_sha or f"sha-{document_id}-{page}"},
            **fields,
        })
        return assertion_id

    async def run(self, document_id: str, revision: int = 1, trigger: str = "upload", dry_run: bool = False) -> Dict[str, int]:
        run = await self.queue.enqueue(KEY, document_id=document_id, canonical_revision=revision,
                                       extractor=EXTRACTOR, trigger=trigger, dry_run=dry_run)
        return await self.processor.process(run)

    async def count(self, collection: str, **query: Any) -> int:
        return await self.db[collection].count_documents({**KEY, **query})

    async def developments(self, **query: Any) -> List[Dict[str, Any]]:
        return [d async for d in self.db.event_developments.find({**KEY, **query})]


@asynccontextmanager
async def _env() -> AsyncIterator[Env]:
    from rbac_backend.services.event_register.store import RegisterStore

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    db = mongo[f"event_register_runs_{uuid.uuid4().hex[:12]}"]
    try:
        await RegisterStore(db).ensure_indexes()
        await db.projects.insert_one({"_id": PROJECT, "name": "A1", "code": "KNPCC-05", "organization_id": ORG})
        yield Env(db)
    finally:
        await mongo.drop_database(db.name)
        mongo.close()


HANDOVER = "Contractor gives notice of delay caused by late handover of the Station 4 work area"
UTILITY = "Contractor records an uncharted water main found at chainage 12 during excavation"


def test_a_run_is_queued_once_superseded_by_a_newer_revision_and_never_lost():
    async def scenario() -> None:
        async with _env() as env:
            first = await env.queue.enqueue(KEY, document_id="L1", canonical_revision=1, extractor=EXTRACTOR, trigger="upload")
            again = await env.queue.enqueue(KEY, document_id="L1", canonical_revision=1, extractor=EXTRACTOR, trigger="upload")
            assert first["run_id"] == again["run_id"] and await env.count("register_runs") == 1

            await env.queue.enqueue(KEY, document_id="L1", canonical_revision=2, extractor=EXTRACTOR, trigger="revision")
            assert (await env.db.register_runs.find_one({"run_id": first["run_id"]}))["status"] == "superseded"

            taken = await env.queue.claim("worker-1")
            assert taken["canonical_revision"] == 2 and taken["attempts"] == 1 and taken["lease_owner"] == "worker-1"
            assert await env.queue.claim("worker-2") is None  # leased, nothing else waiting

            # The worker stops answering: the lease runs out and another worker takes the run.
            await env.db.register_runs.update_one(
                {"run_id": taken["run_id"]}, {"$set": {"lease_expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}})
            retaken = await env.queue.claim("worker-2")
            assert retaken["run_id"] == taken["run_id"] and retaken["attempts"] == 2
            assert await env.queue.heartbeat(taken["run_id"], "worker-1") is False  # the first worker must stop writing
            assert await env.queue.complete(taken["run_id"], "worker-1", {}) is False

            # It fails on its last attempt: failed, with the error, not done.
            assert await env.queue.fail(retaken["run_id"], "worker-2", "boom") == "failed"
            row = await env.db.register_runs.find_one({"run_id": retaken["run_id"]})
            assert row["status"] == "failed" and row["error"] == "boom" and await env.queue.claim("worker-3") is None

            # A manual request takes a failed run up again.
            await env.queue.enqueue(KEY, document_id="L1", canonical_revision=2, extractor=EXTRACTOR, trigger="manual")
            assert (await env.queue.claim("worker-3"))["attempts"] == 1

    asyncio.run(scenario())


def test_nothing_is_written_outside_the_listed_project_or_for_a_contract_volume():
    async def scenario() -> None:
        from rbac_backend.services.event_register.processor import RunProcessor
        from rbac_backend.services.event_register import triggers

        async with _env() as env:
            await env.letter("L1")
            await env.letter("C1", uploadType="contract")
            await env.statement("L1", 1, HANDOVER)
            await env.statement("C1", 1, HANDOVER)
            run = await env.queue.enqueue(KEY, document_id="L1", canonical_revision=1, extractor=EXTRACTOR, trigger="upload")

            for settings in (SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES=""),
                             SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES=f"{ORG}:{SIBLING}"),
                             SimpleNamespace(EVENT_REGISTER_ENABLED=False, EVENT_REGISTER_SCOPES="*")):
                assert await RunProcessor(env.db, settings=settings).process(run) == {"skipped_register_not_switched_on": 1}
                assert await triggers.queue_run_for_document(env.db, "L1", trigger="upload", settings=settings) is None
            assert await env.run("C1") == {"skipped_contract_volume": 1}
            assert await env.count("contractual_events") == 0 and await env.count("event_developments") == 0

    asyncio.run(scenario())


def test_each_statement_is_placed_on_its_own_and_a_citing_letter_inherits_nothing():
    async def scenario() -> None:
        async with _env() as env:
            await env.letter("L1")
            await env.letter("L2", date="2026-03-20")
            handover = await env.statement("L1", 1, HANDOVER, issue_codes=["access.handover"])
            utility = await env.statement("L1", 2, UTILITY, kind="record", event_type="site_record",
                                          issue_codes=["utilities.uncharted"])
            counts = await env.run("L1")
            assert counts["events_opened"] == 2 and counts["developments_appended"] == 2

            # L2 replies to L1. One statement is about the handover; the other is about a different matter.
            cites = [{"document_id": "L1"}]
            follow_up = await env.statement(
                "L2", 1, "Contractor gives further notice of continuing delay from late handover of the Station 4 work area",
                issue_codes=["access.handover"], references=cites)
            unrelated = await env.statement(
                "L2", 2, "Contractor requests release of the retention money for Section 1", event_type="payment",
                issue_codes=["payment.retention"], references=cites)
            counts = await env.run("L2")
            assert counts["statements_attached"] == 1 and counts["events_opened"] == 1

            by_assertion = {d["assertion_id"]: d for d in await env.developments()}
            assert by_assertion[follow_up]["event_uuid"] == by_assertion[handover]["event_uuid"]
            assert by_assertion[unrelated]["event_uuid"] not in {
                by_assertion[handover]["event_uuid"], by_assertion[utility]["event_uuid"]}
            assert "cites a document that supports the event" in by_assertion[follow_up]["match"]["reasons"]
            # Unreviewed, labelled by origin, dated from the letter, with whose statement it is.
            assert by_assertion[follow_up]["review_state"] == "unreviewed" and by_assertion[follow_up]["origin"] == "rule"
            assert by_assertion[follow_up]["development_date"] == "2026-03-20"
            assert by_assertion[follow_up]["date_type"] == "document"
            assert by_assertion[follow_up]["asserted_by"]["party_role"] == "contractor"

            # The same runs again change nothing.
            before = (await env.count("contractual_events"), await env.count("event_developments"),
                      await env.count("register_revisions"))
            assert (await env.run("L1", trigger="manual"))["statements_already_placed"] == 2
            assert (await env.run("L2", trigger="manual"))["statements_already_placed"] == 2
            assert before == (await env.count("contractual_events"), await env.count("event_developments"),
                              await env.count("register_revisions"))

    asyncio.run(scenario())


def test_a_statement_that_fits_two_events_opens_its_own_and_merges_nothing():
    async def scenario() -> None:
        async with _env() as env:
            for document_id, place in (("L1", "Station 4"), ("L2", "Station 7")):
                await env.letter(document_id)
                await env.statement(document_id, 1, f"Contractor gives notice of delay from late handover of {place}",
                                    issue_codes=["access.handover"], clause_mentions=[{"clause_no": "2.1"}])
                await env.run(document_id)
            assert await env.count("contractual_events") == 2

            await env.letter("L3")
            torn = await env.statement("L3", 1, "Contractor gives notice of delay from late handover",
                                       issue_codes=["access.handover"], clause_mentions=[{"clause_no": "2.1"}])
            counts = await env.run("L3")
            assert counts["events_opened"] == 1 and "statements_attached" not in counts
            development = (await env.developments(assertion_id=torn))[0]
            assert "possible_duplicate" in development["review_flags"]
            assert len(development["match"]["candidates"]) == 2
            assert await env.count("contractual_events", state="merged") == 0
            assert await env.count("contractual_events", state="active") == 3

    asyncio.run(scenario())


def test_two_workers_on_the_same_run_write_one_set_of_rows():
    async def scenario() -> None:
        from rbac_backend.services.event_register.processor import RunProcessor
        from rbac_backend.services.event_register.store import RegisterConflict

        async with _env() as env:
            await env.letter("L1")
            for page in range(1, 7):
                await env.statement("L1", page, f"Contractor records distinct matter number {page} at location {page * 11}",
                                    kind="record", event_type=f"record_{page}")
            run = await env.queue.enqueue(KEY, document_id="L1", canonical_revision=1, extractor=EXTRACTOR, trigger="upload")
            results = await asyncio.gather(
                *(RunProcessor(env.db, settings=ON).process({**run, "run_id": f"{run['run_id']}-{n}"}) for n in range(3)),
                return_exceptions=True)
            # A worker that meets a statement another is placing stops with a conflict and is retried.
            assert all(isinstance(r, (dict, RegisterConflict)) for r in results), results
            await env.processor.process(run)
            assert await env.count("event_developments") == 6
            assert await env.count("contractual_events") == 6
            codes = [e["event_code"] async for e in env.db.contractual_events.find(KEY)]
            assert len(set(codes)) == 6

    asyncio.run(scenario())


def test_a_new_revision_carries_review_on_unchanged_pages_and_makes_the_rest_stale():
    async def scenario() -> None:
        async with _env() as env:
            await env.letter("L1")
            kept = await env.statement("L1", 1, HANDOVER, page_sha="page-1-text")
            changed = await env.statement("L1", 2, UTILITY, kind="record", event_type="site_record", page_sha="page-2-old")
            await env.run("L1")
            for assertion_id in (kept, changed):
                development = (await env.developments(assertion_id=assertion_id))[0]
                await env.store.record_review(KEY, collection="event_developments", id_field="development_id",
                                              record_id=development["development_id"], kind="development", actor_id="user-a")
            original_event = (await env.developments(assertion_id=kept))[0]["event_uuid"]

            kept_2 = await env.statement("L1", 1, HANDOVER, revision=2, page_sha="page-1-text")
            await env.statement("L1", 2, UTILITY + " (corrected)", revision=2, kind="record", event_type="site_record",
                                page_sha="page-2-new")
            counts = await env.run("L1", revision=2, trigger="revision")
            assert counts["developments_carried_forward"] == 1 and counts["developments_marked_stale"] == 1

            carried = (await env.developments(assertion_id=kept_2))[0]
            assert carried["event_uuid"] == original_event and carried["review_state"] == "reviewed"
            assert carried["reviewed_by"] == "user-a" and carried["state"] == "active"
            assert (await env.developments(assertion_id=kept))[0]["state"] == "superseded"

            stale = (await env.developments(assertion_id=changed))[0]
            assert stale["state"] == "stale" and "source_changed" in stale["review_flags"]
            assert stale["review_state"] == "reviewed"  # kept as history; the stale state keeps it out of the Reviewed view
            assert await env.count("contractual_events") >= 2  # nothing deleted

    asyncio.run(scenario())


def test_a_corrected_date_moves_an_unreviewed_development_and_never_overwrites_a_reviewed_one():
    async def scenario() -> None:
        async with _env() as env:
            await env.letter("L1", date="2026-03-05")
            moved = await env.statement("L1", 1, HANDOVER)
            held = await env.statement("L1", 2, UTILITY, kind="record", event_type="site_record")
            await env.run("L1")
            held_development = (await env.developments(assertion_id=held))[0]
            await env.store.record_review(KEY, collection="event_developments", id_field="development_id",
                                          record_id=held_development["development_id"], kind="development", actor_id="user-a")

            await env.db.documents.update_one({"_id": "L1"}, {"$set": {"date": "2026-03-15"}})
            counts = await env.run("L1", trigger="metadata_correction")
            assert counts["dates_corrected"] == 1 and counts["dates_flagged"] == 1

            assert (await env.developments(assertion_id=moved))[0]["development_date"] == "2026-03-15"
            kept = (await env.developments(assertion_id=held))[0]
            assert kept["development_date"] == "2026-03-05" and kept["state"] == "stale"
            assert "source_metadata_changed" in kept["review_flags"] and kept["review_state"] == "reviewed"
            actions = [r["action"] async for r in env.db.register_revisions.find({**KEY, "record_kind": "development"})]
            assert "date_corrected" in actions and "flagged_stale" in actions

    asyncio.run(scenario())


def test_a_verified_provision_gets_an_occurrence_and_the_later_notice_is_noted_as_the_answer():
    async def scenario() -> None:
        from rbac_backend.services.contract_clause.authority_graph import clause_key
        from rbac_backend.services.event_register import lifecycle

        async with _env() as env:
            await env.db.contract_clauses.insert_one(
                {"_id": "clause-20.1", "org_id": ORG, "project_id": PROJECT, "document_id": CONTRACT,
                 "contract_id": "contract-1", "clause_no": "20.1", "clause_uid": "uid-20.1",
                 "contract_section": "general_conditions", "is_authorised_for_ai": True, "is_current": True})
            entry = await env.store.propose_provision_entry(
                KEY, clause_key=clause_key(ORG, PROJECT, CONTRACT, "general_conditions", None, "20.1"),
                source_document_id=CONTRACT, clause_no="20.1", kind="notice_requirement", origin="person",
                proposed_by="user-a", responsible_party="contractor",
                time_limit={"number": 28, "unit": "days", "counted_from": "the day the Contractor became aware"})
            mentions = [{"clause_no": "20.1"}]

            await env.letter("L1", date="2026-03-05")
            await env.statement("L1", 1, UTILITY, kind="record", event_type="site_record",
                                issue_codes=["utilities.uncharted"], clause_mentions=mentions,
                                dates=[{"date_type": "occurrence", "value": "2026-03-01"}])
            # Not verified yet: nothing is derived from the entry.
            assert "occurrences_noted" not in {k: v for k, v in (await env.run("L1")).items() if v}
            assert await env.count("obligation_instances") == 0

            await env.store.verify_provision_entry(KEY, entry_id=entry["entry_id"], actor_id="user-b")
            await env.letter("L2", date="2026-03-06")
            await env.statement("L2", 1, UTILITY + " again", kind="record", event_type="site_record",
                                issue_codes=["utilities.uncharted"], clause_mentions=mentions,
                                dates=[{"date_type": "occurrence", "value": "2026-03-01"}])
            assert (await env.run("L2"))["occurrences_noted"] == 1
            instance = await env.db.obligation_instances.find_one(KEY)
            assert instance["trigger_date"] == "2026-03-01" and instance["review_state"] == "unreviewed"
            assert instance["responding_development_id"] is None
            stored = set(instance)
            assert not stored & {"breach", "time_barred", "state_computed", "compliant"}

            await env.letter("L3", date="2026-03-20")
            await env.statement("L3", 1, "Contractor gives notice of claim for the uncharted water main found at chainage 12",
                                issue_codes=["utilities.uncharted"], clause_mentions=mentions, stance="notifies")
            assert (await env.run("L3"))["occurrences_noted"] == 1
            instance = await env.db.obligation_instances.find_one(KEY)
            assert instance["response_date"] == "2026-03-20" and instance["responding_document_id"] == "L3"
            state = lifecycle.obligation_state(instance, await env.db.contract_provision_entries.find_one(KEY),
                                               as_of=datetime(2026, 4, 30).date(), entry_reliable=True)
            assert state["state"] == "met"

    asyncio.run(scenario())


def test_a_dry_run_writes_nothing():
    async def scenario() -> None:
        async with _env() as env:
            await env.letter("L1")
            await env.statement("L1", 1, HANDOVER)
            await env.statement("L1", 2, UTILITY, kind="record", event_type="site_record")
            counts = await env.run("L1", dry_run=True)
            assert counts["would_open_event"] == 2
            assert await env.count("contractual_events") == 0 and await env.count("event_developments") == 0
            assert await env.count("register_revisions") == 0 and await env.db.register_counters.count_documents({}) == 0

    asyncio.run(scenario())


def test_the_worker_records_a_failure_and_retries_then_leaves_the_run_failed():
    async def scenario() -> None:
        from rbac_backend.services.event_register import extraction
        from rbac_backend.services.event_register.runtime import RegisterWorker

        async with _env() as env:
            calls = {"n": 0}

            async def broken(db: Any, key: Any, document: Any, run: Any) -> int:
                calls["n"] += 1
                raise RuntimeError("extractor unavailable")

            extraction.register_extractor(EXTRACTOR, broken)
            try:
                await env.letter("L1")
                await env.queue.enqueue(KEY, document_id="L1", canonical_revision=1, extractor=EXTRACTOR, trigger="upload")
                worker = RegisterWorker(env.db, settings=ON, worker_id="worker-1")
                assert await worker.run_one() == "queued"
                assert await worker.run_one() == "failed"
                assert await worker.run_one() is None and calls["n"] == 2
                row = await env.db.register_runs.find_one(KEY)
                assert row["status"] == "failed" and "extractor unavailable" in row["error"]

                async def working(db: Any, key: Any, document: Any, run: Any) -> int:
                    await env.statement("L1", 1, HANDOVER)
                    return 1

                extraction.register_extractor(EXTRACTOR, working)
                await env.queue.enqueue(KEY, document_id="L1", canonical_revision=1, extractor=EXTRACTOR, trigger="manual")
                assert await worker.run_one() == "completed"
                row = await env.db.register_runs.find_one(KEY)
                assert row["status"] == "completed" and row["counts"]["events_opened"] == 1
                # Switched off: the worker takes nothing.
                await env.queue.enqueue(KEY, document_id="L1", canonical_revision=1, extractor=EXTRACTOR, trigger="manual")
                off = SimpleNamespace(**{**vars(ON), "EVENT_REGISTER_ENABLED": False})
                assert await RegisterWorker(env.db, settings=off).run_one() is None
            finally:
                extraction._EXTRACTORS.pop(EXTRACTOR, None)

    asyncio.run(scenario())


def test_a_replacement_the_extractor_already_recorded_is_followed():
    async def scenario() -> None:
        async with _env() as env:
            await env.letter("L1")
            first = await env.statement("L1", 1, HANDOVER, page_sha="page-1-text")
            gone = await env.statement("L1", 2, UTILITY, kind="record", event_type="site_record", page_sha="page-2-old")
            await env.run("L1")
            event = (await env.developments(assertion_id=first))[0]["event_uuid"]

            # The extractor of the new revision says which statement continues which, and retires the rest itself.
            second = await env.statement("L1", 1, HANDOVER, revision=2, page_sha="page-1-text")
            await env.db.chronology_assertions.update_one(
                {"assertion_id": first}, {"$set": {"state": "superseded", "superseded_by_assertion_id": second}})
            await env.db.chronology_assertions.update_one({"assertion_id": gone}, {"$set": {"state": "stale"}})
            counts = await env.run("L1", revision=2, trigger="revision")
            assert counts["developments_carried_forward"] == 1 and counts["developments_marked_stale"] == 1
            assert counts["statements_already_placed"] == 1 and "events_opened" not in counts

            assert (await env.developments(assertion_id=second))[0]["event_uuid"] == event
            assert (await env.developments(assertion_id=first))[0]["state"] == "superseded"
            assert (await env.developments(assertion_id=gone))[0]["state"] == "stale"

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Classification from the metadata a letter's upload already extracted
# --------------------------------------------------------------------------- #
CLASSIFYING = SimpleNamespace(**{**vars(ON), "EVENT_REGISTER_CLASSIFICATION": True})
TUNNEL = {"asset_type": "Tunnel", "location": "Kanpur, Uttar Pradesh", "issue_nature": "Contractual Notice",
          "claim_category": "Not claim related", "alleged_responsibility": "Employer",
          "reference_chain": "original notice", "letterNo": "C/INV/001", "from": "Invented Contractor JV"}


def _classifying(env: Env) -> Env:
    from rbac_backend.services.event_register.processor import RunProcessor

    env.processor = RunProcessor(env.db, settings=CLASSIFYING)
    return env


async def _event_of(env: Env, assertion_id: str) -> Dict[str, Any]:
    development = (await env.developments(assertion_id=assertion_id))[0]
    return await env.db.contractual_events.find_one({**KEY, "event_uuid": development["event_uuid"]})


def test_events_are_not_classified_while_the_switch_is_off():
    async def scenario() -> None:
        async with _env() as env:
            await env.letter("L1", **TUNNEL)
            first = await env.statement("L1", 1, HANDOVER)
            counts = await env.run("L1")
            event = await _event_of(env, first)
            assert "events_classified" not in counts and "classification" not in event and not event.get("asset_type")

    asyncio.run(scenario())


def test_a_run_classifies_the_events_of_a_letter_from_its_extracted_metadata_as_suggestions():
    async def scenario() -> None:
        async with _env() as env:
            _classifying(env)
            await env.letter("L1", **TUNNEL)
            first = await env.statement("L1", 1, HANDOVER)
            counts = await env.run("L1")
            assert counts["events_classified"] == 1
            event = await _event_of(env, first)

            # The descriptive fields are filled, and marked as filled by the run.
            assert (event["asset_type"], event["location"], event["issue_nature"]) == (
                "Tunnel", "Kanpur, Uttar Pradesh", "Contractual Notice")
            assert event["classification"]["applied"] == ["asset_type", "issue_nature", "location"]
            assert event["human_edited_fields"] == [] and event["review_state"] == "unreviewed"
            letter = event["classification"]["letters"][0]
            assert letter["document_id"] == "L1" and letter["letter_no"] == "C/INV/001"
            assert letter["values"]["asset_type"] == {"value": "Tunnel", "basis": "extracted_from_letter"}

            # Responsibility stays what that letter was read as alleging: with the letter, never on the event.
            assert letter["responsibility_as_read_from_letter"]["value"] == "Employer"
            assert "alleged_responsibility" not in event and "responsibility" not in event
            assert "alleged_responsibility" not in event["classification"]["fields"]
            # A claim category is a suggestion only; the event has no claim link because of it.
            assert event["classification"]["fields"]["claim_category"]["value"] == "Not claim related"
            assert await env.count("event_record_links") == 0

            # The history says a rule did it, from which letter.
            row = await env.db.register_revisions.find_one(
                {**KEY, "record_id": event["event_uuid"], "action": "classified_from_letter_metadata"})
            assert row["origin"] == "rule" and row["actor_id"] is None and row["reason"] == "letter L1"

            # The same run again changes nothing.
            revision = event["revision"]
            again = await env.run("L1", trigger="manual")
            assert again["events_classified"] == 0 and (await _event_of(env, first))["revision"] == revision

    asyncio.run(scenario())


def test_classification_follows_later_letters_and_corrections_but_never_a_persons_value():
    async def scenario() -> None:
        async with _env() as env:
            _classifying(env)
            await env.letter("L1", **TUNNEL)
            first = await env.statement("L1", 1, HANDOVER, issue_codes=["access.handover"])
            await env.run("L1")
            event_uuid = (await _event_of(env, first))["event_uuid"]

            # A second letter on the same event that reads differently: the first value stays, the difference is flagged.
            await env.letter("L2", date="2026-03-20", asset_type="Viaduct", location="Kanpur, Uttar Pradesh")
            second = await env.statement(
                "L2", 1, "Contractor gives further notice of continuing delay from late handover of the Station 4 work area",
                issue_codes=["access.handover"], references=[{"document_id": "L1"}])
            await env.run("L2")
            event = await _event_of(env, second)
            assert event["event_uuid"] == event_uuid and event["asset_type"] == "Tunnel"
            assert event["classification"]["fields"]["asset_type"]["other_values"] == ["Viaduct"]
            assert event["classification"]["fields"]["location"]["letters_agreeing"] == 2
            assert "classification_differs_between_letters" in event["review_flags"]

            # A person corrects the first letter's metadata: the next run carries the corrected value.
            await env.db.documents.update_one(
                {"_id": "L1"}, {"$set": {"asset_type": "Viaduct", "human_edited_fields": ["asset_type"]}})
            await env.run("L1", trigger="metadata_correction")
            event = await _event_of(env, first)
            assert event["asset_type"] == "Viaduct"
            assert event["classification"]["fields"]["asset_type"]["basis"] == "corrected_by_person_on_letter"
            assert "classification_differs_between_letters" not in event["review_flags"]

            # A person corrects the event itself: no run overwrites that field afterwards.
            await env.store.edit_event(KEY, event_uuid=event_uuid, changes={"location": "Shaft 3, Kanpur"},
                                       actor_id="reviewer-1", reason="Location read from the drawing register")
            await env.db.documents.update_one({"_id": "L2"}, {"$set": {"location": "Lucknow", "asset_type": "Station"}})
            await env.run("L2", trigger="metadata_correction")
            event = await _event_of(env, first)
            assert event["location"] == "Shaft 3, Kanpur" and "location" not in event["classification"]["applied"]
            assert event["asset_type"] == "Viaduct"  # the corrected letter outranks the merely extracted one

            # A letter whose metadata is emptied takes its reading with it; nothing is invented in its place.
            await env.db.documents.update_one(
                {"_id": "L2"}, {"$set": {"location": "Not specified", "asset_type": None}})
            await env.run("L2", trigger="metadata_correction")
            event = await _event_of(env, first)
            assert [row["document_id"] for row in event["classification"]["letters"]] == ["L1"]

    asyncio.run(scenario())


def test_a_reviewed_event_keeps_its_description_and_a_suggested_event_only_raises_a_flag():
    async def scenario() -> None:
        async with _env() as env:
            _classifying(env)
            await env.letter("L1")
            first = await env.statement("L1", 1, HANDOVER)
            await env.run("L1")
            event = await _event_of(env, first)
            await env.db.contractual_events.update_one(
                {"event_uuid": event["event_uuid"]}, {"$set": {"review_state": "reviewed", "title": "Handover of Section 2 land"}})

            # The reviewed event is not re-described; the suggestion is still on record for the reviewer.
            await env.db.documents.update_one({"_id": "L1"}, {"$set": {"asset_type": "Tunnel"}})
            await env.run("L1", trigger="metadata_correction")
            event = await _event_of(env, first)
            assert not event.get("asset_type") and event["classification"]["fields"]["asset_type"]["value"] == "Tunnel"
            assert event["classification"]["applied"] == []

            # Another letter was read as concerning "handover of the Section 2 land": nothing is attached or merged.
            await env.letter("L3", date="2026-04-02", linked_event_suggested="Handover of the Section 2 land")
            other = await env.statement("L3", 1, UTILITY, kind="record", event_type="site_record")
            await env.run("L3")
            opened = await _event_of(env, other)
            assert opened["event_uuid"] != event["event_uuid"] and opened["state"] == "active"
            assert "letter_suggests_same_event_as_another" in opened["review_flags"]
            suggestion = opened["classification"]["possibly_same_event"][0]
            assert suggestion["event_uuid"] == event["event_uuid"] and suggestion["suggested_in_document_id"] == "L3"
            assert (await _event_of(env, first))["state"] == "active"
            assert await env.count("contractual_events", state="merged") == 0

    asyncio.run(scenario())


def test_letters_already_read_are_classified_without_being_read_again():
    async def scenario() -> None:
        from rbac_backend.services.event_register import classification

        async with _env() as env:
            await env.letter("L1", **TUNNEL)
            first = await env.statement("L1", 1, HANDOVER)
            await env.run("L1")  # read while classification was off
            statements = await env.count("chronology_assertions")

            assert (await classification.classify_project(env.store, KEY, dry_run=False, settings=ON)) == {
                "letters": 0, "letters_without_metadata": 0, "events_classified": 0, "skipped_not_switched_on": 1}
            dry = await classification.classify_project(env.store, KEY, dry_run=True, settings=CLASSIFYING)
            assert dry["events_classified"] == 1 and "classification" not in await _event_of(env, first)
            done = await classification.classify_project(env.store, KEY, dry_run=False, settings=CLASSIFYING)
            assert done == {"letters": 1, "letters_without_metadata": 0, "events_classified": 1}
            assert (await _event_of(env, first))["asset_type"] == "Tunnel"
            assert await env.count("chronology_assertions") == statements and await env.count("register_runs") == 1

    asyncio.run(scenario())
