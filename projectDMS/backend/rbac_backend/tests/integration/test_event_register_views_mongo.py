"""The thirteen views and the chronology as of a date, on a real database.

What it pins:

* there are thirteen views and none has data of its own: each returns the
  same developments, selected and grouped;
* an unreviewed entry appears in the Live Working reading, labelled, and in no
  view of the Reviewed or Evidence-grade reading;
* the responsibility view keeps what is alleged, what is assessed and what a
  verified decision determined in separate columns, and fills none from another;
* a request with no answer on record is in the pending register, and stops
  being there when another party answers;
* the chronology as of a day leaves out what is dated later, shows each entry
  with the review it had by the end of that day, and sets apart what was
  recorded only afterwards.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

ORG, PROJECT = "org-views-a", "proj-views-a1"
KEY = {"organization_id": ORG, "project_id": PROJECT}
SCOPE = {"org_id": ORG, "project_id": PROJECT}
EXTRACTOR = "test.statements.v1"
ON = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES="*",
                     EVENT_REGISTER_RUN_LEASE_SECONDS=60, EVENT_REGISTER_RUN_MAX_ATTEMPTS=2)
HANDOVER = "Contractor gives notice of delay caused by late handover of the Station 4 work area"


def _uri() -> str:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    return uri


class Env:
    def __init__(self, db: Any) -> None:
        from rbac_backend.services.event_register.processor import RunProcessor
        from rbac_backend.services.event_register.runs import RunQueue
        from rbac_backend.services.event_register.service import EventRegisterService
        from rbac_backend.services.event_register.store import RegisterStore

        self.db, self.store = db, RegisterStore(db)
        self.queue, self.processor = RunQueue(db), RunProcessor(db, settings=ON)
        self.service = EventRegisterService(db)  # no policy: the routes' own suite covers authorisation

    async def letter(self, document_id: str, day: str, statements: List[Dict[str, Any]]) -> List[str]:
        from rbac_backend.services.event_register import identifiers

        await self.db.documents.insert_one({"_id": document_id, **KEY, "date": day})
        ids = []
        for page, fields in enumerate(statements, start=1):
            fields = {"kind": "position", "event_type": "notice", "asserted_by": {"party_role": "contractor"}, **fields}
            assertion_id = identifiers.assertion_id(document_id, 1, EXTRACTOR, page, 10, 90, fields["kind"], fields["event_type"])
            await self.store.record_assertion(KEY, {
                "assertion_id": assertion_id, "origin": "rule",
                "citation": {"document_id": document_id, "canonical_revision": 1, "page_number": page, "start": 10,
                             "end": 90, "page_content_sha256": f"sha-{document_id}-{page}"},
                **fields,
            })
            ids.append(assertion_id)
        run = await self.queue.enqueue(KEY, document_id=document_id, canonical_revision=1, extractor=EXTRACTOR, trigger="upload")
        await self.processor.process(run)
        return ids

    async def view(self, key: str, **params: Any) -> Dict[str, Any]:
        return await self.service.read_view(None, **SCOPE, view_key=key, **params)

    async def development(self, assertion_id: str) -> Dict[str, Any]:
        return await self.db.event_developments.find_one({**KEY, "assertion_id": assertion_id, "state": "active"})

    async def review(self, assertion_id: str, actor: str, verify: bool = False) -> None:
        row = await self.development(assertion_id)
        await self.store.record_review(KEY, collection="event_developments", id_field="development_id",
                                       record_id=row["development_id"], kind="development", actor_id=actor, verify=verify)


@asynccontextmanager
async def _env() -> AsyncIterator[Env]:
    from rbac_backend.services.event_register.store import RegisterStore

    mongo = AsyncIOMotorClient(_uri(), serverSelectionTimeoutMS=5_000)
    db = mongo[f"event_register_views_{uuid.uuid4().hex[:12]}"]
    try:
        await RegisterStore(db).ensure_indexes()
        await db.projects.insert_one({"_id": PROJECT, "name": "A1", "code": "KNPCC-05", "organization_id": ORG})
        yield Env(db)
    finally:
        await mongo.drop_database(db.name)
        mongo.close()


async def _project(env: Env) -> Dict[str, str]:
    claim = [{"target_type": "claim", "target_id": "CL-1"}]
    handover, utility = await env.letter("L1", "2026-03-05", [
        {"proposition": HANDOVER, "issue_codes": ["access.handover"], "references": claim, "stance": "notifies"},
        {"proposition": "Contractor records an uncharted water main found at chainage 12", "kind": "record",
         "event_type": "site_record", "issue_codes": ["utilities.uncharted"]},
    ])
    denial, retention = await env.letter("L2", "2026-03-20", [
        {"proposition": "Engineer denies that late handover of the Station 4 work area caused delay",
         "issue_codes": ["access.handover"], "references": [*claim, {"document_id": "L1"}], "stance": "denies",
         "event_type": "response", "asserted_by": {"party_role": "engineer"}},
        {"proposition": "Contractor requests release of the retention money for Section 1", "event_type": "payment",
         "issue_codes": ["payment.retention"], "stance": "requests"},
    ])
    return {"handover": handover, "utility": utility, "denial": denial, "retention": retention}


def _codes(result: Dict[str, Any]) -> List[str]:
    return [e["event_code"] for g in result["groups"] for e in g.get("events", [])]


def test_thirteen_views_select_and_group_the_same_records():
    async def scenario() -> None:
        from rbac_backend.services.event_register import register_views
        from rbac_backend.services.event_register.service import RegisterNotFound

        async with _env() as env:
            ids = await _project(env)
            listed = await env.service.list_views(None, **SCOPE)
            assert len(listed["items"]) == 13 == len(register_views.VIEW_KEYS)

            master = await env.view("master")
            assert master["total"] == 3 and _codes(master) == sorted(_codes(master))
            handover_event = (await env.development(ids["handover"]))["event_uuid"]
            assert (await env.development(ids["denial"]))["event_uuid"] == handover_event

            claim = await env.view("claim")
            assert [g["key"] for g in claim["groups"]] == ["claim CL-1"] and claim["total"] == 1
            assert claim["groups"][0]["events"][0]["event_uuid"] == handover_event
            issues = {g["key"]: g["total"] for g in (await env.view("issue"))["groups"]}
            assert issues == {"access.handover": 1, "payment.retention": 1, "utilities.uncharted": 1}
            assert (await env.view("payment"))["total"] == 1 and (await env.view("variation"))["total"] == 0
            assert (await env.view("delay_eot"))["total"] == 0  # no link to a hindrance, and no category says delay
            assert [g["key"] for g in (await env.view("location_asset"))["groups"]] == ["not_identified"]

            code = claim["groups"][0]["events"][0]["event_code"]
            one = await env.view("event", reference=code)
            assert one["total"] == 1 and len(one["groups"][0]["events"][0]["developments"]) == 2
            letters = (await env.view("correspondence"))["groups"][0]["developments"]
            assert [d["document_date"] for d in letters] == ["2026-03-05", "2026-03-05", "2026-03-20", "2026-03-20"]

            # Every view returns developments of the same four; none has rows of its own.
            every = {d["development_id"] async for d in env.db.event_developments.find(KEY)}
            for key in register_views.VIEW_KEYS:
                shown = await env.view(key, reference=code)
                found = {d["development_id"] for g in shown["groups"]
                         for e in g.get("events", []) for d in e.get("developments", [])}
                found |= {d["development_id"] for g in shown["groups"] for d in g.get("developments", [])}
                assert found <= every, key
            with pytest.raises(RegisterNotFound):
                await env.view("no_such_view")

    asyncio.run(scenario())


def test_unreviewed_entries_are_in_no_view_of_the_reviewed_or_evidence_grade_reading():
    async def scenario() -> None:
        from rbac_backend.services.event_register import register_views

        async with _env() as env:
            ids = await _project(env)
            for key in register_views.VIEW_KEYS:
                for reading in ("reviewed", "evidence_grade"):
                    assert (await env.view(key, reading=reading))["total"] == 0, (key, reading)
            live = (await env.view("master"))["groups"][0]["events"]
            assert all(d["label"]["unreviewed"] for e in live for d in e["developments"])

            await env.review(ids["handover"], "user-a")
            reviewed = await env.view("master", reading="reviewed")
            assert reviewed["total"] == 1
            shown = reviewed["groups"][0]["events"][0]["developments"]
            assert [d["assertion_id"] for d in shown] == [ids["handover"]]  # the Engineer's denial is still unreviewed
            assert (await env.view("master", reading="evidence_grade"))["total"] == 0

    asyncio.run(scenario())


def test_responsibility_is_set_out_in_three_columns_that_are_never_merged():
    async def scenario() -> None:
        async with _env() as env:
            await _project(env)
            result = await env.view("responsibility")
            assert result["total"] == 1
            columns = result["groups"][0]["events"][0]["responsibility"]
            assert [(a["stance"], a["stated_by"]["party_role"]) for a in columns["as_alleged"]] == [("denies", "engineer")]
            assert columns["as_assessed"] == [] and columns["as_determined"] == []
            stored = await env.db.contractual_events.find_one(KEY)
            assert "responsibility" not in stored and "responsible_party" not in stored

    asyncio.run(scenario())


def test_an_unanswered_request_is_pending_until_another_party_answers():
    async def scenario() -> None:
        async with _env() as env:
            await _project(env)
            pending = (await env.view("pending"))["groups"][0]["items"]
            assert [(p["kind"], p["stated_by"]["party_role"]) for p in pending] == [("open_request", "contractor")]

            await env.letter("L3", "2026-04-02", [{
                "proposition": "Engineer responds to the request for release of the retention money for Section 1",
                "event_type": "response", "issue_codes": ["payment.retention"], "stance": "disputes",
                "references": [{"document_id": "L2"}], "asserted_by": {"party_role": "engineer"}}])
            assert (await env.view("pending"))["total"] == 0

    asyncio.run(scenario())


def test_the_chronology_as_of_a_day():
    async def scenario() -> None:
        from rbac_backend.services.event_register.store import RegisterError

        async with _env() as env:
            ids = await _project(env)
            await env.review(ids["handover"], "user-a")
            # Put the register's own history in the past: L1 recorded on 6 March and reviewed on 8 March,
            # L2 recorded on 21 March, and the utility record (dated 5 March) recorded only on 25 March.
            def at(day: int) -> datetime:
                return datetime(2026, 3, day, 12, tzinfo=timezone.utc)

            for name, day in (("handover", 6), ("utility", 25), ("denial", 21), ("retention", 21)):
                await env.db.event_developments.update_one({"assertion_id": ids[name]}, {"$set": {"recorded_at": at(day)}})
            handover = await env.development(ids["handover"])
            await env.db.register_revisions.update_one(
                {"record_id": handover["development_id"], "action": "reviewed"}, {"$set": {"at": at(8)}})

            on_the_7th = await env.view("master", as_of_date=date(2026, 3, 7))
            shown = [d for e in on_the_7th["groups"][0]["events"] for d in e["developments"]]
            assert [d["assertion_id"] for d in shown] == [ids["handover"]]
            assert shown[0]["label"]["unreviewed"]  # reviewed on the 8th, so not yet on the 7th
            discovered = on_the_7th["subsequently_discovered"]
            assert [d["assertion_id"] for d in discovered] == [ids["utility"]]  # dated the 5th, recorded on the 25th
            assert (await env.view("master", reading="reviewed", as_of_date=date(2026, 3, 7)))["total"] == 0

            on_the_10th = await env.view("master", reading="reviewed", as_of_date=date(2026, 3, 10))
            assert on_the_10th["total"] == 1  # the review of the 8th now counts; L2 (20 March) is not there yet
            on_the_22nd = await env.view("correspondence", as_of_date=date(2026, 3, 22))
            assert len(on_the_22nd["groups"][0]["developments"]) == 3 and len(on_the_22nd["subsequently_discovered"]) == 1
            late = await env.view("correspondence", as_of_date=date(2026, 3, 26))
            assert len(late["groups"][0]["developments"]) == 4 and late["subsequently_discovered"] == []

            # Before the register recorded anything, nothing can be told apart: no band, and nothing reviewed.
            early = await env.view("master", as_of_date=date(2026, 3, 5))
            assert early["total"] == 2 and early["subsequently_discovered"] == []
            with pytest.raises(RegisterError):
                await env.view("master", as_of_date=(datetime.now(timezone.utc) + timedelta(days=2)).date())

    asyncio.run(scenario())
