"""Phases 5, 6 and 8 together: the register's writers and its copy in the graph.

The register in MongoDB is the record. The graph layer is a copy made from it,
behind its own switch. What this pins, through the real routes, a real run and
a real database, with the graph client replaced by a stand-in:

* with the graph switch off, a full run, a reviewer's merge and a link to a
  claim never construct a graph client, let alone call one;
* every writer names the events it changed, and only those: a run, a review,
  a verification, a correction, a rejection, a restoration, a move, a split
  (both events), a merge (absorbed and surviving), an unmerge, and a link
  being made, reviewed, verified and withdrawn;
* a graph that fails leaves the register's writes and their history in place,
  and the routes still answer 200;
* after a merge the absorbed event's developments are published under the
  surviving event, and the absorbed event keeps its node, joined to the
  surviving one, so anything that pointed at it still finds it;
* a dry run names no event.

Opt-in: set ``LETTER_BENCH_PILOT_MONGODB_URI`` to a disposable replica set.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from rbac_backend.services.graph_layers import GraphLayer, assert_layer_write
from rbac_backend.tests.integration.test_event_register_claims_mongo import _people_and_records
from rbac_backend.tests.integration.test_event_register_mongo import KEY, ORG, PROJECT, _env, _run
from rbac_backend.tests.integration.test_event_register_review_mongo import REASON, _second_person, _two_events, post

pytestmark = pytest.mark.integration
EXTRACTOR = "test.integration.v1"


class _Graph:
    """Stands in for the FalkorDB client. Every instance and every statement is counted."""

    made: List["_Graph"] = []
    calls: List[Any] = []
    enabled = True
    broken = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        type(self).made.append(self)

    def _execute(self, cypher: str, params: Dict[str, Any], layer: Any = None, **_: Any) -> None:
        if type(self).broken:
            raise RuntimeError("graph is down")
        assert_layer_write(cypher, layer)
        type(self).calls.append((cypher, params, layer))


def _switches(monkeypatch, *, graph: bool, broken: bool = False) -> None:
    from rbac_backend.core.config import settings
    from rbac_backend.services import falkor_graph_service

    _Graph.made, _Graph.calls, _Graph.broken = [], [], broken
    monkeypatch.setattr(falkor_graph_service, "FalkorGraphService", _Graph)
    monkeypatch.setattr(settings, "EVENT_REGISTER_SCOPES", f"{ORG}:{PROJECT}")
    monkeypatch.setattr(settings, "EVENT_REGISTER_GRAPH", graph)


def _spy(monkeypatch) -> List[List[str]]:
    """Record which events each writer names, and still carry the call out."""
    from rbac_backend.services.event_register import register_graph

    seen: List[List[str]] = []
    real = register_graph.after_change

    async def recording(db: Any, key: Any, event_uuids: Any) -> str:
        named = [str(item) for item in event_uuids if item]
        seen.append(named)
        return await real(db, key, named)

    monkeypatch.setattr(register_graph, "after_change", recording)
    return seen


async def _letter_run(env: Any, *, dry_run: bool = False) -> Dict[str, int]:
    from rbac_backend.core.config import settings
    from rbac_backend.services.event_register import identifiers
    from rbac_backend.services.event_register.processor import RunProcessor
    from rbac_backend.services.event_register.runs import RunQueue

    document_id = "letter-dry" if dry_run else "letter-run"
    await env.db.documents.insert_one({"_id": document_id, **KEY, "date": "2026-03-05"})
    for page, text in ((1, "Contractor gives notice of an uncharted water main found at chainage 12"),
                       (2, "Contractor requests release of the retention money for Section 1")):
        await env.store.record_assertion(KEY, {
            "assertion_id": identifiers.assertion_id(document_id, 1, EXTRACTOR, page, 10, 90, "position", "notice"),
            "kind": "position", "event_type": "notice", "proposition": text, "origin": "rule",
            "asserted_by": {"party_role": "contractor"},
            "citation": {"document_id": document_id, "canonical_revision": 1, "page_number": page, "start": 10,
                         "end": 90, "page_content_sha256": f"sha-{document_id}-{page}"}})
    run = await RunQueue(env.db, lease_seconds=60, max_attempts=2).enqueue(
        KEY, document_id=document_id, canonical_revision=1, extractor=EXTRACTOR, trigger="upload", dry_run=dry_run)
    config = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES=settings.EVENT_REGISTER_SCOPES,
                             EVENT_REGISTER_RUN_LEASE_SECONDS=60, EVENT_REGISTER_RUN_MAX_ATTEMPTS=2)
    return await RunProcessor(env.db, settings=config).process(run)


def test_with_the_graph_switch_off_a_run_a_merge_and_a_link_make_no_graph_call(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            _switches(monkeypatch, graph=False)
            seen = _spy(monkeypatch)
            await _people_and_records(env)
            counts = await _letter_run(env)
            assert counts["events_opened"] == 2 and counts["developments_appended"] == 2
            seeded = await _two_events(env)
            kept, absorbed = seeded["first"]["event"], seeded["second"]
            assert (await post(env, f"/events/{absorbed['event_code']}/merge",
                               {"into": kept["event_code"], "reason": REASON})).status_code == 200
            assert (await post(env, f"/events/{kept['event_code']}/record-links",
                               {"target_type": "claim", "target_id": "claim-1", "relation": "relates_to"})).status_code == 200
            # The writers did report their events; the switch alone kept the graph out of it.
            assert len(seen) == 3 and all(seen)
            assert _Graph.made == [] and _Graph.calls == []

    _run(scenario)


def test_every_writer_names_the_events_it_changed_and_a_dry_run_names_none(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            _switches(monkeypatch, graph=True)
            seen = _spy(monkeypatch)
            await _second_person(env)
            await env.db.claims.insert_one({"_id": "claim-1", **KEY, "title": "EOT claim no. 1"})

            assert sum((await _letter_run(env, dry_run=True)).values()) > 0
            assert seen == [[]] or seen == []
            seen.clear()

            counts = await _letter_run(env)
            opened = {d["event_uuid"] async for d in env.db.event_developments.find(
                {**KEY, "citation.document_id": "letter-run"})}
            assert counts["events_opened"] == 2 and len(seen) == 1 and set(seen[0]) == opened
            seen.clear()

            seeded = await _two_events(env)
            first, second = seeded["first"]["event"], seeded["second"]
            a, b = first["event_uuid"], second["event_uuid"]
            code_a, code_b = first["event_code"], second["event_code"]
            development_a = seeded["first"]["development"]["development_id"]
            development_b = seeded["second_development"]["development_id"]

            async def did(path: str, body: Dict[str, Any], name: str = "orgadmin") -> Dict[str, Any]:
                seen.clear()
                answer = await post(env, path, body, name=name)
                assert answer.status_code == 200, (path, answer.text)
                assert len(seen) == 1, (path, seen)
                return answer.json()

            await did(f"/events/{code_a}/review", {})
            assert seen == [[a]]
            await did(f"/events/{code_a}/verify", {}, name="second")
            assert seen == [[a]]
            await did(f"/events/{code_a}/correct", {"title": "Late handover of the Station 4 area", "reason": REASON})
            assert seen == [[a]]
            await did(f"/developments/{development_a}/review", {})
            assert seen == [[a]]
            await did(f"/developments/{development_a}/verify", {}, name="second")
            assert seen == [[a]]
            await did(f"/developments/{development_b}/reject", {"reason": REASON})
            assert seen == [[b]]
            await did(f"/developments/{development_b}/restore", {"reason": REASON})
            assert seen == [[b]]

            _Graph.calls = []
            link = await did(f"/events/{code_b}/record-links",
                             {"target_type": "claim", "target_id": "claim-1", "relation": "relates_to"})
            assert seen == [[b]]
            # The link reaches the graph as one edge that carries the link's own identifier.
            edges = [params for cypher, params, _ in _Graph.calls if "LINKED_TO {link_id: $link}" in cypher]
            assert [params["link"] for params in edges] == [link["link_id"]]
            await did(f"/record-links/{link['link_id']}/review", {})
            assert seen == [[b]]
            await did(f"/record-links/{link['link_id']}/verify", {}, name="second")
            assert seen == [[b]]

            await did(f"/events/{code_b}/merge", {"into": code_a, "reason": REASON})
            assert seen == [[b, a]]
            await did(f"/events/{code_b}/unmerge", {"reason": REASON})
            assert seen == [[b, a]]
            _Graph.calls = []
            await did(f"/record-links/{link['link_id']}/withdraw", {"reason": REASON})
            assert seen == [[b]]
            # Withdrawn: the event's edges are cleared and none is written for the link again.
            assert _Graph.calls and not [c for c, _, _ in _Graph.calls if "LINKED_TO {link_id: $link}" in c]

            await did(f"/events/{code_b}/move-developments", {"into": code_a, "development_ids": [development_b], "reason": REASON})
            assert seen == [[b, a]]
            made = await did(f"/events/{code_a}/split", {"development_ids": [development_b], "title": "Denial of late handover", "reason": REASON})
            assert seen == [[a, made["event_uuid"]]] and made["event_uuid"] not in {a, b}

    _run(scenario)


def test_a_failing_graph_leaves_the_register_and_its_history_as_written(monkeypatch) -> None:
    async def scenario() -> None:
        async with _env(monkeypatch) as env:
            _switches(monkeypatch, graph=True, broken=True)
            seen = _spy(monkeypatch)
            seeded = await _two_events(env)
            kept, absorbed = seeded["first"]["event"], seeded["second"]

            counts = await _letter_run(env)
            assert counts["developments_appended"] == 2

            reviewed = await post(env, f"/events/{kept['event_code']}/review", {})
            assert reviewed.status_code == 200 and reviewed.json()["review_state"] == "reviewed"
            merged = await post(env, f"/events/{absorbed['event_code']}/merge", {"into": kept["event_code"], "reason": REASON})
            assert merged.status_code == 200, merged.text

            assert len(seen) == 3 and _Graph.made and _Graph.calls == []
            row = await env.db.contractual_events.find_one({**KEY, "event_uuid": absorbed["event_uuid"]})
            assert row["state"] == "merged" and row["merged_into_event_uuid"] == kept["event_uuid"]
            assert await env.db.event_developments.count_documents(
                {**KEY, "event_uuid": kept["event_uuid"], "state": "active"}) == 2
            actions = {r["action"] async for r in env.db.register_revisions.find({**KEY, "origin": "person"})}
            assert {"reviewed", "merged"} <= actions, actions
            assert await env.db.event_developments.count_documents({**KEY, "citation.document_id": "letter-run"}) == 2

    _run(scenario)


def test_after_a_merge_the_developments_sit_under_the_surviving_event_and_the_absorbed_one_still_resolves(monkeypatch) -> None:
    async def scenario() -> None:
        from rbac_backend.services.event_register.register_graph import event_key

        async with _env(monkeypatch) as env:
            _switches(monkeypatch, graph=True)
            seeded = await _two_events(env)
            kept, absorbed = seeded["first"]["event"], seeded["second"]
            kept_key = event_key(ORG, PROJECT, kept["event_uuid"])
            absorbed_key = event_key(ORG, PROJECT, absorbed["event_uuid"])
            moved = seeded["second_development"]["development_id"]

            assert (await post(env, f"/events/{absorbed['event_code']}/merge",
                               {"into": kept["event_code"], "reason": REASON})).status_code == 200
            assert _Graph.calls and {layer for _, _, layer in _Graph.calls} == {GraphLayer.EVENT_REGISTER}

            published = {p["props"]["development_id"]: p["props"]["event_key"] for c, p, _ in _Graph.calls
                         if c.startswith("MERGE (d:EventDevelopment")}
            assert published[moved] == kept_key and set(published.values()) == {kept_key}
            assert len(published) == 2

            # The absorbed event keeps its node and is joined to the surviving one; neither node is deleted.
            nodes = [p["key"] for c, p, _ in _Graph.calls if c.startswith("MERGE (e:ContractualEvent")]
            assert nodes.index(kept_key) < nodes.index(absorbed_key)
            joined = [p for c, p, _ in _Graph.calls if "MERGED_INTO]->(t)" in c]
            assert len(joined) == 1 and joined[0]["key"] == absorbed_key and joined[0]["target"] == kept_key
            assert not [c for c, _, _ in _Graph.calls if c.startswith("MATCH (e:ContractualEvent {key: $key}) DETACH DELETE e")]

            # An unmerge gives each event its own developments back in the graph too.
            _Graph.calls.clear()
            assert (await post(env, f"/events/{absorbed['event_code']}/unmerge", {"reason": REASON})).status_code == 200
            published = {p["props"]["development_id"]: p["props"]["event_key"] for c, p, _ in _Graph.calls
                         if c.startswith("MERGE (d:EventDevelopment")}
            assert published[moved] == absorbed_key and not [p for c, p, _ in _Graph.calls if "MERGED_INTO]->(t)" in c]

    _run(scenario)
