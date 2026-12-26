"""The authority graph holds only what a person has authorised, and follows the records."""

from __future__ import annotations

from typing import Any, Dict, List

from rbac_backend.services.contract_clause.authority_graph import (
    build_authority_graph,
    clause_key,
    item_key,
)
from rbac_backend.services.graph_layers import GraphLayer, assert_layer_write

DOCUMENT = {"org_id": "org-1", "project_id": "proj-1", "contract_id": "primary",
            "document_id": "vol-2", "document_title": "Vol-2 GCC & SCC"}


def _row(uid: str, number: str, *, section: str = "general_conditions", part: Any = None, **extra: Any) -> Dict[str, Any]:
    row = {
        "clause_uid": uid, "org_id": "org-1", "project_id": "proj-1", "contract_id": "primary",
        "document_id": "vol-2", "clause_no": number, "clause_title": f"Clause {number}",
        "text": "THE WORDING STAYS IN THE RECORD", "contract_section": section,
        "special_conditions_part": part, "is_current": True, "is_authorised_for_ai": True,
        "authorisation_basis": "clause", "record_revision": 3,
    }
    row.update(extra)
    return row


def _key(number: str, section: str = "general_conditions", part: Any = None) -> str:
    return clause_key("org-1", "proj-1", "vol-2", section, part, number)


def test_only_authorised_clauses_are_published() -> None:
    rows = [
        _row("a", "20.1"),
        _row("b", "8.4", is_authorised_for_ai=False),
        _row("c", "4.1", withheld_from_ai=True),
        _row("d", "4.2", correction_pending_review=True),
        _row("e", "4.3", correction_required=True),
        _row("f", "4.4", excluded_from_ai=True),
        _row("g", "4.5", is_current=False),
        _row("h", "4.6", is_superseded=True),
        _row("i", "4.7", chunk_type="table"),
    ]
    graph = build_authority_graph(DOCUMENT, rows)
    assert graph.keys("Clause") == [_key("20.1")]


def test_nothing_authorised_publishes_nothing_at_all() -> None:
    graph = build_authority_graph(DOCUMENT, [_row("a", "20.1", is_authorised_for_ai=False)])
    assert graph.nodes == {} and graph.edges == []


def test_a_clause_node_carries_no_wording() -> None:
    graph = build_authority_graph(DOCUMENT, [_row("a", "20.1")])
    props = graph.nodes[("Clause", _key("20.1"))]
    assert "THE WORDING" not in repr(props)
    assert props["authority_state"] == "authorised"
    assert props["clause_uids"] == ["a"]


def test_parts_of_one_clause_are_one_node() -> None:
    rows = [_row("a-1", "20.1", chunk_part=1, page_end=80), _row("a-2", "20.1", chunk_part=2, page_end=81)]
    graph = build_authority_graph(DOCUMENT, rows)
    props = graph.nodes[("Clause", _key("20.1"))]
    assert props["clause_uids"] == ["a-1", "a-2"] and props["page_end"] == 81


def test_the_same_number_in_general_and_special_conditions_stays_apart() -> None:
    rows = [
        _row("g", "4.2"),
        _row("s1", "4.2", section="special_conditions", part="part_1"),
        _row("s2", "4.2", section="special_conditions", part="part_2"),
    ]
    graph = build_authority_graph(DOCUMENT, rows)
    assert len(graph.keys("Clause")) == 3


def test_identity_includes_the_organisation_and_project() -> None:
    mine = build_authority_graph(DOCUMENT, [_row("a", "20.1")])
    theirs = build_authority_graph({**DOCUMENT, "org_id": "org-2"}, [_row("a", "20.1", org_id="org-2")])
    assert not set(mine.nodes) & set(theirs.nodes)


def test_a_sub_clause_hangs_under_its_authorised_parent() -> None:
    graph = build_authority_graph(DOCUMENT, [_row("p", "20"), _row("c", "20.1", parent_clause_no="20")])
    assert graph.has_edge("HAS_SUBCLAUSE", _key("20"), _key("20.1"))


def test_only_verified_special_conditions_items_are_published() -> None:
    items = [
        {"modification_id": "m-1", "item_no": "35", "special_conditions_part": "part_1", "verified": True,
         "effect": "substitutes", "base_clause_no": "20.1",
         "targets": [{"base_clause_no": "20.1"}, {"base_clause_no": "20.2"}]},
        {"modification_id": "m-2", "item_no": "36", "verified": False, "effect": "deletes", "base_clause_no": "8.4"},
    ]
    graph = build_authority_graph(DOCUMENT, [_row("a", "20.1")], items)
    assert graph.keys("SpecialConditionItem") == [item_key("org-1", "proj-1", "m-1")]
    props = graph.nodes[("SpecialConditionItem", item_key("org-1", "proj-1", "m-1"))]
    assert props["base_clause_nos"] == ["20.1", "20.2"] and props["authority_state"] == "verified"


class _Cursor:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    def __aiter__(self):
        async def gen():
            for row in self._rows:
                yield dict(row)
        return gen()


class _Collection:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows

    def _match(self, query: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [r for r in self.rows if all(r.get(k) == v for k, v in query.items() if not isinstance(v, dict))]

    def find(self, query: Dict[str, Any], *_a: Any, **_k: Any) -> _Cursor:
        return _Cursor(self._match(query))

    async def find_one(self, query: Dict[str, Any], *_a: Any, **_k: Any):
        found = self._match(query)
        return dict(found[0]) if found else None


class _Db(dict):
    def __getitem__(self, name: str) -> _Collection:
        return self.setdefault(name, _Collection([]))

    def __getattr__(self, name: str) -> _Collection:
        return self[name]


class _Graph:
    enabled = True

    def __init__(self) -> None:
        self.calls: List[tuple] = []

    def _execute(self, cypher: str, params: Any = None, **kwargs: Any) -> list:
        self.calls.append((cypher, params, kwargs))
        return []


async def test_reconcile_writes_only_the_contract_layer_and_removes_what_is_stale(monkeypatch) -> None:
    from rbac_backend.services import publication_policy
    from rbac_backend.services.contract_clause import authority_graph as module

    async def nothing_blocked(_db: Any, _ids: Any) -> set:
        return set()

    monkeypatch.setattr(publication_policy, "blocked_document_ids", nothing_blocked)
    db = _Db()
    db["contract_clauses"].rows = [_row("a", "20.1"), _row("b", "8.4", is_authorised_for_ai=False)]
    graph = _Graph()
    outcome = await module.AuthorityGraphService(db, falkor=graph).reconcile_document("vol-2")

    assert outcome == "published"
    first_cypher, first_params, _ = graph.calls[0]
    assert "DETACH DELETE" in first_cypher and first_params["keep"] == [_key("20.1")]
    merged = [params["key"] for cypher, params, _ in graph.calls if cypher.startswith("MERGE (n:Clause:Authorised")]
    assert merged == [_key("20.1")]
    for cypher, _params, kwargs in graph.calls:
        assert kwargs["layer"] == GraphLayer.CONTRACT_AUTHORITY
        assert_layer_write(cypher, GraphLayer.CONTRACT_AUTHORITY)
        assert "Letter" not in cypher


async def test_a_document_that_may_not_publish_is_withdrawn_from_the_graph(monkeypatch) -> None:
    from rbac_backend.services import publication_policy
    from rbac_backend.services.contract_clause import authority_graph as module

    async def blocked(_db: Any, ids: Any) -> set:
        return set(ids)

    monkeypatch.setattr(publication_policy, "blocked_document_ids", blocked)
    db = _Db()
    db["contract_clauses"].rows = [_row("a", "20.1")]
    graph = _Graph()
    outcome = await module.AuthorityGraphService(db, falkor=graph).reconcile_document("vol-2")

    assert outcome == "withdrawn"
    assert graph.calls[0][1]["keep"] == []
    assert not any(cypher.startswith("MERGE (n:Clause") for cypher, _p, _k in graph.calls)


async def test_a_graph_failure_is_reported_and_never_raised() -> None:
    from rbac_backend.services.contract_clause import authority_graph as module

    class _Broken(_Graph):
        def _execute(self, *_a: Any, **_k: Any) -> list:
            raise RuntimeError("graph is down")

    db = _Db()
    db["contract_clauses"].rows = []
    assert await module.AuthorityGraphService(db, falkor=_Broken()).reconcile_document("vol-2") == "failed"
