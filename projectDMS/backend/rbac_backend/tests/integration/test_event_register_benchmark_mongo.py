"""The matching benchmark on the synthetic gold set, run through the real processor on a real database.

The gold set is invented and carries only what the rule extractor produces
(no issue codes, no claim links), so the score is for matching on wording,
clause numbers, cited letters, numbered particulars and dates. The test fails
when a change makes matching attach a statement to the wrong event or lose a
material event; recall is reported and held at the level measured, so that a
drop is noticed.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

MONGODB_URI_ENV = "LETTER_BENCH_PILOT_MONGODB_URI"
pytestmark = pytest.mark.integration

GOLD = Path(__file__).resolve().parents[1] / "fixtures" / "event_register_gold" / "synthetic_v1.json"
ORG, PROJECT = "org-bench-a", "proj-bench-a1"
KEY = {"organization_id": ORG, "project_id": PROJECT}
EXTRACTOR = "gold.statements.v1"
ON = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES="*")


async def run_matching_benchmark(db: Any, gold: Dict[str, Any]) -> Dict[str, Any]:
    from rbac_backend.services.event_register import benchmark, identifiers
    from rbac_backend.services.event_register.processor import RunProcessor
    from rbac_backend.services.event_register.runs import RunQueue
    from rbac_backend.services.event_register.store import RegisterStore

    store, queue, processor = RegisterStore(db), RunQueue(db), RunProcessor(db, settings=ON)
    await store.ensure_indexes()
    await db.projects.insert_one({"_id": PROJECT, "name": "Benchmark", "code": "BENCH", "organization_id": ORG})
    by_statement: Dict[str, str] = {}
    truth: Dict[str, str] = {}
    for letter in gold["letters"]:
        await db.documents.insert_one({"_id": letter["id"], **KEY, "date": letter["date"]})
        for page, item in enumerate(letter["statements"], start=1):
            kind, event_type = item["kind"], item.get("event_type")
            assertion_id = identifiers.assertion_id(letter["id"], 1, EXTRACTOR, page, 0, 80, kind, event_type)
            dates = [{"date_type": "occurrence", "value": item["occurred"]}] if item.get("occurred") else []
            await store.record_assertion(KEY, {
                "assertion_id": assertion_id, "kind": kind, "event_type": event_type, "origin": "rule",
                "proposition": item["proposition"], "stance": item.get("stance"), "dates": dates,
                "asserted_by": {"party_role": item["party_role"]},
                "clause_mentions": item.get("clause_mentions", []),
                "references": [{"document_id": cited} for cited in item.get("cites", [])],
                "citation": {"document_id": letter["id"], "canonical_revision": 1, "page_number": page,
                             "start": 0, "end": 80, "page_content_sha256": f"sha-{letter['id']}-{page}"},
            })
            by_statement[assertion_id] = item["id"]
            truth[item["id"]] = item["event"]
        run = await queue.enqueue(KEY, document_id=letter["id"], canonical_revision=1, extractor=EXTRACTOR, trigger="upload")
        await processor.process(run)
    placed: Dict[str, str] = {}
    flagged: Dict[str, Any] = {}
    async for development in db.event_developments.find({**KEY, "state": "active"}):
        statement = by_statement[development["assertion_id"]]
        placed[statement] = development["event_uuid"]
        flagged[statement] = development.get("review_flags") or []
    material = {event: bool(row.get("material")) for event, row in gold["events"].items()}
    return benchmark.matching_scorecard(truth, placed, material, flagged)


def test_matching_on_the_synthetic_gold_set_meets_the_approved_targets():
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"set {MONGODB_URI_ENV} to a disposable MongoDB replica set")
    from rbac_backend.services.event_register import benchmark

    async def scenario() -> Dict[str, Any]:
        mongo = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=5_000)
        db = mongo[f"event_register_bench_{uuid.uuid4().hex[:12]}"]
        try:
            return await run_matching_benchmark(db, json.loads(GOLD.read_text(encoding="utf-8")))
        finally:
            await mongo.drop_database(db.name)
            mongo.close()

    card = asyncio.run(scenario())
    print("\nMATCHING SCORECARD " + json.dumps(card, indent=1))
    assert card["statements_placed"] == card["statements"] == 20
    assert all(benchmark.meets_targets(card).values()), card
    # Measured on 28 December 2026. Held here so that a fall is noticed; raise it when matching improves.
    assert card["matching_recall"] >= MEASURED_RECALL, card


MEASURED_RECALL = 0.35
