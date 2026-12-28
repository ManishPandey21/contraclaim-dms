"""The adjudication layer: decisions and verified passages, published from the records.

A third layer of the graph, written only from source-verified decision
documents. It never names a label or relationship of the contract or
correspondence layers, changes no node of theirs, and is replaced as a whole
for a decision whenever its records change.
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

import pytest

from rbac_backend.services import adjudication_graph as module
from rbac_backend.services.adjudication_graph import AdjudicationGraphService, plan_decision
from rbac_backend.services.decision_documents import DecisionDocumentService
from rbac_backend.services.decision_findings import DecisionFindingService
from rbac_backend.services.graph_layers import (
    LAYER_NODE_LABELS,
    LAYER_RELATIONSHIPS,
    GraphLayer,
    GraphLayerViolation,
    assert_layer_write,
    statement_labels,
    statement_relationships,
)
from rbac_backend.tests.test_decision_documents import ADMIN_1, ADMIN_2, SUPER, _Audit, _db, _verified
from rbac_backend.tests.test_decision_findings import CHECKED, SCOPE, _passage

LAYER = GraphLayer.ADJUDICATION


class _Falkor:
    enabled = True

    def __init__(self) -> None:
        self.calls: List[Tuple[str, Dict[str, Any], Any]] = []

    def _execute(self, cypher: str, params: Any = None, *, layer: Any = None, **_: Any) -> None:
        assert_layer_write(cypher, layer)
        self.calls.append((cypher, dict(params or {}), layer))


@pytest.fixture(autouse=True)
def _wired(monkeypatch):
    from rbac_backend.services import audit_event_service

    monkeypatch.setattr(audit_event_service, "AuditEventService", _Audit)
    falkor = _Falkor()
    real = AdjudicationGraphService.__init__

    def init(self, db: Any, falkor_arg: Any = None) -> None:
        real(self, db, falkor_arg or falkor)

    monkeypatch.setattr(AdjudicationGraphService, "__init__", init)
    return falkor


def _clauses(db: Any) -> None:
    db["contract_clauses"].rows = [
        {"clause_uid": "c-2.1", "org_id": "org-A", "project_id": "proj-A", "clause_no": "2.1", "document_id": "vol-2",
         "contract_section": "general_conditions", "is_current": True, "is_authorised_for_ai": True},
    ]


def _nodes(falkor: _Falkor, label: str) -> List[Dict[str, Any]]:
    """The nodes of a label as the last reconciliation left them."""
    live: Dict[str, Dict[str, Any]] = {}
    for cypher, params, _ in falkor.calls:
        if f"MERGE (d:{label} " in cypher or f"MERGE (p:{label} " in cypher:
            live[params["key"]] = params["props"]
        elif "DETACH DELETE" in cypher and f":{label}" in cypher:
            for key in [k for k, props in live.items() if params["key"] in (k, props.get("decision_key"))]:
                live.pop(key)
    return list(live.values())


def test_the_layer_owns_its_own_labels_and_relationships_and_shares_none():
    assert LAYER_NODE_LABELS[LAYER] == {"Decision", "DecisionPassage"}
    assert LAYER_RELATIONSHIPS[LAYER] == {"FOUND_IN", "AFFECTED_BY", "APPLIES", "REFERS_TO"}
    for other in (GraphLayer.CONTRACT_AUTHORITY, GraphLayer.CORRESPONDENCE):
        assert not LAYER_NODE_LABELS[LAYER] & LAYER_NODE_LABELS[other]
        assert not LAYER_RELATIONSHIPS[LAYER] & LAYER_RELATIONSHIPS[other]
    # A letter or contract writer cannot create a finding, and this layer cannot write a clause or a letter.
    for layer in (GraphLayer.CONTRACT_AUTHORITY, GraphLayer.CORRESPONDENCE):
        with pytest.raises(GraphLayerViolation):
            assert_layer_write("MERGE (p:DecisionPassage {key: $k}) SET p.is_finding = true", layer)
    for statement in ("MERGE (c:Clause {key: $k}) SET c.text = $t", "MERGE (l:Letter {normCode: $k})",
                      "MATCH (p:DecisionPassage {key: $k}) MATCH (c:Authorised {key: $c}) MERGE (p)-[:APPLIES]->(c)"):
        with pytest.raises(GraphLayerViolation):
            assert_layer_write(statement, LAYER)


async def test_nothing_is_published_until_the_source_and_the_passage_are_verified(_wired):
    db = _db()
    decisions = DecisionDocumentService(db)
    findings = DecisionFindingService(decisions)
    from rbac_backend.tests.test_decision_documents import _award

    record = await decisions.classify(ADMIN_1, **_award())
    assert _wired.calls == []  # a classification is not in the graph
    await decisions.verify_source(ADMIN_2, **SCOPE, decision_id=record["decision_id"], method="certified_copy",
                                  note="Compared with the certified copy")
    assert [node["decision_id"] for node in _nodes(_wired, "Decision")] == [record["decision_id"]]
    made = await findings.record(ADMIN_1, **SCOPE, decision_id=record["decision_id"], **_passage())
    assert _nodes(_wired, "DecisionPassage") == []  # an unverified reading is not in the graph
    await findings.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    (node,) = _nodes(_wired, "DecisionPassage")
    assert node["finding_id"] == made["finding_id"] and node["graph_layer"] == "adjudication"
    assert node["standing"] == "tribunal_or_court_finding" and node["is_finding"] is True and node["ai_reliance"] is True
    assert node["attributed_to"] == record["issuing_authority"] and node["page_start"] == 41
    assert all(layer is LAYER for _, _, layer in _wired.calls)


async def test_every_statement_stays_inside_the_layer_and_marks_what_it_writes(_wired):
    db = _db()
    _clauses(db)
    decisions = DecisionDocumentService(db)
    findings = DecisionFindingService(decisions)
    award = await _verified(decisions)
    made = await findings.record(ADMIN_1, **SCOPE, decision_id=award["decision_id"], **_passage())
    await findings.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    await findings.add_link(ADMIN_1, **SCOPE, finding_id=made["finding_id"], target_type="contract_clause",
                            target_id="c-2.1", note="Paragraph 212 applies Sub-Clause 2.1")
    for cypher, params, _ in _wired.calls:
        assert statement_labels(cypher) <= LAYER_NODE_LABELS[LAYER], cypher
        assert statement_relationships(cypher) <= LAYER_RELATIONSHIPS[LAYER], cypher
        if "props" in params:
            assert params["props"]["graph_layer"] == "adjudication", cypher
    applies = [(c, p) for c, p, _ in _wired.calls if "APPLIES" in c]
    assert applies, "a link to an authorised clause is an APPLIES edge"
    cypher, params = applies[-1]
    assert params["clause"] == "org-A:proj-A:clause:vol-2:general_conditions:-:2.1"
    assert params["contract_layer"] == "contract_authority" and "SET c" not in cypher and "MERGE (c" not in cypher


async def test_a_clause_no_longer_authorised_gets_no_edge(_wired):
    db = _db()
    _clauses(db)
    decisions = DecisionDocumentService(db)
    findings = DecisionFindingService(decisions)
    award = await _verified(decisions)
    made = await findings.record(ADMIN_1, **SCOPE, decision_id=award["decision_id"], **_passage())
    await findings.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    await findings.add_link(ADMIN_1, **SCOPE, finding_id=made["finding_id"], target_type="contract_clause",
                            target_id="c-2.1", note="Paragraph 212 applies Sub-Clause 2.1")
    db["contract_clauses"].rows[0]["is_authorised_for_ai"] = False
    _wired.calls.clear()
    outcome = await module.reconcile_decisions(db, "org-A", "proj-A", [award["decision_id"]])
    assert outcome == "published" and not [c for c, _, _ in _wired.calls if "APPLIES" in c]


async def test_a_stay_a_correction_and_a_withdrawal_reach_the_graph(_wired):
    db = _db()
    decisions = DecisionDocumentService(db)
    findings = DecisionFindingService(decisions)
    award = await _verified(decisions)
    made = await findings.record(ADMIN_1, **SCOPE, decision_id=award["decision_id"], **_passage())
    await findings.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    order = await _verified(decisions, kind="court_order", document_id="doc-order", case_reference="OMP/77",
                            decision_date="2026-12-05")
    await decisions.record_subsequent(ADMIN_1, **SCOPE, decision_id=award["decision_id"],
                                      by_decision_id=order["decision_id"], effect="stayed",
                                      note="Operation stayed, paragraph 12")
    (node,) = _nodes(_wired, "DecisionPassage")
    assert node["ai_reliance"] is False and node["is_finding"] is True
    stayed = [node for node in _nodes(_wired, "Decision") if node["decision_id"] == award["decision_id"]][0]
    assert stayed["legal_status"] == "stayed" and stayed["reliance_eligible"] is False
    edges = [p for c, p, _ in _wired.calls if "AFFECTED_BY" in c and "CREATE" in c]
    assert edges[-1]["props"]["effect"] == "stayed" and edges[-1]["later"].endswith(order["decision_id"])

    await findings.correct(ADMIN_2, **SCOPE, finding_id=made["finding_id"], page_start=42,
                           reason="The passage is on page 42, not 41")
    assert _nodes(_wired, "DecisionPassage") == []  # unverified again: out of the graph
    await findings.verify(SUPER, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    assert _nodes(_wired, "DecisionPassage")[0]["page_start"] == 42

    await decisions.withdraw(ADMIN_1, **SCOPE, decision_id=award["decision_id"], reason="Wrong document was classified")
    assert _nodes(_wired, "DecisionPassage") == []
    assert [node["decision_id"] for node in _nodes(_wired, "Decision")] == [order["decision_id"]]


async def test_a_party_submission_is_published_as_a_position_never_as_a_finding(_wired):
    db = _db()
    decisions = DecisionDocumentService(db)
    findings = DecisionFindingService(decisions)
    award = await _verified(decisions)
    made = await findings.record(
        ADMIN_1, **SCOPE, decision_id=award["decision_id"],
        **_passage(passage_kind="party_submission", outcome="not_stated", attributed_to="Contractor",
                   text="The Claimant submits that access to the Site was given 140 days late."))
    await findings.verify(ADMIN_2, **SCOPE, finding_id=made["finding_id"], note=CHECKED)
    (node,) = _nodes(_wired, "DecisionPassage")
    assert node["standing"] == "party_position" and node["attributed_to"] == "Contractor"
    assert node["is_finding"] is False and node["ai_reliance"] is False


async def test_a_graph_that_is_off_or_failing_never_stops_the_record(monkeypatch, _wired):
    db = _db()
    decisions = DecisionDocumentService(db)
    _wired.enabled = False
    award = await _verified(decisions)
    assert _wired.calls == [] and award["status"] == "source_verified"
    assert await module.reconcile_decisions(db, "org-A", "proj-A", [award["decision_id"]]) == "disabled"
    _wired.enabled = True

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("graph unavailable")

    monkeypatch.setattr(_wired, "_execute", boom)
    assert await module.reconcile_decisions(db, "org-A", "proj-A", [award["decision_id"]]) == "failed"
    changed = await decisions.record_character(ADMIN_2, **SCOPE, decision_id=award["decision_id"], finality="final",
                                               binding="binding", reason="Paragraph 214: final and binding")
    assert changed["finality"] == "final"


def test_an_unverified_or_withdrawn_decision_plans_only_removals():
    for decision in (None, {"status": "classified_unverified", "decision_id": "d"}):
        statements = plan_decision(decision, [{"status": "verified", "finding_id": "f"}], decision_id="d", scope="o:p")
        assert len(statements) == 2 and all("DELETE" in cypher for cypher, _ in statements)
