"""The event register layer against a real FalkorDB: publish, move, merge, and the edge a decision owns.

Run with a local FalkorDB:
    FALKOR_TEST_HOST=localhost FALKOR_TEST_PORT=6380 \
      pytest backend/rbac_backend/tests/integration/test_event_register_graph_falkor.py
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from rbac_backend.services.adjudication_graph import AdjudicationGraphService
from rbac_backend.services.event_register.register_graph import RegisterGraphService, reconcile_events
from rbac_backend.services.graph_layers import GraphLayer
from rbac_backend.tests.authority_band_graph import (
    disposable_graph_name,
    drop_disposable_graph,
    falkor_host,
    falkor_password,
    falkor_port,
    falkor_unreachable,
)
from rbac_backend.tests.test_decision_documents import _db
from rbac_backend.tests.test_event_register_graph import E1, E2, ISSUE, ON, _development, _event, _link

pytestmark = pytest.mark.integration

LETTER = "org-A:letter:REF-1"


@pytest.fixture()
def falkor():
    pytest.importorskip("redis")
    from rbac_backend.services.falkor_graph_service import FalkorGraphConfig, FalkorGraphService

    name = disposable_graph_name("registergraph")
    svc = FalkorGraphService(
        FalkorGraphConfig(host=falkor_host(), port=falkor_port(), graph_name=name,
                          password=falkor_password(), enabled=True, cleanup=False)
    )
    try:
        svc._get_client().ping()
    except Exception as exc:  # pragma: no cover - environment dependent
        falkor_unreachable(exc)
    yield svc
    drop_disposable_graph(svc._get_client(), name)


def _rows(falkor, cypher: str) -> List[Dict[str, Any]]:
    return falkor._parse_rows(falkor._execute(cypher, read_only=True))


def _seed(falkor) -> Any:
    db = _db()
    db["contractual_events"].rows = [_event(), _event(E2, event_code="EVT-KNP-000002", title="Drawings issued late",
                                                       issue_uuids=[])]
    db["event_developments"].rows = [_development("d1"), _development("d2", kind="response", stance="denies",
                                                                      asserted_by={"party_role": "engineer",
                                                                                   "party_label": "Sample Engineers"})]
    db["contractual_issues"].rows = [dict(ISSUE)]
    # A letter of the correspondence layer, which this layer must leave exactly as it is.
    falkor._execute("MERGE (l:Letter {key: $key}) SET l = $props",
                    {"key": LETTER, "props": {"key": LETTER, "graph_layer": "correspondence", "subject": "Access"}},
                    layer=GraphLayer.CORRESPONDENCE)
    return db


async def test_publish_move_and_merge_follow_the_records_and_touch_no_other_layer(falkor):
    db = _seed(falkor)
    assert await reconcile_events(db, "org-A", "proj-A", [E1, E2], falkor=falkor, settings=ON) == "published"
    assert await reconcile_events(db, "org-A", "proj-A", [E1, E2], falkor=falkor, settings=ON) == "published"  # twice: nothing doubles

    steps = _rows(falkor, "MATCH (d:EventDevelopment)-[r:DEVELOPS]->(e:ContractualEvent) "
                          "RETURN d.development_id AS id, d.asserted_by_role AS role, d.stance AS stance, "
                          "d.review_state AS review, d.graph_layer AS layer, r.graph_layer AS edge, "
                          "e.event_code AS event ORDER BY id")
    assert [(r["id"], r["role"], r["stance"], r["review"], r["event"]) for r in steps] == [
        ("d1", "contractor", "notifies", "unreviewed", "EVT-KNP-000001"),
        ("d2", "engineer", "denies", "unreviewed", "EVT-KNP-000001")]
    assert {r["layer"] for r in steps} == {"event_register"} and {r["edge"] for r in steps} == {"event_register"}
    issues = _rows(falkor, "MATCH (e:ContractualEvent)-[:CONCERNS]->(i:ContractualIssue) "
                           "RETURN e.event_code AS event, i.title AS title")
    assert [(r["event"], r["title"]) for r in issues] == [("EVT-KNP-000001", "Access to the Site")]

    # A person moves the Engineer's reply to the other event and withdraws nothing: both events are reconciled.
    db["event_developments"].rows[1]["event_uuid"] = E2
    assert await reconcile_events(db, "org-A", "proj-A", [E1, E2], falkor=falkor, settings=ON) == "published"
    moved = _rows(falkor, "MATCH (d:EventDevelopment)-[:DEVELOPS]->(e:ContractualEvent) "
                          "RETURN d.development_id AS id, e.event_code AS event ORDER BY id")
    assert [(r["id"], r["event"]) for r in moved] == [("d1", "EVT-KNP-000001"), ("d2", "EVT-KNP-000002")]

    # The second event is merged into the first: its developments go with it and it keeps a node that points on.
    db["event_developments"].rows[1]["event_uuid"] = E1
    db["contractual_events"].rows[1].update(state="merged", merged_into_event_uuid=E1)
    assert await reconcile_events(db, "org-A", "proj-A", [E2, E1], falkor=falkor, settings=ON) == "published"
    assert _rows(falkor, "MATCH (d:EventDevelopment)-[:DEVELOPS]->(e:ContractualEvent {event_code: 'EVT-KNP-000001'}) "
                         "RETURN count(d) AS n")[0]["n"] == 2
    joined = _rows(falkor, "MATCH (a:ContractualEvent)-[:MERGED_INTO]->(b:ContractualEvent) "
                           "RETURN a.event_code AS a, b.event_code AS b, a.state AS state")
    assert [(r["a"], r["b"], r["state"]) for r in joined] == [("EVT-KNP-000002", "EVT-KNP-000001", "merged")]

    # A withdrawn development leaves the graph; the record of it stays in MongoDB.
    db["event_developments"].rows[0]["state"] = "withdrawn"
    assert await reconcile_events(db, "org-A", "proj-A", [E1], falkor=falkor, settings=ON) == "published"
    assert [r["id"] for r in _rows(falkor, "MATCH (d:EventDevelopment) RETURN d.development_id AS id")] == ["d2"]

    letter = _rows(falkor, "MATCH (l:Letter) RETURN l.key AS key, l.graph_layer AS layer, l.subject AS subject")
    assert [(r["key"], r["layer"], r["subject"]) for r in letter] == [(LETTER, "correspondence", "Access")]


async def test_a_decision_passage_refers_to_an_event_once_the_event_is_published(falkor):
    db = _seed(falkor)
    db["decision_documents"].rows = [
        {"organization_id": "org-A", "project_id": "proj-A", "decision_id": "d1", "document_id": "doc-award",
         "kind": "arbitral_award", "status": "source_verified", "issuing_authority": "Arbitral Tribunal",
         "case_reference": "ARB/1", "decision_date": "2026-11-20", "parties": ["Contractor", "Employer"],
         "legal_status": "in_force", "finality": "final", "binding": "binding", "subsequent": [],
         "source_verification": {"verified_by": "u2"}}]
    db["decision_findings"].rows = [
        {"organization_id": "org-A", "project_id": "proj-A", "finding_id": "f1", "decision_id": "d1",
         "document_id": "doc-award", "passage_kind": "finding", "status": "verified", "revision": 1,
         "text": "The Employer gave access to the Site 140 days late.", "page_start": 41, "page_end": 41,
         "outcome": "upheld", "verification": {"verified_by": "u2"},
         "links": [{"target_type": "register_event", "target_id": E1, "note": "paragraph 212", "basis": "decision_text"}]}]

    # The passage is published while the event has no node: the link is a property, and there is no edge.
    assert await AdjudicationGraphService(db, falkor).reconcile_decision("org-A", "proj-A", "d1") == "published"
    assert _rows(falkor, "MATCH (:DecisionPassage)-[r:REFERS_TO]->() RETURN count(r) AS n")[0]["n"] == 0
    assert _rows(falkor, "MATCH (e:ContractualEvent) RETURN count(e) AS n")[0]["n"] == 0

    # Publishing the event asks the adjudication layer to attach its own edge. Its reconciler builds its own
    # graph service from settings, so here it is run on the test graph as that call would run it.
    register = RegisterGraphService(db, falkor, ON)
    assert await register.reconcile_event("org-A", "proj-A", E1) == "published"
    assert await AdjudicationGraphService(db, falkor).reconcile_decision("org-A", "proj-A", "d1") == "published"
    refers = _rows(falkor, "MATCH (p:DecisionPassage)-[r:REFERS_TO]->(e:ContractualEvent) "
                           "RETURN p.finding_id AS id, e.event_code AS event, r.graph_layer AS edge, "
                           "e.graph_layer AS layer, e.title AS title")
    assert [(r["id"], r["event"], r["edge"], r["layer"], r["title"]) for r in refers] == [
        ("f1", "EVT-KNP-000001", "adjudication", "event_register", "Late access to the Site")]

    # Reconciling the event again keeps its node, so the decision's edge is still there.
    assert await register.reconcile_event("org-A", "proj-A", E1) == "published"
    assert _rows(falkor, "MATCH (:DecisionPassage)-[r:REFERS_TO]->(:ContractualEvent) RETURN count(r) AS n")[0]["n"] == 1
    # Nothing on the event says the passage decided it.
    event = _rows(falkor, "MATCH (e:ContractualEvent {event_code: 'EVT-KNP-000001'}) RETURN e")[0]
    assert "finding" not in str(event).lower() and "established" not in str(event).lower()


async def test_links_to_claims_follow_the_register_and_a_reference_nobody_links_to_is_removed(falkor):
    db = _seed(falkor)
    db["claims"].rows = [{"_id": "claim-4", "organization_id": "org-A", "project_id": "proj-A", "claim_ref": "CL-04"}]
    db["event_record_links"].rows = [_link("l1"), _link("l2", relation="supports_claim"),
                                     _link("l3", event_uuid=E2, relation="relates_to")]
    assert await reconcile_events(db, "org-A", "proj-A", [E1, E2], falkor=falkor, settings=ON) == "published"
    assert await reconcile_events(db, "org-A", "proj-A", [E1, E2], falkor=falkor, settings=ON) == "published"

    def linked():
        return [(r["event"], r["link"], r["relation"], r["nature"], r["label"], r["layer"]) for r in _rows(
            falkor, "MATCH (e:ContractualEvent)-[r:LINKED_TO]->(n:LinkedRecord) "
                    "RETURN e.event_code AS event, r.link_id AS link, r.relation AS relation, r.nature AS nature, "
                    "n.label AS label, r.graph_layer AS layer ORDER BY link")]

    assert linked() == [
        ("EVT-KNP-000001", "l1", "indicates_potential_cause_of_delay", "assessment", "CL-04", "event_register"),
        ("EVT-KNP-000001", "l2", "supports_claim", "assessment", "CL-04", "event_register"),
        ("EVT-KNP-000002", "l3", "relates_to", "assessment", "CL-04", "event_register")]
    assert _rows(falkor, "MATCH (n:LinkedRecord) RETURN count(n) AS n")[0]["n"] == 1  # one reference, three links

    # Two links are withdrawn: their edges go, the reference stays while the other event still links to it.
    db["event_record_links"].rows[0]["state"] = "withdrawn"
    db["event_record_links"].rows[1]["state"] = "withdrawn"
    assert await reconcile_events(db, "org-A", "proj-A", [E1], falkor=falkor, settings=ON) == "published"
    assert [row[1] for row in linked()] == ["l3"]
    assert _rows(falkor, "MATCH (n:LinkedRecord) RETURN count(n) AS n")[0]["n"] == 1

    # The last link is withdrawn: no edge, and the reference nobody links to is removed.
    db["event_record_links"].rows[2]["state"] = "withdrawn"
    assert await reconcile_events(db, "org-A", "proj-A", [E2], falkor=falkor, settings=ON) == "published"
    assert linked() == []
    assert _rows(falkor, "MATCH (n:LinkedRecord) RETURN count(n) AS n")[0]["n"] == 0
    assert _rows(falkor, "MATCH (e:ContractualEvent) RETURN count(e) AS n")[0]["n"] == 2
