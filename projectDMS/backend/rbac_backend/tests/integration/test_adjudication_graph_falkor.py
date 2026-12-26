"""The adjudication layer against a real FalkorDB: publish, stay, withdraw.

Run with a local FalkorDB:
    FALKOR_TEST_HOST=localhost FALKOR_TEST_PORT=6380 \
      pytest backend/rbac_backend/tests/integration/test_adjudication_graph_falkor.py
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from rbac_backend.services.adjudication_graph import AdjudicationGraphService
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

pytestmark = pytest.mark.integration

CLAUSE_KEY = "org-A:proj-A:clause:vol-2:general_conditions:-:2.1"


@pytest.fixture()
def falkor():
    pytest.importorskip("redis")
    from rbac_backend.services.falkor_graph_service import FalkorGraphConfig, FalkorGraphService

    name = disposable_graph_name("adjudicationgraph")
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


def _flag(value: Any) -> bool:
    """A boolean as the row parser returns it."""
    return value is True or str(value).lower() == "true"


def _decision(decision_id: str, **extra: Any) -> Dict[str, Any]:
    return {"organization_id": "org-A", "project_id": "proj-A", "decision_id": decision_id,
            "document_id": f"doc-{decision_id}", "kind": "arbitral_award", "status": "source_verified",
            "issuing_authority": "Arbitral Tribunal", "case_reference": f"ARB/{decision_id}",
            "decision_date": "2026-11-20", "parties": ["Contractor", "Employer"], "legal_status": "in_force",
            "finality": "final", "binding": "binding", "subsequent": [],
            "source_verification": {"verified_by": "u2"}, **extra}


def _finding(finding_id: str, **extra: Any) -> Dict[str, Any]:
    return {"organization_id": "org-A", "project_id": "proj-A", "finding_id": finding_id, "decision_id": "d1",
            "document_id": "doc-d1", "passage_kind": "finding", "status": "verified", "revision": 1,
            "text": "The Employer gave access to the Site 140 days late.", "page_start": 41, "page_end": 41,
            "outcome": "upheld", "links": [], "verification": {"verified_by": "u2"}, **extra}


def _seed(falkor) -> Any:
    db = _db()
    db["decision_documents"].rows = [_decision("d1"), _decision("d2", kind="court_order")]
    db["decision_findings"].rows = [
        _finding("f1", links=[{"target_type": "contract_clause", "target_id": "c-2.1", "note": "applies 2.1"},
                              {"target_type": "claim", "target_id": "claim-7"}]),
        _finding("f2", passage_kind="party_submission", attributed_to="Contractor"),
        _finding("f3", status="recorded_unverified"),
    ]
    db["contract_clauses"].rows = [
        {"clause_uid": "c-2.1", "org_id": "org-A", "project_id": "proj-A", "clause_no": "2.1", "document_id": "vol-2",
         "contract_section": "general_conditions", "is_current": True, "is_authorised_for_ai": True}]
    # The authorised clause, as the authority graph publishes it.
    falkor._execute("MERGE (n:Clause:Authorised {key: $key}) SET n = $props",
                    {"key": CLAUSE_KEY, "props": {"key": CLAUSE_KEY, "graph_layer": "contract_authority",
                                                  "text": "Right of Access to the Site"}},
                    layer=GraphLayer.CONTRACT_AUTHORITY)
    return db


async def test_publish_stay_and_withdraw_leave_the_contract_layer_untouched(falkor):
    db = _seed(falkor)
    service = AdjudicationGraphService(db, falkor)
    assert await service.reconcile_decision("org-A", "proj-A", "d2") == "published"
    assert await service.reconcile_decision("org-A", "proj-A", "d1") == "published"

    passages = _rows(falkor, "MATCH (p:DecisionPassage)-[:FOUND_IN]->(d:Decision) "
                             "RETURN p.finding_id AS id, p.standing AS standing, p.is_finding AS finding, "
                             "p.ai_reliance AS reliance, p.graph_layer AS layer, d.decision_id AS decision ORDER BY id")
    assert [(r["id"], r["standing"], _flag(r["finding"]), _flag(r["reliance"])) for r in passages] == [
        ("f1", "tribunal_or_court_finding", True, True), ("f2", "party_position", False, False)]
    assert {r["layer"] for r in passages} == {"adjudication"} and {r["decision"] for r in passages} == {"d1"}
    applied = _rows(falkor, "MATCH (p:DecisionPassage)-[r:APPLIES]->(c) "
                            "RETURN p.finding_id AS id, c.key AS clause, c.graph_layer AS layer, c.text AS text, "
                            "r.graph_layer AS edge, p.linked_claim_ids AS claims")
    assert [(r["id"], r["clause"], r["layer"], r["text"], r["edge"]) for r in applied] == [
        ("f1", CLAUSE_KEY, "contract_authority", "Right of Access to the Site", "adjudication")]
    assert "claim-7" in str(applied[0]["claims"])  # an array, as the row parser returns it

    # A later order stays the award: the finding stays attributed, reliance is withdrawn.
    award = db["decision_documents"].rows[0]
    award["legal_status"] = "stayed"
    award["subsequent"] = [{"by_decision_id": "d2", "effect": "stayed", "note": "paragraph 12"}]
    assert await service.reconcile_decision("org-A", "proj-A", "d1") == "published"
    assert await service.reconcile_decision("org-A", "proj-A", "d1") == "published"  # twice: nothing doubles
    edges = _rows(falkor, "MATCH (a:Decision)-[r:AFFECTED_BY]->(b:Decision) "
                          "RETURN a.decision_id AS a, b.decision_id AS b, r.effect AS effect")
    assert [(r["a"], r["b"], r["effect"]) for r in edges] == [("d1", "d2", "stayed")]
    stayed = _rows(falkor, "MATCH (p:DecisionPassage {finding_id: 'f1'}) RETURN p.ai_reliance AS r, p.is_finding AS f")
    assert (_flag(stayed[0]["r"]), _flag(stayed[0]["f"])) == (False, True)
    assert _rows(falkor, "MATCH (p:DecisionPassage) RETURN count(p) AS n")[0]["n"] == 2

    # Withdrawn: its decision and passages go; the clause and the other decision stay as they were.
    award["status"] = "withdrawn"
    assert await service.reconcile_decision("org-A", "proj-A", "d1") == "withdrawn"
    assert _rows(falkor, "MATCH (p:DecisionPassage) RETURN count(p) AS n")[0]["n"] == 0
    assert [r["id"] for r in _rows(falkor, "MATCH (d:Decision) RETURN d.decision_id AS id")] == ["d2"]
    clause = _rows(falkor, "MATCH (c:Clause {key: '" + CLAUSE_KEY + "'}) RETURN c.text AS text, c.graph_layer AS layer")
    assert [(r["text"], r["layer"]) for r in clause] == [("Right of Access to the Site", "contract_authority")]


async def test_another_projects_decision_is_never_touched(falkor):
    db = _seed(falkor)
    db["decision_documents"].rows.append(_decision("d1", project_id="proj-B", document_id="doc-b"))
    service = AdjudicationGraphService(db, falkor)
    assert await service.reconcile_decision("org-A", "proj-B", "d1") == "published"
    assert await service.reconcile_decision("org-A", "proj-A", "d1") == "published"
    db["decision_documents"].rows[0]["status"] = "withdrawn"
    assert await service.reconcile_decision("org-A", "proj-A", "d1") == "withdrawn"
    left = _rows(falkor, "MATCH (d:Decision) RETURN d.project_id AS project, d.decision_id AS id")
    assert [(r["project"], r["id"]) for r in left] == [("proj-B", "d1")]
