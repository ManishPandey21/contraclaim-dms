"""The event register layer of the graph (Phase 8): what is planned, and what never is."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from rbac_backend.services.event_register import register_graph
from rbac_backend.services.event_register.register_graph import (
    FORBIDDEN_PROPERTIES,
    RegisterGraphService,
    plan_event,
    publishing_allowed,
    reconcile_events,
)
from rbac_backend.services.graph_layers import (
    LAYER_NODE_LABELS,
    LAYER_RELATIONSHIPS,
    GraphLayer,
    GraphLayerViolation,
    assert_layer_write,
)
from rbac_backend.tests.test_decision_documents import _db

LAYER = GraphLayer.EVENT_REGISTER
HERE = {"organization_id": "org-A", "project_id": "proj-A"}
E1, E2 = "e" * 32, "f" * 32
ON = SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES="org-A:proj-A", EVENT_REGISTER_GRAPH=True)


def _event(uuid: str = E1, **extra: Any) -> Dict[str, Any]:
    return {**HERE, "event_uuid": uuid, "event_code": "EVT-KNP-000001", "title": "Late access to the Site",
            "state": "active", "origin": "rule", "review_state": "unreviewed", "issue_uuids": ["i" * 32],
            "originating_party": {"party_role": "contractor", "party_label": "Sample Builders Ltd"}, **extra}


def _development(development_id: str, **extra: Any) -> Dict[str, Any]:
    return {**HERE, "development_id": development_id, "event_uuid": E1, "assertion_id": "a" * 16, "kind": "notice",
            "summary": "The Contractor gives notice of delay", "state": "active", "origin": "rule",
            "review_state": "unreviewed", "stance": "notifies",
            "asserted_by": {"party_role": "contractor", "party_label": "Sample Builders Ltd", "party_key": "sample"},
            "citation": {"document_id": "doc-1", "page_number": 2, "canonical_revision": 3}, **extra}


ISSUE = {**HERE, "issue_uuid": "i" * 32, "title": "Access to the Site", "issue_codes": ["access"], "state": "active",
         "origin": "rule", "review_state": "unreviewed"}


def _plan(event: Any, developments: List[Dict[str, Any]], **extra: Any):
    return plan_event(event, developments, [ISSUE], organization_id="org-A", project_id="proj-A", event_uuid=E1, **extra)


class _Graph:
    enabled = True

    def __init__(self) -> None:
        self.calls: List[Any] = []

    def _execute(self, cypher: str, params: Dict[str, Any], layer: Any = None, **_: Any) -> None:
        assert_layer_write(cypher, layer)
        self.calls.append((cypher, params, layer))


def test_the_layer_owns_its_own_labels_and_relationships_and_shares_none() -> None:
    assert LAYER_NODE_LABELS[LAYER] == {"ContractualEvent", "EventDevelopment", "ContractualIssue"}
    assert LAYER_RELATIONSHIPS[LAYER] == {"DEVELOPS", "CONCERNS", "MERGED_INTO"}
    for other in GraphLayer:
        if other is not LAYER:
            assert not LAYER_NODE_LABELS[LAYER] & LAYER_NODE_LABELS[other]
            assert not LAYER_RELATIONSHIPS[LAYER] & LAYER_RELATIONSHIPS[other]


def test_every_planned_statement_stays_in_the_layer_and_is_refused_for_any_other() -> None:
    statements = _plan(_event(), [_development("d1")])
    for cypher, params in statements:
        assert_layer_write(cypher, LAYER)
        for other in (GraphLayer.CONTRACT_AUTHORITY, GraphLayer.CORRESPONDENCE, GraphLayer.ADJUDICATION):
            with pytest.raises(GraphLayerViolation):
                assert_layer_write(cypher, other)
        props = params.get("props")
        if props:
            assert props["graph_layer"] == "event_register"


def test_a_development_is_published_as_the_partys_statement_and_never_as_established() -> None:
    statements = _plan(_event(), [_development("d1", review_state="verified")])
    nodes = [params["props"] for cypher, params in statements if "props" in params]
    development = next(p for p in nodes if p.get("development_id") == "d1")
    assert (development["asserted_by_role"], development["asserted_by_label"]) == ("contractor", "Sample Builders Ltd")
    assert development["stance"] == "notifies" and development["page_number"] == 2
    # Verified means two people checked it against the page, and that is all it says.
    assert development["review_state"] == "verified" and development["checked_against_page"] is True
    for props in nodes:
        assert not FORBIDDEN_PROPERTIES & set(props)
        assert not [name for name in props if "establish" in name or "proved" in name or "admit" in name]
    text = " ".join(cypher for cypher, _ in statements).upper()
    for word in ("ESTABLISH", "PROVES", "ADMITS", "CAUSES", "ENTITLES"):
        assert word not in text


def test_only_current_developments_of_this_event_are_published() -> None:
    statements = _plan(_event(), [
        _development("d1"), _development("d2", state="withdrawn"), _development("d3", state="superseded"),
        _development("d4", state="stale"), _development("d5", event_uuid=E2),
    ])
    published = [params["props"]["development_id"] for cypher, params in statements
                 if cypher.startswith("MERGE (d:EventDevelopment")]
    assert published == ["d1"]
    # Everything published before is replaced first, which is how a move or a withdrawal reaches the graph.
    assert statements[0][0].startswith("MATCH (d:EventDevelopment) WHERE d.event_key = $key DETACH DELETE")


def test_a_merged_event_keeps_a_node_that_points_at_the_event_it_joined_and_carries_no_developments() -> None:
    merged = _event(state="merged", merged_into_event_uuid=E2)
    statements = _plan(merged, [_development("d1")], merged_into_exists=True)
    assert not [c for c, _ in statements if c.startswith("MERGE (d:EventDevelopment")]
    edge = [p for c, p in statements if "MERGED_INTO]->(t)" in c]
    assert edge and edge[0]["target"] == f"org-A:proj-A:event:{E2}"
    assert not [c for c, _ in _plan(merged, [], merged_into_exists=False) if "MERGED_INTO]->(t)" in c]


@pytest.mark.parametrize("event", [None, _event(state="withdrawn")])
def test_an_event_that_is_gone_or_withdrawn_is_removed(event: Any) -> None:
    statements = _plan(event, [_development("d1")])
    assert statements[-1][0] == "MATCH (e:ContractualEvent {key: $key}) DETACH DELETE e"
    assert not [c for c, _ in statements if c.startswith("MERGE")]


@pytest.mark.parametrize("settings", [
    SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES="org-A:proj-A", EVENT_REGISTER_GRAPH=False),
    SimpleNamespace(EVENT_REGISTER_ENABLED=False, EVENT_REGISTER_SCOPES="org-A:proj-A", EVENT_REGISTER_GRAPH=True),
    SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES="", EVENT_REGISTER_GRAPH=True),
    SimpleNamespace(EVENT_REGISTER_ENABLED=True, EVENT_REGISTER_SCOPES="org-B:proj-B", EVENT_REGISTER_GRAPH=True),
])
async def test_nothing_is_published_unless_the_register_the_project_and_the_graph_switch_all_allow_it(settings) -> None:
    assert publishing_allowed("org-A", "proj-A", settings) is False
    db, graph = _db(), _Graph()
    db["contractual_events"].rows = [_event()]
    assert await reconcile_events(db, "org-A", "proj-A", [E1], falkor=graph, settings=settings) == "disabled"
    assert graph.calls == []


def test_the_graph_switch_is_off_by_default() -> None:
    from rbac_backend.core.config import Settings

    assert Settings.model_fields["EVENT_REGISTER_GRAPH"].default is False


async def test_reconciling_publishes_from_the_records_and_a_merged_event_after_the_one_it_joined() -> None:
    db, graph = _db(), _Graph()
    db["contractual_events"].rows = [_event(E2, state="merged", merged_into_event_uuid=E1, event_code="EVT-KNP-000002"),
                                     _event()]
    db["event_developments"].rows = [_development("d1"), _development("d2", state="withdrawn")]
    db["contractual_issues"].rows = [dict(ISSUE)]
    assert await reconcile_events(db, "org-A", "proj-A", [E2, E1, E1], falkor=graph, settings=ON) == "published"
    assert {layer for _, _, layer in graph.calls} == {LAYER}
    merges = [params["key"] for cypher, params, _ in graph.calls if cypher.startswith("MERGE (e:ContractualEvent")]
    assert merges == [f"org-A:proj-A:event:{E1}", f"org-A:proj-A:event:{E2}"]
    developments = [p["props"]["development_id"] for c, p, _ in graph.calls if c.startswith("MERGE (d:EventDevelopment")]
    assert developments == ["d1"]
    assert [p["props"]["title"] for c, p, _ in graph.calls if c.startswith("MERGE (i:ContractualIssue")] == ["Access to the Site"]


async def test_a_graph_failure_is_a_word_and_never_an_exception() -> None:
    class Broken(_Graph):
        def _execute(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("graph is down")

    db = _db()
    db["contractual_events"].rows = [_event()]
    assert await reconcile_events(db, "org-A", "proj-A", [E1], falkor=Broken(), settings=ON) == "failed"
    assert await RegisterGraphService(db, Broken(), ON).reconcile_event("org-A", "proj-A", E1) == "failed"


async def test_a_property_that_claims_truth_stops_the_publication(monkeypatch) -> None:
    real = register_graph.plan_event

    def leaking(*args: Any, **kwargs: Any):
        statements = real(*args, **kwargs)
        statements[3][1]["props"]["established"] = True
        return statements

    monkeypatch.setattr(register_graph, "plan_event", leaking)
    db, graph = _db(), _Graph()
    db["contractual_events"].rows = [_event()]
    assert await RegisterGraphService(db, graph, ON).reconcile_event("org-A", "proj-A", E1) == "failed"
    assert graph.calls == []
