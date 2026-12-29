"""The pilot tooling on a real database: survey, a bounded batch, its status and the way back.

What it pins:

* the survey reads only, and says why a letter is not offered: a contract
  volume, a letter with no page-wise text, a deleted letter (not listed), one
  already processed;
* nothing is queued for a project that is not on the pilot list, and a batch
  is bounded and made by a named person with a reason;
* a dry batch decides and writes nothing to the register; the same letters can
  then be queued for real;
* a withdrawal first reports and changes nothing; confirmed, it closes the
  batch's open runs, takes its developments and the events left empty out of
  every reading, deletes nothing, keeps what a person reviewed, and leaves
  another batch's records and a sibling project alone;
* restoring the batch brings its events and developments back, unreviewed.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
Every test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, PROJECT, SIBLING = "org-pilot-a", "proj-pilot-a1", "proj-pilot-a2"
KEY = {"organization_id": ORG, "project_id": PROJECT}
ON = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES=f"{ORG}:{PROJECT}",
                     EVENT_REGISTER_RUN_LEASE_SECONDS=60, EVENT_REGISTER_RUN_MAX_ATTEMPTS=2)
OFF = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES=f"{ORG}:{SIBLING}")
WHY = "First bounded run for the pilot"
HANDOVER = "Contractor gives notice of delay caused by late handover of the Station 4 work area"
UTILITY = "Contractor records an uncharted water main found at chainage 12 during excavation"
DRAWINGS = "Contractor requests the revised reinforcement drawings for the viaduct pier caps"


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


class _Audit:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    async def emit(self, **event: Any) -> None:
        self.events.append(event)


class Env:
    def __init__(self, db: Any) -> None:
        from rbac_backend.services.event_register.pilot import PilotRuns
        from rbac_backend.services.event_register.runtime import RegisterWorker
        from rbac_backend.services.event_register.store import RegisterStore

        self.db, self.store, self.audit = db, RegisterStore(db), _Audit()
        self.pilot = PilotRuns(db, settings=ON, audit=self.audit)
        self.worker = RegisterWorker(db, settings=ON, worker_id="worker-1")

    async def letter(self, document_id: str, date: str, proposition: str = "", *, project: str = PROJECT,
                     revision: Any = 1, **extra: Any) -> None:
        from rbac_backend.services.event_register import identifiers

        await self.db.documents.insert_one({"_id": document_id, "organization_id": ORG, "project_id": project,
                                            "date": date, "test_revision": revision, **extra})
        if proposition:
            key = {"organization_id": ORG, "project_id": project}
            await self.store.record_assertion(key, {
                "assertion_id": identifiers.assertion_id(document_id, 1, "test", 1, 10, 90, "position", "notice"),
                "kind": "position", "event_type": "notice", "proposition": proposition, "origin": "rule",
                "asserted_by": {"party_role": "contractor"},
                "citation": {"document_id": document_id, "canonical_revision": 1, "page_number": 1, "start": 10,
                             "end": 90, "page_content_sha256": f"sha-{document_id}"},
            })

    async def work(self) -> List[str]:
        done: List[str] = []
        while (outcome := await self.worker.run_one()) is not None:
            done.append(outcome)
        return done

    async def count(self, collection: str, **query: Any) -> int:
        return await self.db[collection].count_documents({**KEY, **query})


@asynccontextmanager
async def _env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    from rbac_backend.services.event_register import extraction, triggers
    from rbac_backend.services.event_register.store import RegisterStore

    async def revision(_db: Any, document: Any) -> Any:
        return document.get("test_revision")

    async def recorded_already(*_args: Any) -> int:
        return 0

    monkeypatch.setattr(triggers, "_canonical_revision", revision)
    monkeypatch.setitem(extraction._EXTRACTORS, extraction.DEFAULT_EXTRACTOR, recorded_already)
    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    db = mongo[f"event_register_pilot_{uuid.uuid4().hex[:12]}"]
    try:
        await RegisterStore(db).ensure_indexes()
        await db.projects.insert_one({"_id": PROJECT, "name": "A1", "code": "KNPCC-05", "organization_id": ORG})
        yield Env(db)
    finally:
        await mongo.drop_database(db.name)
        mongo.close()


async def _letters(env: Env) -> None:
    await env.letter("L1", "2026-03-05", HANDOVER)
    await env.letter("L2", "2026-03-09", UTILITY)
    await env.letter("L3", "2026-03-12", DRAWINGS)
    await env.letter("C1", "2026-01-01", uploadType="contract")
    await env.letter("S1", "2026-03-01", revision=None)            # scanned, no page-wise text
    await env.letter("D1", "2026-03-02", lifecycle_state="deleted")
    await env.letter("X1", "2026-03-03", HANDOVER, project=SIBLING)


def test_the_survey_reads_only_and_says_why_a_letter_is_not_offered(monkeypatch):
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _letters(env)
            before = {name: await env.db[name].count_documents({}) for name in await env.db.list_collection_names()}
            survey = await env.pilot.survey(KEY)
            assert survey["ready"] == ["L1", "L2", "L3"] and survey["letters"] == 5
            assert survey["counts"] == {"ready": 3, "contract_volume": 1, "no_page_text": 1, "run_open": 0, "processed": 0}
            assert {r["document_id"]: r["outcome"] for r in survey["not_ready"]} == {
                "C1": "contract_volume", "S1": "no_page_text"}
            after = {name: await env.db[name].count_documents({}) for name in await env.db.list_collection_names()}
            assert after == before and env.audit.events == []

    asyncio.run(scenario())


def test_a_batch_is_refused_off_the_pilot_list_and_is_bounded_named_and_reasoned(monkeypatch):
    async def scenario() -> None:
        from rbac_backend.services.event_register.pilot import PilotRuns
        from rbac_backend.services.event_register.store import RegisterError

        async with _env(monkeypatch) as env:
            await _letters(env)
            ask = dict(batch="pilot-01", limit=2, actor_id="u-admin", reason=WHY)
            with pytest.raises(RegisterError, match="not switched on"):
                await PilotRuns(env.db, settings=OFF).queue(KEY, **ask)
            for wrong in ({"limit": 0}, {"limit": 501}, {"batch": "x"}, {"actor_id": ""}, {"reason": "short"}):
                with pytest.raises(RegisterError):
                    await env.pilot.queue(KEY, **{**ask, **wrong})
            assert await env.db.register_runs.count_documents({}) == 0

    asyncio.run(scenario())


def test_a_dry_batch_writes_nothing_and_the_same_letters_are_then_queued_for_real(monkeypatch):
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            await _letters(env)
            dry = await env.pilot.queue(KEY, batch="pilot-dry", limit=2, actor_id="u-admin", reason=WHY)
            assert dry["dry_run"] is True and dry["queued"] == 2 and dry["workers_started_here"] is False
            assert (await env.pilot.survey(KEY))["counts"]["run_open"] == 2
            assert await env.work() == ["completed", "completed"]
            status = await env.pilot.status(KEY, batch="pilot-dry")
            assert status["runs"] == {"completed": 2} and status["dry_runs_decided"]["would_open_event"] == 2
            assert status["runs_wrote"] == {} and status["register_holds"]["events_by_state"] == {}
            assert await env.count("contractual_events") == 0 and await env.count("event_developments") == 0

            # A dry run does not count as processed: the letters are still on offer.
            assert (await env.pilot.survey(KEY))["ready"] == ["L1", "L2", "L3"]
            real = await env.pilot.queue(KEY, batch="pilot-01", limit=2, actor_id="u-admin", reason=WHY, dry_run=False)
            assert real["queued"] == 2 and await env.work() == ["completed", "completed"]
            status = await env.pilot.status(KEY, batch="pilot-01")
            assert status["runs_wrote"]["events_opened"] == 2 and status["runs_wrote"]["developments_appended"] == 2
            assert status["register_holds"]["events_by_state"] == {"active": 2}
            survey = await env.pilot.survey(KEY)
            assert survey["ready"] == ["L3"] and survey["counts"]["processed"] == 2
            assert [e["action"] for e in env.audit.events] == ["event_register.pilot_batch_queued"] * 2
            assert await env.db.contractual_events.count_documents({"project_id": SIBLING}) == 0

    asyncio.run(scenario())


def test_a_batch_can_name_its_letters_and_is_refused_whole_when_one_cannot_be_processed(monkeypatch):
    async def scenario() -> None:
        from rbac_backend.services.event_register.store import RegisterError

        async with _env(monkeypatch) as env:
            await _letters(env)
            ask = dict(batch="pilot-named", actor_id="u-admin", reason=WHY, dry_run=False)
            # A contract volume, a letter with no text, a deleted one, another project's, one that does not exist.
            for wrong in ("C1", "S1", "D1", "X1", "nowhere"):
                with pytest.raises(RegisterError, match=wrong):
                    await env.pilot.queue(KEY, document_ids=["L3", wrong], **ask)
            for neither_or_both in ({}, {"document_ids": []}, {"document_ids": ["L3"], "limit": 1},
                                    {"document_ids": [f"L{n}" for n in range(501)]}):
                with pytest.raises(RegisterError):
                    await env.pilot.queue(KEY, **neither_or_both, **ask)
            assert await env.db.register_runs.count_documents({}) == 0 and env.audit.events == []

            # The named letters and no others, although L1 and L2 are older; a repeat counts once.
            named = await env.pilot.queue(KEY, document_ids=["L3", "L3"], **ask)
            assert named["queued"] == 1 and await env.work() == ["completed"]
            assert [r["document_id"] async for r in env.db.register_runs.find({})] == ["L3"]
            assert (await env.pilot.survey(KEY))["ready"] == ["L1", "L2"]
            with pytest.raises(RegisterError, match="L3"):
                await env.pilot.queue(KEY, document_ids=["L3"], **ask)

    asyncio.run(scenario())


def test_the_way_back_reports_first_then_withdraws_only_its_own_batch_and_restores(monkeypatch):
    async def scenario() -> None:
        from rbac_backend.services.event_register.store import DEVELOPMENTS, EVENTS

        async with _env(monkeypatch) as env:
            await _letters(env)
            await env.pilot.queue(KEY, batch="pilot-01", limit=2, actor_id="u-admin", reason=WHY, dry_run=False)
            await env.work()
            await env.pilot.queue(KEY, batch="pilot-02", limit=1, actor_id="u-admin", reason=WHY, dry_run=False)
            # pilot-02's run is still waiting when pilot-01 is withdrawn.
            first = [d async for d in env.db[DEVELOPMENTS].find({**KEY, "citation.document_id": "L1"})][0]
            second = [d async for d in env.db[DEVELOPMENTS].find({**KEY, "citation.document_id": "L2"})][0]
            await env.store.record_review(KEY, collection=DEVELOPMENTS, id_field="development_id",
                                          record_id=second["development_id"], kind="development", actor_id="u-reviewer")
            rows = {name: await env.db[name].count_documents({}) for name in (EVENTS, DEVELOPMENTS, "chronology_assertions")}

            plan = await env.pilot.withdraw(KEY, batch="pilot-01", actor_id="u-admin", reason="The pilot is called off")
            assert plan["confirmed"] is False and plan["developments_to_withdraw"] == 1
            assert plan["kept_because_a_person_reviewed_them"] == [second["development_id"]]
            assert await env.count(DEVELOPMENTS, state="active") == 2  # nothing changed

            done = await env.pilot.withdraw(KEY, batch="pilot-01", actor_id="u-admin",
                                            reason="The pilot is called off", confirm=True)
            assert done["developments_withdrawn"] == 1 and done["events_withdrawn"] == 1 and done["deleted"] == 0
            assert done["runs_closed"] == 0  # pilot-01 had finished; pilot-02's waiting run is not its own
            assert await env.count("register_runs", status="queued") == 1
            assert {name: await env.db[name].count_documents({}) for name in rows} == rows  # nothing deleted
            gone = await env.db[DEVELOPMENTS].find_one({"development_id": first["development_id"]})
            assert gone["state"] == "withdrawn" and gone["withdrawn_by"] == "u-admin"
            assert (await env.db[EVENTS].find_one({"event_uuid": first["event_uuid"]}))["state"] == "withdrawn"
            kept = await env.db[DEVELOPMENTS].find_one({"development_id": second["development_id"]})
            assert kept["state"] == "active" and kept["review_state"] == "reviewed"
            assert (await env.db[EVENTS].find_one({"event_uuid": second["event_uuid"]}))["state"] == "active"
            history = [r["action"] async for r in env.db.register_revisions.find(
                {"record_id": first["event_uuid"]}, sort=[("revision", 1)])]
            assert history == ["created", "withdrawn"]

            # Withdrawing a batch that is still waiting closes its runs, so nothing more is written.
            closed = await env.pilot.withdraw(KEY, batch="pilot-02", actor_id="u-admin",
                                              reason="The pilot is called off", confirm=True)
            assert closed["runs_closed"] == 1 and await env.work() == []
            assert await env.count(DEVELOPMENTS) == 2

            back = await env.pilot.restore(KEY, batch="pilot-01", actor_id="u-admin", reason="Withdrawn by mistake")
            assert back["events_restored"] == 1 and back["developments_restored"] == 1 and back["not_restored"] == []
            again = await env.db[DEVELOPMENTS].find_one({"development_id": first["development_id"]})
            assert again["state"] == "active" and again["review_state"] == "unreviewed"
            assert (await env.db[EVENTS].find_one({"event_uuid": first["event_uuid"]}))["state"] == "active"
            assert [e["action"] for e in env.audit.events][-3:] == [
                "event_register.pilot_batch_withdrawn", "event_register.pilot_batch_withdrawn",
                "event_register.pilot_batch_restored"]

    asyncio.run(scenario())
