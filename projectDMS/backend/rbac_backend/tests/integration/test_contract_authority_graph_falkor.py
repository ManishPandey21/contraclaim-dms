"""The authority graph against a real FalkorDB: publish, amend, withdraw.

Run with a local FalkorDB:
    FALKOR_TEST_HOST=localhost FALKOR_TEST_PORT=6380 \
      pytest backend/rbac_backend/tests/integration/test_contract_authority_graph_falkor.py
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from rbac_backend.tests.authority_band_graph import (
    disposable_graph_name,
    drop_disposable_graph,
    falkor_host,
    falkor_password,
    falkor_port,
    falkor_unreachable,
)
from rbac_backend.tests.test_contract_authority_graph import _Db, _row

pytestmark = pytest.mark.integration


@pytest.fixture()
def falkor():
    pytest.importorskip("redis")
    from rbac_backend.services.falkor_graph_service import FalkorGraphConfig, FalkorGraphService

    name = disposable_graph_name("authoritygraph")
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


def _db() -> _Db:
    db = _Db()
    db["contract_clauses"].rows = [
        _row("g-20.1", "20.1"),
        _row("g-8.4", "8.4"),
        _row("g-4.1", "4.1", is_authorised_for_ai=False),
        _row("s-35", "35", section="special_conditions", part="part_1"),
    ]
    db["contract_document_structures"].rows = [{"document_id": "vol-2", "status": "confirmed"}]
    db["contract_clause_modifications"].rows = [
        {"document_id": "vol-2", "modification_id": "m-35", "item_no": "35", "verified": True,
         "special_conditions_part": "part_1", "effect": "substitutes", "base_clause_no": "20.1"},
        {"document_id": "vol-2", "modification_id": "m-36", "item_no": "36", "verified": True,
         "special_conditions_part": "part_1", "effect": "supplements", "base_clause_no": "8.4"},
        {"document_id": "vol-2", "modification_id": "m-37", "item_no": "37", "verified": False,
         "special_conditions_part": "part_1", "effect": "deletes", "base_clause_no": "8.4"},
    ]
    return db


async def _reconcile(monkeypatch, db, falkor, blocked: bool = False) -> str:
    from rbac_backend.services import publication_policy
    from rbac_backend.services.contract_clause.authority_graph import AuthorityGraphService

    async def answer(_db: Any, ids: Any) -> set:
        return set(ids) if blocked else set()

    monkeypatch.setattr(publication_policy, "blocked_document_ids", answer)
    return await AuthorityGraphService(db, falkor=falkor).reconcile_document("vol-2")


async def test_publish_amend_correct_and_withdraw(monkeypatch, falkor) -> None:
    db = _db()
    assert await _reconcile(monkeypatch, db, falkor) == "published"

    clauses = _rows(falkor, "MATCH (c:Clause:Authorised) RETURN c.clause_no AS no, c.graph_layer AS layer ORDER BY no")
    assert [c["no"] for c in clauses] == ["20.1", "35", "8.4"]
    assert {c["layer"] for c in clauses} == {"contract_authority"}
    # The unauthorised clause and the unverified item are nowhere in the graph.
    assert _rows(falkor, "MATCH (n:Authorised) WHERE n.clause_no = '4.1' RETURN count(n) AS n")[0]["n"] == 0
    assert _rows(falkor, "MATCH (i:SpecialConditionItem) RETURN count(i) AS n")[0]["n"] == 2

    links = _rows(
        falkor,
        "MATCH (c:Clause:Authorised)-[r]->(i:SpecialConditionItem:Authorised) "
        "RETURN c.clause_no AS no, type(r) AS rel, i.item_no AS item ORDER BY no, rel",
    )
    assert [(l["no"], l["rel"], l["item"]) for l in links] == [
        ("20.1", "MODIFIED_BY", "35"), ("20.1", "SUPERSEDED_BY", "35"), ("8.4", "MODIFIED_BY", "36"),
    ]
    # No wording is stored on a node.
    assert _rows(falkor, "MATCH (c:Clause:Authorised) WHERE c.text IS NOT NULL RETURN count(c) AS n")[0]["n"] == 0

    # A correction withdraws the authorisation of 20.1; an item loses its verification.
    for row in db["contract_clauses"].rows:
        if row["clause_uid"] == "g-20.1":
            row.update(is_authorised_for_ai=False, correction_pending_review=True)
    db["contract_clause_modifications"].rows[1]["verified"] = False
    assert await _reconcile(monkeypatch, db, falkor) == "published"
    assert [c["no"] for c in _rows(falkor, "MATCH (c:Clause:Authorised) RETURN c.clause_no AS no ORDER BY no")] == ["35", "8.4"]
    assert _rows(falkor, "MATCH (:Clause)-[r:MODIFIED_BY|SUPERSEDED_BY]->() RETURN count(r) AS n")[0]["n"] == 0

    # The document is held: everything it published is taken back.
    assert await _reconcile(monkeypatch, db, falkor, blocked=True) == "withdrawn"
    assert _rows(falkor, "MATCH (n:Authorised) RETURN count(n) AS n")[0]["n"] == 0


async def test_letters_in_the_same_graph_are_untouched(monkeypatch, falkor) -> None:
    falkor.upsert_letter_with_refs(
        {"code": "ABC/001"}, [{"code": "ABC/000", "type": "REPLIES_TO"}], cleanup=True, owner_document_id="d1"
    )
    db = _db()
    await _reconcile(monkeypatch, db, falkor)
    await _reconcile(monkeypatch, db, falkor, blocked=True)
    assert _rows(falkor, "MATCH (l:Letter) RETURN count(l) AS n")[0]["n"] == 2
    assert _rows(falkor, "MATCH (:Letter)-[r:REPLIES_TO]->(:Letter) RETURN count(r) AS n")[0]["n"] == 1


async def test_the_approved_order_of_priority_is_published_and_an_unapproved_one_is_not(monkeypatch, falkor) -> None:
    from rbac_backend.services.contract_clause import precedence_governance
    from rbac_backend.services.contract_clause.precedence_governance import ApprovedPrecedence

    record = {
        "org_id": "org-1", "project_id": "proj-1", "contract_id": "primary", "confirmed": True,
        "source_reference": "GCC Sub-Clause 1.5",
        "entries": [
            {"label": "(a)", "name": "Contract Agreement", "document_classes": []},
            {"label": "(c)", "name": "Special Conditions Part 1", "document_classes": ["special_conditions"]},
            {"label": "(e)", "name": "General Conditions", "document_classes": ["general_conditions"]},
        ],
    }
    state = {"answer": ApprovedPrecedence("approved", record=record)}

    async def read(_db: Any, _org: Any, _project: Any) -> ApprovedPrecedence:
        return state["answer"]

    monkeypatch.setattr(precedence_governance, "read_approved_precedence", read)
    db = _db()
    await _reconcile(monkeypatch, db, falkor)
    chain = _rows(
        falkor,
        "MATCH (a:PrecedenceEntry:Authorised)-[:PREVAILS_OVER]->(b:PrecedenceEntry:Authorised) "
        "RETURN a.label AS higher, b.label AS lower, a.rank AS rank ORDER BY rank",
    )
    assert [(c["higher"], c["lower"]) for c in chain] == [("(a)", "(c)"), ("(c)", "(e)")]

    state["answer"] = ApprovedPrecedence("unconfirmed", record=record, problem="not confirmed")
    await _reconcile(monkeypatch, db, falkor)
    assert _rows(falkor, "MATCH (p:PrecedenceEntry) RETURN count(p) AS n")[0]["n"] == 0
